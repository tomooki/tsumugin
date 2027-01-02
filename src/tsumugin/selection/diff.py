"""2 つの仮説の差分 (FR-422): フィット・evidence・相・格子・残差・basin。

順位と確率だけでは「なぜ勝ったか」が分からない。採択や確認の前に、どの 2θ の強度をどちらが説明できて
いないか、相と格子がどう違うかを並べて見せる。差はすべて ``b - a``。
"""

from __future__ import annotations

import math
from collections.abc import Collection, Sequence
from dataclasses import dataclass

import numpy as np

from .._json import finite_or_none
from ..backends.base import RefinementBackend, RefinementResult, default_weights, vanished_phases
from ..evidence.base import EvidenceBackend
from ..evidence.ic import BICBackend
from ..evidence.ranking import rank
from ..model import Hypothesis, PhaseInstance, RefinementMetrics
from ..multistart.basin import cluster_basins

__all__ = ["HypothesisDiff", "PhasePair", "ResidualRegion", "diff_hypotheses"]

_HALF_WIDTH_DEG = 0.5  # 1 つの区間の半幅。実験室データの線 1 本と、格子のずれで割れた対が収まる
_MAX_REGIONS = 8
# 計算し直したパターンの Rwp が記録と食い違ってよい幅 (ポイント)。超えたら別のパターンを見ているので使わない
_RWP_TOLERANCE = 0.5
_ANGLES = ("alpha", "beta", "gamma")


@dataclass(frozen=True)
class PhasePair:
    """両方の仮説にある同じ ``phase_ref`` の相。"""

    a: PhaseInstance
    b: PhaseInstance
    vanished_a: bool = False  # スケールが下限まで落ち、格子が意味を持たない
    vanished_b: bool = False


@dataclass(frozen=True)
class ResidualRegion:
    """2 つの仮説で当てはまりが大きく違う 2θ の区間。"""

    two_theta: tuple[float, float]
    chi2_a: float
    chi2_b: float
    # (観測 - 計算) の区間内の和を、観測と計算の大きい方の和で割った値。正は説明できていない強度が残り、
    # 負は観測に無い強度を計算している。分母が 0 以下なら None
    net_a: float | None
    net_b: float | None


@dataclass(frozen=True)
class HypothesisDiff:
    """``diff_hypotheses`` の結果。調べられなかった項目は None か空で、理由を ``*_note`` に持つ。"""

    a: Hypothesis
    b: Hypothesis
    evidence_backend: str
    evidence_a: float | None
    evidence_b: float | None
    close_competitor: bool | None  # 精密化に失敗した仮説があれば None
    common: tuple[PhasePair, ...]
    only_a: tuple[tuple[PhaseInstance, bool], ...]  # (相, スケールが下限まで落ちたか)
    only_b: tuple[tuple[PhaseInstance, bool], ...]
    regions: tuple[ResidualRegion, ...]
    residual_note: str | None
    same_basin: bool | None
    basin_note: str | None
    failed_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        """素の型だけの dict (非有限値は None)。"""
        failed = bool(self.failed_ids)
        fit = {
            key: _values(_metric(self.a, key), _metric(self.b, key), comparable=not failed)
            for key in ("rwp", "gof", "chi2")
        }
        for key in ("n_params", "n_obs"):
            row = _values(_metric(self.a, key), _metric(self.b, key), comparable=not failed)
            fit[key] = {k: None if v is None else int(v) for k, v in row.items()}
        evidence = _values(self.evidence_a, self.evidence_b, comparable=not failed)
        delta = evidence["delta"]
        better = None if not delta else (self.a.id if delta > 0 else self.b.id)
        return {
            "hypothesis_a": self.a.id,
            "hypothesis_b": self.b.id,
            "failed_ids": list(self.failed_ids),
            "fit": fit,
            "evidence": {
                "backend": self.evidence_backend,
                **evidence,
                "better": better,
                "close_competitor": self.close_competitor,
            },
            "phases": {
                "common": [self._pair_dict(p) for p in self.common],
                "only_in_a": [_phase_dict(p, gone) for p, gone in self.only_a],
                "only_in_b": [_phase_dict(p, gone) for p, gone in self.only_b],
            },
            "residual": {
                "regions": [
                    {
                        "two_theta": [round(x, 4) for x in r.two_theta],
                        "chi2": _values(r.chi2_a, r.chi2_b),
                        "net_unexplained": {"a": r.net_a, "b": r.net_b},
                    }
                    for r in self.regions
                ],
                "note": self.residual_note,
            },
            "basin": {
                "same_basin": self.same_basin,
                "note": self.basin_note,
                "multistart_a": _multistart(self.a),
                "multistart_b": _multistart(self.b),
            },
        }

    def _pair_dict(self, pair: PhasePair) -> dict:
        usable = not (self.failed_ids or pair.vanished_a or pair.vanished_b)
        return {
            "phase_ref": pair.a.phase_ref,
            "same_structure_ref": pair.a.structure_ref == pair.b.structure_ref,
            "a": _phase_dict(pair.a, pair.vanished_a),
            "b": _phase_dict(pair.b, pair.vanished_b),
            # 失敗した仮説や消えた相の格子は決まっていないので、差を出さない
            "delta": _lattice_delta(pair.a, pair.b) if usable else None,
        }


def diff_hypotheses(
    a: Hypothesis,
    b: Hypothesis,
    *,
    backend: RefinementBackend,
    two_theta: np.ndarray | None = None,
    intensity: np.ndarray | None = None,
    background_terms: int = 0,
    evidence: EvidenceBackend | None = None,
    failed_ids: Collection[str] = (),
) -> HypothesisDiff:
    """同じ観測を精密化した 2 つの仮説を比べる。再精密化はしない。

    残差は、精密化後の相から計算し直したパターンに背景 (精密化と同じ項数の Chebyshev) を足して求める。
    記録された Rwp を再現できなければ、別のパターンを比べることになるので区間を返さない。

    :param background_terms: 精密化で相と一緒に合わせた背景の項数
    :param failed_ids: 記録の上では有限でも、失敗として扱う仮説の id (joint 検証だけが失敗したなど)
    """
    evidence = evidence or BICBackend()
    failed = tuple(h.id for h in (a, b) if h.id in failed_ids or not _refined(h))
    scores = {
        h.id: None if h.id in failed else finite_or_none(evidence.score(h.metrics).value)
        for h in (a, b)
    }
    gone_a, gone_b = (set(vanished_phases(backend, h.phases)) for h in (a, b))
    pairs, only_a, only_b = _match(a.phases, b.phases)
    common = tuple(
        PhasePair(a.phases[i], b.phases[j], vanished_a=i in gone_a, vanished_b=j in gone_b)
        for i, j in pairs
    )

    regions: tuple[ResidualRegion, ...] = ()
    if failed:
        residual_note: str | None = f"精密化に失敗した仮説 {list(failed)} があるため、残差を比べていません。"
    elif two_theta is None or intensity is None:
        residual_note = "観測パターンが無いため、残差を比べていません。"
    else:
        regions, residual_note = _residual(a, b, backend, two_theta, intensity, background_terms)

    same_basin, basin_note = _basin(a, b, common, comparable=not (failed or only_a or only_b))
    return HypothesisDiff(
        a=a,
        b=b,
        evidence_backend=evidence.name,
        evidence_a=scores[a.id],
        evidence_b=scores[b.id],
        close_competitor=None if failed else rank((a, b), evidence)[1].close_competitor,
        common=common,
        only_a=tuple((a.phases[i], i in gone_a) for i in only_a),
        only_b=tuple((b.phases[j], j in gone_b) for j in only_b),
        regions=regions,
        residual_note=residual_note,
        same_basin=same_basin,
        basin_note=basin_note,
        failed_ids=failed,
    )


def _refined(h: Hypothesis) -> bool:
    m = h.metrics
    return m is not None and math.isfinite(m.chi2) and math.isfinite(m.rwp)


def _metric(h: Hypothesis, key: str) -> float | None:
    return None if h.metrics is None else getattr(h.metrics, key)


def _values(a: float | None, b: float | None, *, comparable: bool = True) -> dict:
    a, b = finite_or_none(a), finite_or_none(b)
    return {"a": a, "b": b, "delta": b - a if comparable and a is not None and b is not None else None}


def _multistart(h: Hypothesis) -> dict | None:
    found = None if h.metrics is None else h.metrics.multistart
    return None if found is None else dict(found)


def _phase_dict(phase: PhaseInstance, vanished: bool) -> dict:
    cell = phase.lattice
    return {
        "phase_ref": phase.phase_ref,
        "structure_ref": phase.structure_ref,
        "scale": finite_or_none(phase.scale),
        "vanished": vanished,
        "lattice": {k: finite_or_none(getattr(cell, k)) for k in ("a", "b", "c", *_ANGLES)},
        "sigma": {k: finite_or_none(v) for k, v in cell.sigma.items()},
        "volume": finite_or_none(cell.volume()),
    }


def _lattice_delta(a: PhaseInstance, b: PhaseInstance) -> dict:
    def percent(x: float, y: float) -> float | None:
        return finite_or_none(100.0 * (y - x) / x) if x else None

    return {
        **{f"{k}_pct": percent(getattr(a.lattice, k), getattr(b.lattice, k)) for k in ("a", "b", "c")},
        **{f"{k}_deg": finite_or_none(getattr(b.lattice, k) - getattr(a.lattice, k)) for k in _ANGLES},
        "volume_pct": percent(a.lattice.volume(), b.lattice.volume()),
        "scale_pct": percent(a.scale, b.scale),
    }


def _match(
    a: Sequence[PhaseInstance], b: Sequence[PhaseInstance]
) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    """``phase_ref`` の同じ相を 1 対 1 で対にする。同じ名前が複数あるときは、CIF の同じ相を先に選ぶ。"""
    left = list(range(len(b)))
    pairs: dict[int, int] = {}
    for same_structure in (True, False):
        for i, phase in enumerate(a):
            if i in pairs:
                continue
            for j in left:
                if b[j].phase_ref == phase.phase_ref and (
                    not same_structure or b[j].structure_ref == phase.structure_ref
                ):
                    pairs[i] = j
                    left.remove(j)
                    break
    return sorted(pairs.items()), [i for i in range(len(a)) if i not in pairs], left


def _basin(
    a: Hypothesis, b: Hypothesis, common: tuple[PhasePair, ...], *, comparable: bool
) -> tuple[bool | None, str | None]:
    """同じ相の組から始めた 2 つの解が、同じ解に落ちたか (``cluster_basins`` と同じ基準)。"""
    if not comparable or not common:
        return None, "相の組が違うか、精密化に失敗しているため、同じ解かどうかは比べられません。"
    if any(p.a.structure_ref != p.b.structure_ref for p in common):
        return None, "同じ名前の相の構造 (CIF) が違うため、同じ解かどうかは比べられません。"
    if any(p.vanished_a or p.vanished_b for p in common):
        return None, "スケールが 0 まで下がった相があるため、同じ解かどうかは比べられません。"

    def result(phases: tuple[PhaseInstance, ...], m: RefinementMetrics) -> RefinementResult:
        return RefinementResult(
            phases=phases, chi2=m.chi2, rwp=m.rwp, n_obs=m.n_obs, n_params=m.n_params,
            converged=True, n_cycles=0,
        )

    found = cluster_basins(
        [
            result(tuple(p.a for p in common), a.metrics),
            result(tuple(p.b for p in common), b.metrics),
        ]
    )
    return len(found) == 1, None


def _residual(
    a: Hypothesis,
    b: Hypothesis,
    backend: RefinementBackend,
    two_theta: np.ndarray,
    intensity: np.ndarray,
    background_terms: int,
) -> tuple[tuple[ResidualRegion, ...], str | None]:
    x = np.asarray(two_theta, dtype=float)
    y = np.asarray(intensity, dtype=float)
    weights = default_weights(y)
    calculated = []
    for h in (a, b):
        try:
            calc, rwp = _recalculated(h, backend, x, y, weights, background_terms)
        except Exception as exc:  # エンジンごとに例外の型が違う。他の項目の比較は捨てない
            return (), f"{h.id} の計算パターンを得られず、残差を比べていません ({type(exc).__name__}: {exc})。"
        if not abs(rwp - h.metrics.rwp) <= _RWP_TOLERANCE:
            return (), (
                f"{h.id} の計算パターンを作り直すと Rwp が {rwp:.2f} % になり、精密化の {h.metrics.rwp:.2f} %"
                " と合わないため、残差を比べていません。"
            )
        calculated.append(calc)
    return _regions(x, y, weights, *calculated), None


def _recalculated(
    h: Hypothesis,
    backend: RefinementBackend,
    x: np.ndarray,
    y: np.ndarray,
    weights: np.ndarray,
    terms: int,
) -> tuple[np.ndarray, float]:
    """精密化後の相から計算し直したパターン (背景込み) と、その Rwp。"""
    root = np.sqrt(weights)
    span = max(float(x[-1] - x[0]), 1e-12)
    basis = (
        np.polynomial.chebyshev.chebvander(2.0 * (x - x[0]) / span - 1.0, terms - 1)
        if terms
        else np.zeros((x.size, 0))
    )

    def solve(columns: np.ndarray, target: np.ndarray) -> np.ndarray:
        if not columns.shape[1]:
            return np.zeros_like(target)
        return columns @ np.linalg.lstsq(root[:, None] * columns, root * target, rcond=None)[0]

    def rwp(calc: np.ndarray) -> float:
        total = float(np.sum(weights * y**2))
        return 100.0 * math.sqrt(float(np.sum(weights * (y - calc) ** 2)) / total) if total > 0 else 0.0

    pattern = np.asarray(backend.simulate(h.phases, x), dtype=float)
    calc = pattern + solve(basis, y - pattern)
    found = rwp(calc)
    if abs(found - h.metrics.rwp) <= _RWP_TOLERANCE:
        return calc, found
    # 背景を合わせない GSAS-II の精密化は、ヒストグラムのスケールも動かす。その値は仮説に残らないので、
    # 全体のスケールを合わせ直す。エンジンが足す定数の背景は、スケールを 2 倍にした計算との差で分ける
    doubled = [p.with_updates(scale=2.0 * p.scale) for p in h.phases]
    peaks = np.asarray(backend.simulate(doubled, x), dtype=float) - pattern
    fixed = pattern - peaks
    rescaled = fixed + solve(np.column_stack([peaks, basis]), y - fixed)
    return (rescaled, rwp(rescaled)) if abs(rwp(rescaled) - h.metrics.rwp) <= _RWP_TOLERANCE else (calc, found)


def _regions(
    x: np.ndarray, y: np.ndarray, weights: np.ndarray, calc_a: np.ndarray, calc_b: np.ndarray
) -> tuple[ResidualRegion, ...]:
    """χ² の差が最も大きい点から順に、重ならない区間を取る。χ² の差の大きい順に返す。"""
    chi_a, chi_b = weights * (y - calc_a) ** 2, weights * (y - calc_b) ** 2
    left = np.abs(chi_b - chi_a)
    # 丸めの差だけの 2 仮説に区間を作らない
    floor = max(0.01 * float(left.sum()), 1e-9 * float(np.sum(weights * y**2)))
    free = np.ones(x.size, dtype=bool)
    found: list[ResidualRegion] = []
    for _ in range(4 * _MAX_REGIONS):
        center = int(np.argmax(np.where(free, left, -1.0)))
        if not free[center] or not left[center] > 0:
            break
        lo = hi = center
        while lo > 0 and free[lo - 1] and x[center] - x[lo - 1] <= _HALF_WIDTH_DEG:
            lo -= 1
        while hi < x.size - 1 and free[hi + 1] and x[hi + 1] - x[center] <= _HALF_WIDTH_DEG:
            hi += 1
        part = slice(lo, hi + 1)
        free[part] = False
        sum_a, sum_b = float(chi_a[part].sum()), float(chi_b[part].sum())
        if abs(sum_b - sum_a) <= floor:
            continue
        seen, got_a, got_b = (float(v[part].sum()) for v in (y, calc_a, calc_b))
        size = max(seen, got_a, got_b)
        net_a, net_b = (((seen - got) / size) if size > 0 else None for got in (got_a, got_b))
        found.append(ResidualRegion((float(x[lo]), float(x[hi])), sum_a, sum_b, net_a, net_b))
    found.sort(key=lambda r: (-abs(r.chi2_b - r.chi2_a), r.two_theta))
    return tuple(found[:_MAX_REGIONS])
