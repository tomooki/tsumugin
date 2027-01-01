"""単一パターン自動多相精密化パイプライン (M0 受け入れ機能)。

複数の候補相組合せを段階エンジンで精密化し、Evidence Engine でランキングして返す。
全過程は単一の追記専用 Ledger / SnapshotStore に記録され、任意時点へ revert できる。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Mapping, Sequence

import numpy as np

from .backends.base import RefinementBackend, merge_warnings
from .backends.simulated import SimulatedBackend
from .evidence.base import EvidenceBackend
from .evidence.ic import BICBackend
from .evidence.ranking import RankedHypothesis, rank
from .model import Hypothesis, PhaseInstance
from .refinement.staged import RefinementReport, StagedRefinementEngine
from .store.ledger import Ledger
from .store.snapshot import SnapshotStore


_VANISHED_SCALE = 1e-7  # エンジンがスケールを止める下限 (GSAS-II 1e-12、simulated 1e-8) より少し上


def vanished_phases(phases: Sequence[PhaseInstance]) -> tuple[str, ...]:
    """スケールが下限まで下がった (データに現れていない) 相の名前。"""
    return tuple(p.phase_ref for p in phases if p.scale <= _VANISHED_SCALE)


def _count_vanished_parameters(
    reports: Mapping[str, RefinementReport],
) -> dict[str, RefinementReport]:
    """相が消えた仮説の母数を、同じ相数以下の仮説の最大に揃える。

    スケールが 0 の相は格子を決められず、格子の段が取り消されて母数が減る。そのまま比べると、背景だけで
    説明した仮説が、母数の差だけで正しい相に BIC で勝つことがある。
    """
    out = dict(reports)
    for hid, report in reports.items():
        if not vanished_phases(report.final_phases):
            continue
        n_params = max(
            r.metrics.n_params
            for r in reports.values()
            if len(r.final_phases) <= len(report.final_phases)
        )
        out[hid] = replace(report, metrics=replace(report.metrics, n_params=n_params))
    return out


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
    あるデータでは正しい相でも Rwp が大きくなる。合わせるときは、相が消えた仮説の母数を補正する
    (``_count_vanished_parameters``)。
    """
    backend = backend or SimulatedBackend()
    evidence = evidence or BICBackend()
    ledger = Ledger()
    store = SnapshotStore(ledger)

    reports: dict[str, RefinementReport] = {}
    hypotheses: list[Hypothesis] = []

    for i, phase_set in enumerate(candidate_phase_sets):
        hid = f"hyp-{i:04d}"
        engine = StagedRefinementEngine(
            backend, store, ledger, background_terms=background_terms
        )
        report = engine.run(tuple(phase_set), two_theta, intensity, weights=weights)
        reports[hid] = report

    if background_terms:
        reports = _count_vanished_parameters(reports)

    for hid, report in reports.items():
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
        backend_warnings=merge_warnings(*(r.backend_warnings for r in reports.values())),
    )
