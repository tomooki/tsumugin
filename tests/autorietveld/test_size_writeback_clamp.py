"""GSAS の Size 書き戻し丸め — 記録 Rwp の状態が gpx に存在しない無言の欠陥 (T4 S5 実測)。

`GSASIIstrIO.SetHistogramPhaseData` は Rvals を算出した**後**に等方/uniaxial Size を
``[0.001, 10]`` µm へ黙って丸める。T4 では NAC の PG3-1066 Size が −1.07e11 (1/Size が 0 を
跨いだ = 分解能に埋もれた大結晶) から 0.001 (最大の広がり) へ写され、記録 Rwp 12.76% に対し
保存 gpx の再評価は 27.4% だった。ここでは検出と固定値の規則 (純関数) と engine の置き直しを固定する。
実 GSAS での一致は `test_size_writeback_clamp_gsas.py`。
"""

from __future__ import annotations

import math

import pytest

from tsumugin.autorietveld.bounds import (
    GSAS_SIZE_WRITEBACK_RANGE,
    detect_size_writeback_clamps,
    negative_iso_mustrain,
)
from tsumugin.autorietveld.engine import _iso_hap_values, _pin_clamped_sizes
from tsumugin.autorietveld.stagepolicy import REVERT_CAUSES

# T4 S5 の実測値 (丸める前; covData variables)
_T4_S5 = {
    "0:0:Size;i": 0.949665111399748,
    "0:1:Size;i": -106965188580.69922,
    "0:2:Size;i": 0.2766462703521304,
    "1:1:Size;i": 2741588796.7682705,
    "0:1:Mustrain;i": -88.09447977056551,
    "1:0:Mustrain;i": 322.5313692889105,
    "0::A0": 0.0095,
}


def test_window_matches_the_gsas_source_constant():
    # GSASIIstrIO.SetHistogramPhaseData: min(10.,max(0.001, ...))
    assert GSAS_SIZE_WRITEBACK_RANGE == (0.001, 10.0)


def test_t4_s5_clamps_are_found_and_pinned_by_continuity_of_one_over_size():
    clamps = detect_size_writeback_clamps(_T4_S5)
    assert [(c.variable, c.pinned, c.side) for c in clamps] == [
        # 負の巨大値 = 1/Size が 0 を跨いだ → **上限** (GSAS は下限 0.001 = 最大の広がりへ写す)
        ("0:1:Size;i", 10.0, "max"),
        ("1:1:Size;i", 10.0, "max"),
    ]
    assert clamps[0].raw == _T4_S5["0:1:Size;i"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0.0005, (0.001, "min")),  # 本当に小さい結晶
        (-0.0005, (10.0, "max")),  # 負 = 1/Size の符号反転 (小さい負でも幅は負)
        (0.0, (10.0, "max")),
        (10.5, (10.0, "max")),
        (0.001, None),  # 境界ちょうどは丸められない
        (10.0, None),
        (3.0, None),
    ],
)
def test_pin_rule(raw, expected):
    clamps = detect_size_writeback_clamps({"0:0:Size;i": raw})
    if expected is None:
        assert clamps == ()
    else:
        assert (clamps[0].pinned, clamps[0].side) == expected


def test_uniaxial_axial_component_is_also_clamped_but_ellipsoid_terms_are_not():
    clamps = detect_size_writeback_clamps(
        {"0:0:Size;a": 50.0, "0:0:Size;0": 50.0, "0:0:Size;mx": 50.0}
    )
    assert [c.variable for c in clamps] == ["0:0:Size;a"]


def test_non_finite_values_are_left_to_the_divergence_guards():
    assert detect_size_writeback_clamps({"0:0:Size;i": math.nan}) == ()
    assert detect_size_writeback_clamps({"0:0:Size;i": math.inf}) == ()


def test_negative_iso_mustrain_is_reported_not_clamped():
    assert negative_iso_mustrain(_T4_S5) == (("0:1:Mustrain;i", -88.09447977056551),)


def test_size_clamp_is_a_recorded_revert_cause():
    assert "gate:size_clamp" in REVERT_CAUSES


# --- engine: 値を置き直してから凍結する ------------------------------------------


class _Hist:
    def __init__(self, hid, name):
        self.id, self.name = hid, name


class _Phase:
    def __init__(self, pid, haps):
        self.id = pid
        self.data = {"Histograms": haps}


def _hap(size, mustrain, kind="isotropic"):
    return {
        "Size": [kind, [size, 1.0, 1.0], [True, False, False]],
        "Mustrain": ["isotropic", [mustrain, 1000.0, 1.0], [True, False, False]],
    }


class _Gpx:
    def __init__(self):
        self.hists = [_Hist(0, "PWDR a"), _Hist(1, "PWDR b")]
        self.ph = [
            _Phase(0, {"PWDR a": _hap(0.9, 180.0), "PWDR b": _hap(0.001, -88.0)}),
            _Phase(1, {"PWDR a": _hap(0.6, 320.0), "PWDR b": _hap(10.0, 1870.0)}),
        ]
        self.frozen: list[str] = []

    def histograms(self):
        return self.hists

    def phases(self):
        return self.ph

    def set_Frozen(self, name, mode="add"):  # noqa: N802
        self.frozen.append(name)
        return True


def test_pinning_overwrites_the_clamped_value_before_freezing():
    # 凍結だけすると GSAS が書いた 0.001 (最大の広がり) のまま固定される — それが 27.4% の状態。
    gpx = _Gpx()
    pinned = _pin_clamped_sizes(gpx, detect_size_writeback_clamps(_T4_S5))
    assert pinned == ["0:1:Size;i", "1:1:Size;i"]
    assert gpx.frozen == pinned
    assert gpx.ph[0].data["Histograms"]["PWDR b"]["Size"][1][0] == 10.0
    assert gpx.ph[1].data["Histograms"]["PWDR b"]["Size"][1][0] == 10.0
    # 丸められていない組は触らない
    assert gpx.ph[0].data["Histograms"]["PWDR a"]["Size"][1][0] == 0.9


def test_unknown_phase_or_histogram_is_skipped_not_frozen():
    gpx = _Gpx()
    assert _pin_clamped_sizes(gpx, detect_size_writeback_clamps({"7:1:Size;i": -5.0})) == []
    assert gpx.frozen == []


def test_saved_iso_values_are_read_with_gsas_variable_names():
    vals = _iso_hap_values(_Gpx())
    assert vals["0:1:Size;i"] == 0.001
    assert vals["0:1:Mustrain;i"] == -88.0
    assert negative_iso_mustrain(vals) == (("0:1:Mustrain;i", -88.0),)
