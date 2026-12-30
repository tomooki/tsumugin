"""新相の追加の有意性 (残差の自己相関を考慮した ΔBIC) — 真の少数相と偽相の両方向 (GSAS 非依存)。"""

from __future__ import annotations

import numpy as np
import pytest

from tsumugin.insitu.acceptance import (
    autocorrelation_time,
    phase_addition_significance,
    significance_of_results,
)

X = np.arange(10.0, 70.0, 0.02)
K = 12


def _peaks(centers, height, width=0.05, x=X):
    return sum(height * np.exp(-0.5 * ((x - c) / width) ** 2) for c in centers)


def _rwp_gain(r0, r1, s):
    return 1.0 - float(np.sqrt(np.sum((r1 / s) ** 2) / np.sum((r0 / s) ** 2)))


def test_white_noise_has_unit_autocorrelation_time():
    z = np.random.default_rng(0).normal(size=5000)
    assert autocorrelation_time(z) == pytest.approx(1.0, abs=0.15)


def test_autocorrelation_time_recovers_known_ar1_value():
    """AR(1) の積分自己相関時間は (1+φ)/(1−φ) — 式と打ち切りの両方をこの既知の値で縛る。"""
    rng = np.random.default_rng(1)
    phi, e = 0.8, rng.normal(size=60000)
    z = np.empty_like(e)
    z[0] = e[0]
    for i in range(1, e.size):
        z[i] = phi * z[i - 1] + e[i]
    assert autocorrelation_time(z) == pytest.approx((1 + phi) / (1 - phi), rel=0.15)


def test_autocorrelation_time_is_bounded():
    assert autocorrelation_time(np.ones(500)) <= 500
    assert autocorrelation_time(np.zeros(500)) == 1.0
    # 交互に符号が変わる残差 (負の相関) を「点数より多い独立点」にしない
    assert autocorrelation_time(np.tile([1.0, -1.0], 250)) == 1.0


def test_true_minor_phase_below_one_percent_is_significant():
    """真の少数相を落とさない: 1% 未満の改善でも、雑音に対して有意なら支持する (細かい刻みの長いパターン)。"""
    rng = np.random.default_rng(2)
    x = np.arange(5.0, 65.0, 0.004)
    s = np.full(x.size, 10.0)
    noise = rng.normal(scale=10.0, size=x.size)
    missing = _peaks([22, 31, 38, 44, 52, 61], 11.0, x=x)
    r0, r1 = noise + missing, noise
    assert _rwp_gain(r0, r1, s) < 0.01  # 固定 1% なら落とす
    sig = phase_addition_significance(r0, r1, s, extra_params=K)
    assert sig is not None and sig.significant


def test_false_phase_absorbing_smooth_misfit_is_not_significant():
    """偽相を通さない: 滑らかな合わせ残しの一部を吸って 1% を超えても、隣から予測できる分なので有意でない。"""
    rng = np.random.default_rng(3)
    s = np.full(X.size, 10.0)
    noise = rng.normal(scale=10.0, size=X.size)
    hump = 60.0 * np.sin(2 * np.pi * X / 25.0)
    r0, r1 = noise + hump, noise + 0.97 * hump
    assert _rwp_gain(r0, r1, s) > 0.01  # 固定 1% なら通す
    sig = phase_addition_significance(r0, r1, s, extra_params=K)
    assert sig is not None and not sig.significant
    # 自己相関を無視して比べると有意に見える = 自己相関の考慮が判定を変えている
    naive = sig.n_points * np.log(sig.chi2_ratio) + K * np.log(sig.n_points)
    assert naive < 0


def test_true_phase_is_found_on_top_of_smooth_misfit():
    """真の相を落とさない: 大きな滑らかな合わせ残しが残っていても、鋭い線の改善は埋もれない。

    全体を 1 つの相関長で割る方式 (N/τ を点数とみなす) はここで真の相を落とす (最後の行)。
    """
    rng = np.random.default_rng(8)
    s = np.full(X.size, 10.0)
    r1 = rng.normal(scale=10.0, size=X.size) + 60.0 * np.sin(2 * np.pi * X / 25.0)
    r0 = r1 + _peaks([22, 31, 38, 44, 52, 61], 40.0)
    sig = phase_addition_significance(r0, r1, s, extra_params=K)
    assert sig is not None and sig.significant
    assert sig.n_effective * np.log(sig.chi2_ratio) + K * np.log(sig.n_effective) > 0


def test_pure_noise_fit_by_extra_parameters_is_not_significant():
    """余分な母数が雑音を K 自由度ぶん吸っただけなら有意でない。"""
    rng = np.random.default_rng(4)
    s = np.ones(X.size)
    r0 = rng.normal(size=X.size)
    basis = np.linalg.qr(np.stack([_peaks([c], 1.0) for c in np.linspace(12, 68, K)], axis=1))[0]
    r1 = r0 - basis @ (basis.T @ r0)
    sig = phase_addition_significance(r0, r1, s, extra_params=K)
    assert sig is not None and sig.chi2_ratio < 1.0 and not sig.significant


def test_common_sigma_scale_does_not_matter():
    rng = np.random.default_rng(5)
    s = np.full(X.size, 10.0)
    r1 = rng.normal(scale=10.0, size=X.size)
    r0 = r1 + _peaks([30, 40], 20.0)
    a = phase_addition_significance(r0, r1, s, extra_params=K)
    b = phase_addition_significance(r0, r1, 7.0 * s, extra_params=K)
    assert a is not None and b is not None
    assert a.delta_bic == pytest.approx(b.delta_bic)


def test_worse_fit_is_never_significant():
    r = np.random.default_rng(6).normal(size=1000)
    sig = phase_addition_significance(r, 1.1 * r, np.ones(1000), extra_params=1)
    assert sig is not None and not sig.significant and sig.trial_fit_worse


def test_sharper_but_worse_overall_fit_is_not_significant():
    """鋭い成分だけ良くなっても、全体が追加前より合っていなければ支持しない (試行の失敗と印を付ける)。"""
    rng = np.random.default_rng(9)
    s = np.full(X.size, 10.0)
    noise = rng.normal(scale=10.0, size=X.size)
    r0 = noise + _peaks([22, 31, 38, 44], 60.0)
    r1 = noise + 60.0 * np.sin(2 * np.pi * X / 25.0)
    sig = phase_addition_significance(r0, r1, s, extra_params=K)
    assert sig is not None and sig.delta_bic < 0 and sig.trial_fit_worse and not sig.significant


@pytest.mark.parametrize(
    ("r0", "r1", "s", "k"),
    [
        (np.ones(200), np.ones(199), np.ones(200), K),  # 点が違う
        (np.arange(50.0), np.arange(50.0), np.ones(50), K),  # 点が足りない
        (np.ones(200), np.ones(200), np.zeros(200), K),  # σ が使えない
        (np.ones(200), np.zeros(200), np.ones(200), K),  # 残差が全て 0
        (np.ones(200), np.full(200, np.nan), np.ones(200), K),
        (np.ones(200), np.ones(200), np.ones(200), 0),  # 母数の増分が無い
    ],
)
def test_unusable_input_is_none_not_a_verdict(r0, r1, s, k):
    assert phase_addition_significance(r0, r1, s, extra_params=k) is None


def test_points_without_sigma_are_excluded():
    rng = np.random.default_rng(7)
    r1 = rng.normal(size=1000)
    r0 = r1 * 1.1
    s = np.ones(1000)
    s[:10] = np.inf
    r1[:10] = 1e9
    sig = phase_addition_significance(r0, r1, s, extra_params=K)
    assert sig is not None and sig.n_points == 990 and sig.chi2_ratio == pytest.approx(1 / 1.21)


@pytest.mark.parametrize("reverted_n", [0, 70])
def test_extra_params_come_from_the_last_accepted_stage(reverted_n):
    """TOPAS の revert した最終段は試した母数か 0 (失敗) を持つ — 残差の状態の母数ではない。"""
    from tsumugin.autorietveld.model import AutoRietveldResult, StageResult, ValidityReport

    def result(resid, *stages):
        return AutoRietveldResult(
            stage_results=tuple(StageResult(f"S{i}", 10.0, 1.0, n, True, reverted=rev) for i, (n, rev) in enumerate(stages)),
            final_rwp=10.0, final_gof=1.0, refined_cells={}, validity=ValidityReport(passed=True),
            residual_two_theta=tuple(X), residual_intensity=tuple(resid), residual_sigma=(1.0,) * X.size,
        )

    r = np.random.default_rng(10).normal(size=X.size)
    before = result(1.1 * r, (30, False), (reverted_n, True))
    after = result(r, (50, False), (reverted_n, True))
    sig = significance_of_results(before, after, assumed_params=K)
    assert sig is not None and sig.extra_params == 20
