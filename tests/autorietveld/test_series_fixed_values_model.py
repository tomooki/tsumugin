"""系列で固定する量 (#249 受け入れ条件 3) の入力モデル — 往復・検証・GSAS 経路の拒否。"""

from __future__ import annotations

import math

import pytest

from tsumugin.autorietveld.model import (
    BackgroundPeak,
    FixedPreferredOrientation,
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
)


def _hist(**kw) -> HistogramSpec:
    return HistogramSpec(data_path="d.xye", instrument_path="i.instprm",
                         radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
                         data_format="XYE", **kw)


def test_histogram_fixed_values_round_trip():
    hist = _hist(background_peaks=(BackgroundPeak(25.5, 0.08, 120.0, 0.25),), fixed_zero_deg=-0.01)
    assert HistogramSpec.from_dict(hist.to_dict()) == hist


def test_phase_fixed_values_round_trip():
    phase = PhaseSpec(structure_path="p.cif", phase_name="P",
                      fixed_preferred_orientation=FixedPreferredOrientation(4, {"y20": 0.1}),
                      fixed_crystallite_size_nm=85.0)
    assert PhaseSpec.from_dict(phase.to_dict()) == phase


def test_defaults_are_absent_values():
    """既定は「固定しない」 — 往復で null/[] が既定へ戻る (後方互換)。"""
    d = _hist().to_dict()
    assert d["background_peaks"] == [] and d["fixed_zero_deg"] is None
    p = PhaseSpec(structure_path="p.cif", phase_name="P").to_dict()
    assert p["fixed_preferred_orientation"] is None and p["fixed_crystallite_size_nm"] is None


@pytest.mark.parametrize("kw", [
    {"fwhm": 0.0}, {"fwhm": -0.1}, {"area": -1.0}, {"lorentzian_fraction": 1.5},
    {"position": math.nan}, {"area": math.inf},
])
def test_background_peak_rejects_unphysical_values(kw):
    base = {"position": 25.0, "fwhm": 0.1, "area": 10.0, "lorentzian_fraction": 0.5}
    with pytest.raises(ValueError):
        BackgroundPeak(**{**base, **kw})


@pytest.mark.parametrize("order, coefficients", [
    (3, {"y20": 0.1}),           # 奇数
    (10, {"y20": 0.1}),          # 上限超え
    (True, {"y20": 0.1}),        # bool
    (4, {"y00": 1.0}),           # 規格化の基準は渡さない
    (4, {"c20": 0.1}),           # 項名でない
    (2, {"y40": 0.1}),           # 次数を超える項
    (4, {"y20": math.nan}),
    (4, {"k00": 1.0}),           # 立方晶の規格化の基準も渡さない
    (4, {"k61": 0.1}),           # 立方晶の項でも次数を超えるものは拒否
    (4, {"k4": 0.1}),            # 項名でない
    (4, {"k41p": 0.1}),          # 立方調和に p/m は付かない
    (4, {"y20": 0.1, "k41": 0.1}),  # 系統の混在 (tc.exe が異常終了する組)
])
def test_fixed_preferred_orientation_rejects_malformed_input(order, coefficients):
    with pytest.raises(ValueError):
        FixedPreferredOrientation(order, coefficients)


@pytest.mark.parametrize("order, coefficients", [
    (4, {"k41": 0.65}),
    (6, {"k41": -0.10, "k61": -0.98}),
    # m-3 (Pm-3) では k62 も出る — 実 tc.exe の .out から (2026-11-04 実測)
    (8, {"k41": 0.17, "k61": 0.19, "k62": 1.13, "k81": -1.23}),
    (2, {}),                     # 立方晶の 2 次は k00 しか無い = 係数なし
])
def test_fixed_preferred_orientation_accepts_cubic_harmonics(order, coefficients):
    """立方晶では tc.exe が立方調和 (k00/k41/k61/k62/k81 …) で書く — 精密化結果をそのまま渡せる。"""
    po = FixedPreferredOrientation(order, coefficients)
    assert FixedPreferredOrientation.from_dict(po.to_dict()) == po


@pytest.mark.parametrize("size", [0.0, -5.0, math.inf])
def test_fixed_size_must_be_positive_and_finite(size):
    with pytest.raises(ValueError):
        PhaseSpec(structure_path="p.cif", phase_name="P", fixed_crystallite_size_nm=size)


def test_from_dict_reports_bad_shapes_as_value_errors():
    with pytest.raises(ValueError):
        HistogramSpec.from_dict({**_hist().to_dict(), "background_peaks": {"position": 1}})
    with pytest.raises(ValueError):
        HistogramSpec.from_dict({**_hist().to_dict(), "fixed_zero_deg": "0.1"})


@pytest.mark.parametrize("hist_kw, phase_kw, error, name", [
    ({"background_peaks": (BackgroundPeak(25.0, 0.1, 10.0),)}, {},
     "UnsupportedHistogramSpecError", "background_peaks"),
    ({"fixed_zero_deg": 0.0}, {}, "UnsupportedHistogramSpecError", "fixed_zero_deg"),
    ({}, {"fixed_preferred_orientation": FixedPreferredOrientation(4, {"y20": 0.1})},
     "InvalidPhaseSpecError", "fixed_preferred_orientation"),
    ({}, {"fixed_crystallite_size_nm": 80.0}, "InvalidPhaseSpecError", "fixed_crystallite_size_nm"),
], ids=lambda v: v if isinstance(v, str) and not v[0].isupper() else None)
def test_gsas_refuses_series_fixed_values_before_gsas_is_touched(hist_kw, phase_kw, error, name):
    """GSAS 経路は未実装 — 黙って捨てず、GSAS を import する前に止める (``fixed_zero_deg=0.0`` も)。"""
    import tsumugin.errors as errors
    from tsumugin.autorietveld.engine import run_auto_rietveld

    phase = PhaseSpec(structure_path="p.cif", phase_name="P", **phase_kw)
    with pytest.raises(getattr(errors, error), match=name) as info:
        run_auto_rietveld([_hist(**hist_kw)], [phase])
    assert "topas" in str(info.value)


def test_a_phase_with_fixed_values_stays_hashable():
    """PhaseSpec は frozen = 値ハッシュを持つ。係数の dict で壊さない (#115 と同型の事故)。"""
    po = FixedPreferredOrientation(4, {"y20": 0.1, "y40": -0.02})
    a = PhaseSpec(structure_path="p.cif", phase_name="P", fixed_preferred_orientation=po)
    b = PhaseSpec(structure_path="p.cif", phase_name="P",
                  fixed_preferred_orientation=FixedPreferredOrientation(4, {"y40": -0.02, "y20": 0.1}))
    assert hash(a) == hash(b) and {a: 1}[b] == 1


def test_gsas_accepts_an_empty_list_of_background_peaks():
    """空のリストは「指定なし」 — Python から ``[]`` を渡しても GSAS が拒否しない。"""
    from tsumugin.autorietveld.engine import check_gsas_supported

    check_gsas_supported([_hist(background_peaks=[])], [PhaseSpec(structure_path="p", phase_name="P")])
