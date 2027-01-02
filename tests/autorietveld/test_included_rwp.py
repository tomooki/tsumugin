"""除外窓を使うと報告 Rwp が小さく出ること (#192) — 補正の純関数。

GSAS-II は除外した点を分子 (残差) から外すが、分母 Σ w·yo² からは外さない。窓に強いピークがあるほど小さく出る。
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from tsumugin.autorietveld.diagnostics import included_rwp

_X = np.linspace(10.0, 20.0, 101)
_Y = np.where(np.abs(_X - 15.0) < 0.55, 1000.0, 100.0)
_W = 1.0 / _Y


def _hist(excluded, limits=(10.0, 20.0), w=_W):
    return (_X, _Y, w, limits, excluded)


def test_the_denominator_keeps_only_the_points_that_were_fitted():
    inside = np.abs(_X - 15.0) <= 0.5 + 1e-9
    expected = 5.0 * math.sqrt((_W * _Y**2).sum() / (_W * _Y**2)[~inside].sum())
    got = included_rwp(5.0, [_hist([(14.5, 15.5)])])
    assert got == pytest.approx(expected, rel=1e-12) and got > 6.0


def test_overlapping_and_reversed_windows_count_each_point_once():
    one = included_rwp(5.0, [_hist([(14.0, 16.0)])])
    assert included_rwp(5.0, [_hist([(14.0, 15.5), (16.0, 15.0)])]) == pytest.approx(one, rel=1e-12)


def test_points_outside_the_fit_range_were_never_in_the_sum():
    got = included_rwp(5.0, [_hist([(14.5, 15.5)], limits=(14.0, 20.0))])
    used = _X >= 14.0 - 1e-9
    inside = used & (np.abs(_X - 15.0) <= 0.5 + 1e-9)
    s = _W * _Y**2
    assert got == pytest.approx(5.0 * math.sqrt(s[used].sum() / s[used & ~inside].sum()), rel=1e-12)


def test_histograms_are_summed_before_the_ratio():
    a, b = _hist([(14.5, 15.5)]), _hist([])
    s = (_W * _Y**2)
    cut = s[np.abs(_X - 15.0) <= 0.5 + 1e-9].sum()
    assert included_rwp(5.0, [a, b]) == pytest.approx(5.0 * math.sqrt(2 * s.sum() / (2 * s.sum() - cut)))


def test_without_windows_there_is_nothing_to_correct():
    assert included_rwp(5.0, [_hist([])]) is None
    assert included_rwp(5.0, []) is None


@pytest.mark.parametrize("rwp", [math.inf, math.nan])
def test_a_failed_fit_has_no_corrected_value(rwp):
    assert included_rwp(rwp, [_hist([(14.5, 15.5)])]) is None


def test_a_window_over_everything_is_not_reported_as_a_number():
    assert included_rwp(5.0, [_hist([(0.0, 30.0)])]) is None
