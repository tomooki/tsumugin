"""フィット範囲を狭めて始める段 (`topas.fitrange` と engine の適用)。"""

from __future__ import annotations

import math

import pytest

from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)
from tsumugin.topas import engine as eng
from tsumugin.topas.fitrange import MIN_LINES, count_lines, restricted_limits

from .test_flags import _tchz_doc

_BIG = (12.0, 12.0, 12.0, 90.0, 90.0, 90.0)
_IRON = (2.87, 2.87, 2.87, 90.0, 90.0, 90.0)


def _spec(limits=None, radiation=Radiation.XRAY_LAB):
    return HistogramSpec("d", "i", radiation, Geometry.BRAGG_BRENTANO, two_theta_limits=limits)


def _doc(span):
    doc = _tchz_doc(1)
    return doc.with_updates(histograms=(doc.histograms[0].with_updates(two_theta_span=span),))


def test_lines_are_counted_from_the_cell():
    """立方 a=4 Å・d ≥ 1.99: h²+k²+l² = 1,2,3,4 の 4 本。六方は a* = 2/(a√3)。"""
    assert count_lines((4.0, 4.0, 4.0, 90, 90, 90), 1.99) == 4
    # 六方 a=3, c=10: d(100)=2.598, 00l = 10,5,3.33,2.5; 101=2.515 → d≥2.45 は 6 本 (100,101,001-004)
    assert count_lines((3.0, 3.0, 10.0, 90, 90, 120), 2.45) == 6


def test_the_limit_is_the_same_d_at_every_wavelength():
    out = restricted_limits(_doc((10.0, 140.0)), [_spec()], [1.5406], [_BIG], 1.343)
    assert out[0][0] == 10.0 and out[0][1] == pytest.approx(70.0, abs=0.05)
    out = restricted_limits(_doc((2.0, 60.0)), [_spec((3.0, 50.0))], [0.4], [_BIG], 1.343)
    assert out[0] == (3.0, pytest.approx(2 * math.degrees(math.asin(0.4 / 2.686))))


@pytest.mark.parametrize(
    "span,wavelength,cell",
    [
        ((10.0, 60.0), 1.5406, _BIG),   # もともと狭い
        ((80.0, 140.0), 1.5406, _BIG),  # 狭めるとデータが残らない
        ((10.0, 140.0), 3.0, _BIG),     # この波長では d_min に届かない
        ((10.0, 140.0), None, _BIG),
        ((10.0, 140.0), 1.5406, _IRON),  # 反射が数本しか残らない
    ],
)
def test_no_restriction_when_it_would_not_help(span, wavelength, cell):
    assert restricted_limits(_doc(span), [_spec()], [wavelength], [cell], 1.343) == {}


def test_a_small_cell_has_too_few_lines():
    assert count_lines(_IRON, 1.343) < MIN_LINES <= count_lines(_BIG, 1.343)


# ---------------- 実行経路 ----------------


class _Run:
    stdout = ""

    def __init__(self, rwp):
        self.out_text = f"r_p 1.0 r_wp {rwp} r_exp 5.0 gof 1.5\np0 1.0`_0.01\n"
        self.results_text = f"r_wp\t{rwp}\ngof\t1.5\nwt_frac\tPbSO4\t100.0\t0.0\n"


@pytest.fixture()
def run(monkeypatch, synthetic_cif, synthetic_data):
    """合成データの測定範囲の途中で切れる d を使う。"""
    data, prm = synthetic_data
    x = [float(line.split()[0]) for line in data.read_text().splitlines() if line.strip()]
    middle = (min(x) + max(x)) / 2
    d_min = 1.5405 / (2 * math.sin(math.radians(middle / 2)))
    monkeypatch.setattr("tsumugin.topas.fitrange.MIN_LINES", 1)

    def go(rwps, *restricted, final_checks=None):
        sent = []
        values = iter(rwps)

        def fake(inp_text, **kwargs):
            sent.append(inp_text)
            value = next(values)
            if isinstance(value, Exception):
                raise value
            return _Run(value)

        monkeypatch.setattr(eng, "run_tc", fake)
        result = eng.run_topas_rietveld(
            [HistogramSpec(str(data), str(prm), Radiation.XRAY_LAB, Geometry.BRAGG_BRENTANO,
                           data_format="XYE")],
            [PhaseSpec(str(synthetic_cif), "PbSO4")],
            recipe=[
                RefinementStage(
                    f"S{i}",
                    {"background": {"coeffs": 6}, "profile": True, **({"restrict_d_min": d_min} if r else {})},
                )
                for i, r in enumerate(restricted)
            ],
            save_gpx=False, final_checks=final_checks,
        )
        return result, sent

    return go


def test_widening_is_accepted_although_rwp_rises(run):
    """範囲の違う Rwp は比べられない — 比べると全域の段が必ず revert され、狭い範囲の値が残る。"""
    result, sent = run([8.0, 7.0, 12.0, 11.0], True, True, False, False)
    assert ["finish_X" in text for text in sent[:4]] == [True, True, False, False]
    assert not any(s.reverted for s in result.stage_results)
    assert "フィット範囲を変更" in result.stage_results[2].note
    assert result.final_rwp == pytest.approx(11.0)


def test_worsening_within_one_range_is_still_reverted(run):
    result, _ = run([8.0, 9.0, 12.0, 13.0], True, True, False, False)
    assert [s.reverted for s in result.stage_results] == [False, True, False, True]
    assert result.final_rwp == pytest.approx(12.0)


def test_a_restricted_rwp_is_never_reported_as_the_result(run):
    """全域で一度も受理されなければ失敗 — 一部のデータの Rwp を全体の値と名乗らない。"""
    result, _ = run([8.0, RuntimeError("x")], True, False)
    assert math.isinf(result.final_rwp) and math.isinf(result.final_gof)


def test_final_checks_do_not_turn_a_restricted_fit_into_a_result(run):
    """検査は全域で走る — 始めると範囲が変わっただけで、比較なしに採用されてしまう。"""
    result, sent = run([8.0, 7.0, 40.0], True, True, final_checks=True)
    assert len(sent) == 2 and math.isinf(result.final_rwp)
    assert result.final_checks["false_minimum"]["performed"] is False
