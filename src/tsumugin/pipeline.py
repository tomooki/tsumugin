"""単一パターン自動多相精密化パイプライン (M0 受け入れ機能)。

複数の候補相組合せを段階エンジンで精密化し、Evidence Engine でランキングして返す。
全過程は単一の追記専用 Ledger / SnapshotStore に記録され、任意時点へ revert できる。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Mapping, Sequence

import numpy as np

from .backends.base import (
    RefinementBackend,
    RefinementModel,
    WarningCollector,
    default_weights,
    merge_warnings,
    param_name,
    vanished_phases,
)
from .backends.simulated import SimulatedBackend
from .evidence.base import EvidenceBackend
from .evidence.ic import BICBackend
from .evidence.ranking import RankedHypothesis, rank
from .model import Hypothesis, PhaseInstance
from .reference.background import estimate_snip_background, snip_window
from .refinement.guardrails import check_guards
from .refinement.staged import RefinementReport, StagedRefinementEngine
from .store.ledger import Ledger
from .store.snapshot import SnapshotStore


_MAX_PHASE_PARAMS = 7


def _aligned_start(
    phases: tuple[PhaseInstance, ...],
    two_theta: np.ndarray,
    intensity: np.ndarray,
    weights: np.ndarray | None,
    backend: RefinementBackend,
    background_terms: int,
    collector: WarningCollector,
) -> tuple[tuple[PhaseInstance, ...], int]:
    """背景と一緒に合わせ始める格子を、渡された格子と、背景を引いた強度で寄せた格子から選ぶ。

    格子が線幅ほどずれた相は、背景を一緒に合わせるとスケールが 0 へ落ち、格子を動かす手がかりも失う。背景を
    引いた強度なら線の裾の重なりでスケールが残り、格子が寄る。推定した背景は正確でないので格子を寄せる
    ためだけに使い、どちらから始めるかは元の強度と背景つきの計算で決める。

    受け渡すのは格子だけ。スケールは渡された値から始める (0 に張り付いたスケールを解放し直すと GSAS-II が
    発散し、全相のスケールが固定に戻る)。消えた相の格子は決まらないので、渡された値のままにする。

    2 つ目の返り値は、スケール・格子・背景をすべて合わせたときの母数。消えた相と、合わせるのに失敗した
    ときは、対称性を考えない上限 (1 相あたりスケール 1 と格子 6) で数える。
    """
    window = snip_window(two_theta)
    peaks = intensity - estimate_snip_background(intensity, max_window=window)
    raw_weights = default_weights(intensity) if weights is None else weights
    n = len(phases)
    scale = frozenset(param_name(i, "scale") for i in range(n))
    cell = frozenset(param_name(i, f"lattice.{axis}") for i in range(n) for axis in "abc")

    def refine(start, free, y, terms):
        model = RefinementModel(start, free, two_theta, y, raw_weights, terms)
        return collector.collect(backend.refine(model))

    scaled = refine(phases, scale, peaks, 0)
    absent = set(vanished_phases(backend, scaled.phases))
    present = {f"phase{i}" for i in range(n)} - {f"phase{i}" for i in absent}
    free = frozenset(name for name in scale | cell if name.partition(".")[0] in present)
    moved = refine(scaled.phases, free, peaks, 0)
    if not present or not math.isfinite(moved.chi2):
        return phases, _MAX_PHASE_PARAMS * n + 1 + background_terms  # 1 はヒストグラムのスケール
    n_params = moved.n_params + _MAX_PHASE_PARAMS * len(absent) + background_terms
    if check_guards(scaled, moved):
        return phases, n_params
    as_given = refine(phases, scale, intensity, background_terms)
    aligned = refine(moved.phases, scale, intensity, background_terms)
    if not aligned.chi2 < as_given.chi2:
        return phases, n_params
    gone = {*absent, *vanished_phases(backend, moved.phases), *vanished_phases(backend, aligned.phases)}
    start = tuple(
        given if i in gone else given.with_updates(lattice=found.lattice)
        for i, (given, found) in enumerate(zip(phases, moved.phases))
    )
    return start, n_params


@dataclass(frozen=True)
class AnalysisResult:
    ranked: tuple[RankedHypothesis, ...]
    reports: Mapping[str, RefinementReport]
    ledger: Ledger
    snapshots: SnapshotStore
    # backend の警告 (全候補の段階精密化を通して出現順・重複なし)
    backend_warnings: tuple[str, ...] = ()


def analyze_single_pattern(
    two_theta: np.ndarray,
    intensity: np.ndarray,
    candidate_phase_sets: Sequence[Sequence[PhaseInstance]],
    *,
    backend: RefinementBackend | None = None,
    evidence: EvidenceBackend | None = None,
    weights: np.ndarray | None = None,
    background_terms: int = 0,
) -> AnalysisResult:
    """候補ごとに段階精密化 → evidence 評価 → ランキング。

    ``background_terms`` は全段で相と一緒に合わせる背景の項数 (``RefinementModel``)。合わせないと、背景の
    あるデータでは正しい相でも Rwp が大きくなる。合わせるときは、先に格子を寄せ
    (``_aligned_start``)、格子の段が取り消された仮説の母数にも格子を数える。
    """
    two_theta = np.asarray(two_theta, dtype=float)
    intensity = np.asarray(intensity, dtype=float)
    backend = backend or SimulatedBackend()
    evidence = evidence or BICBackend()
    ledger = Ledger()
    store = SnapshotStore(ledger)

    warnings = WarningCollector()  # 格子を寄せる精密化の分
    reports: dict[str, RefinementReport] = {}
    hypotheses: list[Hypothesis] = []

    for i, phase_set in enumerate(candidate_phase_sets):
        hid = f"hyp-{i:04d}"
        engine = StagedRefinementEngine(
            backend, store, ledger, background_terms=background_terms
        )
        start, n_fitted = tuple(phase_set), 0
        if background_terms and start:
            start, n_fitted = _aligned_start(
                start, two_theta, intensity, weights, backend, background_terms, warnings
            )
        report = engine.run(start, two_theta, intensity, weights=weights)
        if report.metrics.n_params < n_fitted:
            # 格子の段が取り消された仮説も、格子はデータに合わせてある。数えないと、余分な相を足して段を
            # 取り消された仮説や、相が消えた仮説が、母数の差だけで正しい仮説に BIC で勝つ
            report = replace(report, metrics=replace(report.metrics, n_params=n_fitted))
        reports[hid] = report

        ev = evidence.score(report.metrics)
        metrics = replace(report.metrics, evidence={ev.backend: ev.value})
        hypotheses.append(
            Hypothesis(
                id=hid,
                phases=report.final_phases,
                metrics=metrics,
                status="refined",
            )
        )
        ledger.append(
            "hypothesis_evaluated",
            {"id": hid, "backend": ev.backend, "evidence": ev.value, "rwp": metrics.rwp},
        )

    ranked = rank(hypotheses, evidence)
    ledger.append(
        "ranking",
        {"order": [r.hypothesis.id for r in ranked],
         "probabilities": [r.probability for r in ranked]},
    )
    return AnalysisResult(
        ranked=ranked,
        reports=reports,
        ledger=ledger,
        snapshots=store,
        backend_warnings=merge_warnings(
            warnings, *(r.backend_warnings for r in reports.values())
        ),
    )
