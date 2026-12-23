"""新相の追加が**有意か**を、残差の自己相関を考慮して測る (設計: docs/design/phase-acceptance-significance/)。

固定の Rwp 低下幅は点数と雑音の大きさで意味が変わる。点数をそのまま使う bic (`engine._model_bic`) は、
残差が隣の点と似た値を取る (合わせ残しがある) パターンで独立な観測を数えすぎ、偽相を通す。

ここでは規格化した残差 ``z = (Yobs − Ycalc)/σ`` を**白色化**してから bic で比べる (一般化最小二乗)。
雑音の相関は、母数の多い追加**後**の残差を次数 p の自己回帰とみなして見積もり、同じ係数で両方の残差から
「隣から予測できる分」を除く:

    ΔBIC = n·ln(Σe²_after / Σe²_before) + k·ln(n)        (負 = 追加を支持)

雑音の分散は未知として消えるので、σ の一律の誤り (GoF ≠ 1) は判定を変えない。滑らかな合わせ残しは
隣から予測できるため、偽相がそれを吸っても Σe² は下がらない。鋭い回折線は予測できないので、欠けていた
相を足せば下がる。ただし主相の鋭い合わせ残しが大きいパターンでは真の少数相も支持しないことがある
(実測) ので、`PhaseIdConfig.significance_acceptance` の既定は False = 観測値として載せるだけ。numpy のみ。

相関を追加後の残差から取るのは、追加前の残差には欠けた相そのものが残っていて雑音の見本にならないため。
追加後のモデルに有利な偏りになるが、母数の罰に比べて小さい (実測は benchmark の README)。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Sequence

import numpy as np

if TYPE_CHECKING:
    from ..autorietveld.model import AutoRietveldResult

__all__ = [
    "PhaseSignificance",
    "autocorrelation_time",
    "phase_addition_significance",
    "significance_of_results",
]

#: 自己回帰の次数。境界の件 (CuO 1 件) は次数で判定が変わる (docs/benchmark/phase-acceptance)。
AR_ORDER = 20
#: 判定に要る最小の点数 (自己相関を次数ぶん見積もれる長さ)。
_MIN_POINTS = 5 * AR_ORDER


@dataclass(frozen=True)
class PhaseSignificance:
    """相を 1 つ足したことによる改善の有意性。

    :param delta_bic: 自己相関を考慮した ΔBIC (追加後 − 追加前)。負 = 追加を支持
    :param chi2_ratio: ``χ²_after / χ²_before`` (補正なし。同じ点・同じ σ)。1 以上 = 追加後の方が
        合っていない = 試行の精密化が追加前の解に届いていない
    :param n_points: 比較に使った点数
    :param autocorrelation_time: 追加後の残差の相関の長さ (点数; 1 = 無相関)。**観測値**
    :param n_effective: 有効な独立点数 ``n_points / autocorrelation_time``。**観測値** (判定は ΔBIC)
    :param extra_params: 追加で増えた母数の数
    """

    delta_bic: float
    chi2_ratio: float
    n_points: int
    autocorrelation_time: float
    n_effective: float
    extra_params: int

    @property
    def trial_fit_worse(self) -> bool:
        """追加後の方が合っていない (相の有無ではなく、試行の精密化の失敗を疑う)。"""
        return self.chi2_ratio >= 1.0

    @property
    def significant(self) -> bool:
        return self.delta_bic < 0.0 and not self.trial_fit_worse

    def to_dict(self) -> dict[str, Any]:
        return {
            "significant": self.significant,
            "delta_bic": self.delta_bic,
            "chi2_ratio": self.chi2_ratio,
            "trial_fit_worse": self.trial_fit_worse,
            "n_points": self.n_points,
            "autocorrelation_time": self.autocorrelation_time,
            "n_effective": self.n_effective,
            "extra_params": self.extra_params,
        }


def _autocovariance(z: np.ndarray, max_lag: int) -> np.ndarray:
    """遅れ 0..max_lag の自己共分散の和 (点数で割らない・平均を引かない)。"""
    # FFT で計算する (0 詰めで巡回を避ける)
    size = 1 << int(math.ceil(math.log2(2 * z.size)))
    spectrum = np.fft.rfft(z, size)
    return np.fft.irfft(spectrum * np.conj(spectrum), size)[: max_lag + 1]


def autocorrelation_time(z: "Sequence[float] | np.ndarray") -> float:
    """規格化した残差の積分自己相関時間 ``1 + 2Σρ_k`` (点数; 1 以上、点数以下)。

    和は ρ_k が雑音の水準 ``2/√N`` を下回る手前で打ち切る。平均は引かない — 残差の平均が 0 で
    ないこと自体が合わせ残しだからである。
    """
    arr = np.asarray(z, dtype=float)
    n = arr.size
    if n < 2 or not np.any(arr):
        return 1.0
    acov = _autocovariance(arr, n - 1)
    rho = acov / acov[0]
    below = np.nonzero(rho[1:] < 2.0 / math.sqrt(n))[0]
    stop = int(below[0]) + 1 if below.size else n
    tau = 1.0 + 2.0 * float(np.sum(rho[1:stop]))
    return float(min(max(tau, 1.0), n))


def _whitening_filter(z: np.ndarray, order: int) -> np.ndarray:
    """``z`` を次数 ``order`` の自己回帰とみなした白色化の係数 (畳み込むと予測の残りになる)。"""
    acov = _autocovariance(z, order)
    lags = np.abs(np.subtract.outer(np.arange(order), np.arange(order)))
    # 1e-9: ほぼ完全に予測できる残差で行列が特異になるのを防ぐ
    matrix = acov[lags] + 1e-9 * acov[0] * np.eye(order)
    return np.concatenate(([1.0], -np.linalg.solve(matrix, acov[1:])))


def phase_addition_significance(
    residual_before: "Sequence[float] | np.ndarray",
    residual_after: "Sequence[float] | np.ndarray",
    sigma: "Sequence[float] | np.ndarray",
    *,
    extra_params: int,
) -> PhaseSignificance | None:
    """同じ点の追加前後の残差から有意性を測る。測れないときは None (0 や「有意」に縮退させない)。

    :param residual_before: 追加前の ``Yobs − Ycalc``
    :param residual_after: 追加後の ``Yobs − Ycalc`` (同じ点)
    :param sigma: 各点の標準偏差。0・非有限の点は除く
    :param extra_params: 追加で増えた母数の数 (1 以上)
    """
    r0 = np.asarray(residual_before, dtype=float)
    r1 = np.asarray(residual_after, dtype=float)
    s = np.asarray(sigma, dtype=float)
    if not (r0.shape == r1.shape == s.shape) or r0.ndim != 1 or extra_params < 1:
        return None
    ok = np.isfinite(s) & (s > 0) & np.isfinite(r0) & np.isfinite(r1)
    n = int(np.count_nonzero(ok))
    if n < _MIN_POINTS:
        return None
    z0 = r0[ok] / s[ok]
    z1 = r1[ok] / s[ok]
    chi0 = float(np.dot(z0, z0))
    chi1 = float(np.dot(z1, z1))
    if not (chi0 > 0.0 and chi1 > 0.0):
        return None
    whiten = _whitening_filter(z1, AR_ORDER)
    e0 = np.convolve(z0, whiten, mode="valid")
    e1 = np.convolve(z1, whiten, mode="valid")
    power0 = float(np.dot(e0, e0))
    power1 = float(np.dot(e1, e1))
    if not (power0 > 0.0 and power1 > 0.0):
        return None
    m = n - AR_ORDER
    tau = autocorrelation_time(z1)
    return PhaseSignificance(
        delta_bic=float(m * math.log(power1 / power0) + extra_params * math.log(m)),
        chi2_ratio=chi1 / chi0, n_points=n, autocorrelation_time=tau, n_effective=n / tau,
        extra_params=int(extra_params),
    )


def significance_of_results(
    before: "AutoRietveldResult", after: "AutoRietveldResult", *, assumed_params: int
) -> PhaseSignificance | None:
    """2 つの精密化結果 (同じフレームの追加前・後) から有意性を測る。測れないときは None。

    残差は**先頭のヒストグラム**のもの (`AutoRietveldResult.residual_*` の定義)。母数の増分は両者の
    ``n_params`` の差と ``assumed_params`` の**大きい方** — 差をそのまま使うと、追加後だけ段が revert
    されたとき差が小さく (負にも) なり罰が消える。``n_params`` は revert されなかった最後の段から取る
    (TOPAS の revert した段は試した母数、失敗した段は 0 を持ち、残差の状態と合わない)。
    """
    if not before.residual_two_theta or before.residual_two_theta != after.residual_two_theta:
        return None
    counted = 0
    accepted = [[s.n_params for s in r.stage_results if not s.reverted] for r in (before, after)]
    if all(accepted):
        counted = accepted[1][-1] - accepted[0][-1]
    return phase_addition_significance(
        before.residual_intensity, after.residual_intensity, before.residual_sigma,
        extra_params=max(int(counted), int(assumed_params), 1),
    )
