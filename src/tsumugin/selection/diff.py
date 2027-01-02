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
from ..backends.base import RefinementBackend, default_weights, vanished_phases
from ..evidence.base import EvidenceBackend
from ..evidence.ic import BICBackend
from ..evidence.ranking import rank
from ..model import Hypothesis, PhaseInstance

__all__ = ["HypothesisDiff", "PhasePair", "ResidualRegion", "diff_hypotheses"]

_HALF_WIDTH_DEG = 0.5  # 1 つの区間の半幅。実験室データの線 1 本と、格子のずれで割れた対が収まる
_MAX_REGIONS = 8
# 計算し直したパターンの当てはまりが記録より悪くてよい幅。超えたら別のパターンを見ているので使わない。
# 背景の高いデータでは Rwp の全体が 1 % に満たないので、χ² でも見る (雑音の水準より良い一致は求めない)
_RWP_TOLERANCE = 0.5  # ポイント
_CHI2_TOLERANCE = 0.05
# 2 仮説の χ² の差 (点ごとの絶対値の和) がどちらの値も超えなければ、収束の仕方の違いとみなす。割合だけで
# 見ると、χ² の大きいデータで弱い相の寄与が「差なし」に埋もれる
_SAME_PATTERN = 1e-3
_SAME_PATTERN_CHI2 = 10.0  # 僅差とみなす ΔBIC と同じ
# 下限を公開しないエンジンで、他の相に比べてスケールがこれより小さい相は、消えているかもしれない
_DOUBTFUL_SCALE = 1e-6
# 同じ解とみなす幅。格子 0.1 % のずれは線幅より小さい
_SAME_LENGTH = 1e-3
_SAME_ANGLE_DEG = 0.1
_SAME_SCALE_RATIO = 0.02
_SAME_RWP = 0.1
_ANGLES = ("alpha", "beta", "gamma")


@dataclass(frozen=True)
class PhasePair:
    """両方の仮説にある同じ ``phase_ref`` の相。"""

    a: PhaseInstance
    b: PhaseInstance
    # スケールが下限まで落ち、格子が意味を持たない。None はエンジンが下限を公開せず判定できない
    vanished_a: bool | None = False
    vanished_b: bool | None = False


@dataclass(frozen=True)
class ResidualRegion:
    """2 つの仮説で当てはまりが大きく違う 2θ の区間。"""

    two_theta: tuple[float, float]
    chi2_a: float
    chi2_b: float
    difference: float  # 点ごとの χ² の差の絶対値の和。a と b が別の線を外していても打ち消し合わない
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
    only_a: tuple[tuple[PhaseInstance, bool | None], ...]  # (相, スケールが下限まで落ちたか)
    only_b: tuple[tuple[PhaseInstance, bool | None], ...]
    regions: tuple[ResidualRegion, ...]
    covered: float | None  # 2 仮説の χ² の差のうち regions が占める割合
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
                        "difference": r.difference,
                        "net_unexplained": {"a": r.net_a, "b": r.net_b},
                    }
                    for r in self.regions
                ],
                "covered": self.covered,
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
    if a.id == b.id:
        # 別々の解析の仮説は番号が重なる。id で答えるので、どちらのことか区別できなくなる
        raise ValueError(f"2 つの仮説の id が同じです: {a.id} (replace で別の id を付けてください)")
    evidence = evidence or BICBackend()
    failed = tuple(h.id for h in (a, b) if h.id in failed_ids or not _refined(h))
    scores = {
        h.id: None if h.id in failed else finite_or_none(evidence.score(h.metrics).value)
        for h in (a, b)
    }
    gone_a, gone_b = (_vanished(backend, h.phases) for h in (a, b))
    pairs, only_a, only_b = _match(a.phases, b.phases)
    common = tuple(
        PhasePair(a.phases[i], b.phases[j], vanished_a=gone_a[i], vanished_b=gone_b[j])
        for i, j in pairs
    )

    regions: tuple[ResidualRegion, ...] = ()
    covered: float | None = None
    if failed:
        residual_note: str | None = f"精密化に失敗した仮説 {list(failed)} があるため、残差を比べていません。"
    elif two_theta is None or intensity is None:
        residual_note = "観測パターンが無いため、残差を比べていません。"
    else:
        regions, covered, residual_note = _residual(a, b, backend, two_theta, intensity, background_terms)

    same_basin, basin_note = _basin(a, b, common, comparable=not (failed or only_a or only_b))
    return HypothesisDiff(
        a=a,
        b=b,
        evidence_backend=evidence.name,
        evidence_a=scores[a.id],
        evidence_b=scores[b.id],
        close_competitor=None if failed else rank((a, b), evidence)[1].close_competitor,
        common=common,
        only_a=tuple((a.phases[i], gone_a[i]) for i in only_a),
        only_b=tuple((b.phases[j], gone_b[j]) for j in only_b),
        regions=regions,
        covered=covered,
        residual_note=residual_note,
        same_basin=same_basin,
        basin_note=basin_note,
        failed_ids=failed,
    )


def _refined(h: Hypothesis) -> bool:
    m = h.metrics
    return m is not None and math.isfinite(m.chi2) and math.isfinite(m.rwp)


def _vanished(
    backend: RefinementBackend, phases: Sequence[PhaseInstance]
) -> tuple[bool | None, ...]:
    gone = vanished_phases(backend, phases)
    unknown = None if getattr(backend, "scale_floor", None) is None else False
    return tuple(True if i in gone or p.scale <= 0 else unknown for i, p in enumerate(phases))


def _metric(h: Hypothesis, key: str) -> float | None:
    return None if h.metrics is None else getattr(h.metrics, key)


def _values(a: float | None, b: float | None, *, comparable: bool = True) -> dict:
    a, b = finite_or_none(a), finite_or_none(b)
    return {"a": a, "b": b, "delta": b - a if comparable and a is not None and b is not None else None}


def _multistart(h: Hypothesis) -> dict | None:
    found = None if h.metrics is None else h.metrics.multistart
    return None if found is None else dict(found)


def _phase_dict(phase: PhaseInstance, vanished: bool | None) -> dict:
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
    }


def _length_gap(a: PhaseInstance, b: PhaseInstance) -> float:
    pairs = ((getattr(a.lattice, k), getattr(b.lattice, k)) for k in ("a", "b", "c"))
    return max(abs(y - x) / x if x > 0 else math.inf for x, y in pairs)


def _match(
    a: Sequence[PhaseInstance], b: Sequence[PhaseInstance]
) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    """``phase_ref`` の同じ相を 1 対 1 で対にする。

    同じ名前が複数あるときは、CIF の同じもの、格子の近いものの順に選ぶ。
    """
    candidates = sorted(
        (p.structure_ref != q.structure_ref, _length_gap(p, q), i, j)
        for i, p in enumerate(a)
        for j, q in enumerate(b)
        if p.phase_ref == q.phase_ref
    )
    pairs: dict[int, int] = {}
    for _, _, i, j in candidates:
        if i not in pairs and j not in pairs.values():
            pairs[i] = j
    return (
        sorted(pairs.items()),
        [i for i in range(len(a)) if i not in pairs],
        [j for j in range(len(b)) if j not in pairs.values()],
    )


def _basin(
    a: Hypothesis, b: Hypothesis, common: tuple[PhasePair, ...], *, comparable: bool
) -> tuple[bool | None, str | None]:
    """同じ相の組から始めた 2 つの解が、同じ解に落ちたか。

    格子が近くても片方だけデータに合っていれば別の解なので、当てはまりも比べる。スケールは全体の倍率が
    仮説の外 (GSAS-II のヒストグラムのスケール) へ逃げうるので、相どうしの比だけを見る。
    """
    if not comparable or not common:
        return None, "相の組が違うか、精密化に失敗しているため、同じ解かどうかは比べられません。"
    if any(p.a.structure_ref != p.b.structure_ref for p in common):
        return None, "同じ名前の相の構造 (CIF) が違うため、同じ解かどうかは比べられません。"
    if any(p.vanished_a or p.vanished_b for p in common):
        return None, "スケールが 0 まで下がった相があるため、同じ解かどうかは比べられません。"
    for side, h in (("a", a), ("b", b)):
        largest = max(p.scale for p in h.phases)
        if any(
            getattr(p, f"vanished_{side}") is None
            and getattr(p, side).scale < _DOUBTFUL_SCALE * largest
            for p in common
        ):
            return None, (
                f"{h.id} にスケールが極端に小さく、消えたかどうか分からない相があるため、"
                "同じ解かどうかは比べられません。"
            )
    if any(not math.isfinite(p.a.lattice.volume() + p.b.lattice.volume()) for p in common):
        return None, "格子の角度が分からない相があるため、同じ解かどうかは比べられません。"
    ratios = [p.b.scale / p.a.scale for p in common]
    ma, mb = a.metrics, b.metrics
    same = (
        all(_length_gap(p.a, p.b) <= _SAME_LENGTH for p in common)
        and all(
            abs(getattr(p.b.lattice, k) - getattr(p.a.lattice, k)) <= _SAME_ANGLE_DEG
            for p in common
            for k in _ANGLES
        )
        and max(ratios) <= (1.0 + _SAME_SCALE_RATIO) * min(ratios)
        and abs(mb.rwp - ma.rwp) <= _SAME_RWP
    )
    if same and abs(mb.chi2 - ma.chi2) > _SAME_PATTERN_CHI2:
        return None, (
            f"格子とスケールの比はほぼ同じですが、χ² が {abs(mb.chi2 - ma.chi2):.3g} 違います。"
            "片方が収束しきっていない可能性があり、同じ解とは言えません。"
        )
    return same, None


def _residual(
    a: Hypothesis,
    b: Hypothesis,
    backend: RefinementBackend,
    two_theta: np.ndarray,
    intensity: np.ndarray,
    background_terms: int,
) -> tuple[tuple[ResidualRegion, ...], float | None, str | None]:
    x = np.asarray(two_theta, dtype=float)
    y = np.asarray(intensity, dtype=float)
    weights = default_weights(y)
    calculated = []
    for h in (a, b):
        try:
            calc, rwp = _recalculated(h, backend, x, y, weights, background_terms)
        except Exception as exc:  # エンジンごとに例外の型が違う。他の項目の比較は捨てない
            return (), None, f"{h.id} の計算パターンを得られず、残差を比べていません ({type(exc).__name__}: {exc})。"
        if not _reproduced(rwp, h, weights, y):
            return (), None, (
                f"{h.id} の計算パターンを作り直すと Rwp が {rwp:.3g} % になり、精密化の {h.metrics.rwp:.3g} %"
                " と合わないため、残差を比べていません。"
            )
        calculated.append(calc)
    chi_a, chi_b = (weights * (y - calc) ** 2 for calc in calculated)
    gap = float(np.abs(chi_b - chi_a).sum())
    fits = (float(chi_a.sum()), float(chi_b.sum()))
    limit = max(
        1e-9 * float(np.sum(weights * y**2)), min(_SAME_PATTERN_CHI2, _SAME_PATTERN * min(fits))
    )
    missed = abs((fits[1] - fits[0]) - (b.metrics.chi2 - a.metrics.chi2))
    if missed > max(limit, 0.1 * gap):
        return (), None, (
            f"計算し直した χ² の差が精密化の記録と {missed:.3g} 食い違い、2 仮説の差 (点ごとの和で {gap:.3g}) に"
            "比べて小さくないため、残差を比べていません。"
        )
    if gap <= limit:
        return (), None, "2 つの仮説の計算パターンは実質同じで、残差に意味のある差はありません。"
    return (*_regions(x, y, weights, *calculated), None)


def _reproduced(rwp: float, h: Hypothesis, weights: np.ndarray, y: np.ndarray) -> bool:
    """計算し直したパターンが、記録より悪くないか。

    GSAS-II の記録は最後のシフトを当てる前の計算なので、計算し直した方が良いことはある。別のパターンを見ている
    なら必ず悪くなるので、悪い側だけを見る。
    """
    chi2 = (rwp / 100.0) ** 2 * float(np.sum(weights * y**2))
    allowed = _CHI2_TOLERANCE * max(h.metrics.chi2, float(y.size))
    return rwp - h.metrics.rwp <= _RWP_TOLERANCE and chi2 - h.metrics.chi2 <= allowed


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

    # GSAS-II の simulate は CIF の角度で計算する。精密化で動いた角度を使う入口があればそちらを使う
    simulate = getattr(backend, "simulate_refined", backend.simulate)
    pattern = np.asarray(simulate(h.phases, x), dtype=float)
    calc = pattern + solve(basis, y - pattern)
    if terms:
        return calc, rwp(calc)
    # 背景を合わせない GSAS-II の精密化は、ヒストグラムのスケールも動かす。その値は仮説に残らないので、
    # 全体のスケールを合わせ直したものと、記録の Rwp に近い方を採る。エンジンが足す定数の背景は、スケールを
    # 2 倍にした計算との差で分ける
    doubled = [p.with_updates(scale=2.0 * p.scale) for p in h.phases]
    peaks = np.asarray(simulate(doubled, x), dtype=float) - pattern
    fixed = pattern - peaks
    rescaled = fixed + solve(peaks[:, None], y - fixed)
    best = min((calc, rescaled), key=lambda c: abs(rwp(c) - h.metrics.rwp))
    return best, rwp(best)


def _regions(
    x: np.ndarray, y: np.ndarray, weights: np.ndarray, calc_a: np.ndarray, calc_b: np.ndarray
) -> tuple[tuple[ResidualRegion, ...], float | None]:
    """χ² の差が最も大きい点から順に取った、重ならない区間 (差の大きい順) と、それらが占める差の割合。

    差が広い範囲に散らばっていると、どの区間も小さい。区間の一覧だけでは「差が無い」と区別できないので、
    割合も返す。
    """
    chi_a, chi_b = weights * (y - calc_a) ** 2, weights * (y - calc_b) ** 2
    gap = np.abs(chi_b - chi_a)
    total = float(gap.sum())
    if not total > 0:
        return (), None
    free = np.ones(x.size, dtype=bool)
    found: list[ResidualRegion] = []
    for _ in range(4 * _MAX_REGIONS):
        center = int(np.argmax(np.where(free, gap, -1.0)))
        if not free[center] or not gap[center] > 0:
            break
        lo = hi = center
        while lo > 0 and free[lo - 1] and x[center] - x[lo - 1] <= _HALF_WIDTH_DEG:
            lo -= 1
        while hi < x.size - 1 and free[hi + 1] and x[hi + 1] - x[center] <= _HALF_WIDTH_DEG:
            hi += 1
        part = slice(lo, hi + 1)
        free[part] = False
        seen, got_a, got_b = (float(v[part].sum()) for v in (y, calc_a, calc_b))
        size = max(seen, got_a, got_b)
        net_a, net_b = (((seen - got) / size) if size > 0 else None for got in (got_a, got_b))
        found.append(
            ResidualRegion(
                two_theta=(float(x[lo]), float(x[hi])),
                chi2_a=float(chi_a[part].sum()),
                chi2_b=float(chi_b[part].sum()),
                difference=float(gap[part].sum()),
                net_a=net_a,
                net_b=net_b,
            )
        )
    found.sort(key=lambda r: (-r.difference, r.two_theta))
    # 最大の区間に比べて無視できる区間は並べない (落とした分は割合に表れる)
    kept = tuple(r for r in found[:_MAX_REGIONS] if r.difference >= 0.01 * found[0].difference)
    return kept, sum(r.difference for r in kept) / total
