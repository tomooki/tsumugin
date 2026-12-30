"""サイズ/微小歪みを「引用できない」と警告する条件 (GSAS 経路)。

GSAS-II の CW では Lorentzian 幅が X/cosθ + Y·tanθ + Size 由来 (1/cosθ) + Mustrain 由来 (tanθ) の和なので、
X と Size・Y と Mustrain を同時に解くと和しか決まらない (実データの相関 |ρ| = 1.0000。実測は
`docs/benchmark/gsas-width-degeneracy/README.md`)。値は決まったように見える — GSAS は特異な組を
擬似逆行列で解くので esd が膨らまない — ため、警告だけが頼りである。
"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.microstructure import WidthHistogram, microstructure_warnings

_CW = WidthHistogram(index=0, hid=0)
_FIXED = WidthHistogram(index=0, hid=0, fixed_profile=True)
_TOF = WidthHistogram(index=0, hid=0, is_tof=True)
_ONE = ((0, "A"),)

_DEGENERATE = "和しか決まりません"
_UNRESOLVED = "instrument_profile"
_CLAMPED = "感度の外"
_NEGATIVE = "微小歪みが 0 以下"


def _warn(values, hist=_CW, phases=_ONE):
    return microstructure_warnings(values, phases, (hist,))


def _has(warnings, fragment):
    return any(fragment in w for w in warnings)


def test_nothing_refined_means_no_warning():
    assert _warn({":0:U": 1.0, ":0:X": 2.0, ":0:Y": 3.0}) == ()


@pytest.mark.parametrize(
    ("instrument", "sample"), [("X", "Size;i"), ("Y", "Mustrain;i"), ("Y", "Mustrain;0")]
)
def test_the_same_angular_term_released_twice_is_reported(instrument, sample):
    out = _warn({f":0:{instrument}": 1.0, f"0:0:{sample}": 1.0})
    line = next(w for w in out if _DEGENERATE in w)
    assert f"{instrument} と {sample.split(';')[0]}" in line and "A" in line


@pytest.mark.parametrize(("instrument", "sample"), [("X", "Mustrain;i"), ("Y", "Size;i")])
def test_different_angular_terms_are_not_called_degenerate(instrument, sample):
    assert not _has(_warn({f":0:{instrument}": 1.0, f"0:0:{sample}": 1.0}), _DEGENERATE)


def test_tof_swaps_the_pairs():
    """TOF は X·d + Y·d²。歪みが d・サイズが d² なので組が CW と逆になる。"""
    assert _has(_warn({":0:Y": 1.0, "0:0:Size;i": 1.0}, _TOF), "Y と Size")
    assert _has(_warn({":0:X": 1.0, "0:0:Mustrain;i": 1.0}, _TOF), "X と Mustrain")
    assert not _has(_warn({":0:X": 1.0, "0:0:Size;i": 1.0}, _TOF), _DEGENERATE)


def test_size_without_a_measured_resolution_is_unquotable():
    values = {"0:0:Size;i": 0.3, "0:0:Mustrain;i": 500.0}
    assert _warn(values, _FIXED) == (), "実測の分解能で固定したヒストグラムだけは引用できる"
    for hist, width in ((_CW, ":0:W"), (_TOF, ":0:sig-1")):
        assert _has(_warn({**values, width: 1.0}, hist), "同じデータに合わせた")
        # 装置ファイルのまま = 標準試料で測ったファイルかどうかは分からないので、断定しない
        as_filed = _warn({**values, ":0:Zero": 1.0}, hist)
        assert _has(as_filed, "標準試料で測ったものでなければ")
        assert not _has(as_filed, "同じデータに合わせた")


def test_phases_are_grouped_into_one_line_per_histogram():
    values = {"0:0:Size;i": 0.3, "1:0:Mustrain;i": 500.0}
    lines = [w for w in _warn(values, phases=((0, "A"), (1, "B"))) if _UNRESOLVED in w]
    assert len(lines) == 1 and "A, B" in lines[0]


@pytest.mark.parametrize("raw", [-1.5e10, 2.8e9, 15.2, 0.0, 0.001, 10.0, float("inf"), float("nan")])
def test_a_size_outside_the_gsas_range_is_not_a_size(raw):
    """GSAS は保存時に [0.001, 10] µm へ丸める — 負 (= 広がり無し) が 1 nm と報告される。"""
    assert _has(_warn({"0:0:Size;i": raw}, _FIXED), _CLAMPED)


@pytest.mark.parametrize("raw", [0.0015, 0.3, 9.9])
def test_a_size_inside_the_range_is_not_called_insensitive(raw):
    assert _warn({"0:0:Size;i": raw}, _FIXED) == ()


def test_a_non_positive_strain_is_not_a_strain():
    assert _has(_warn({"0:0:Mustrain;i": -88.0}, _TOF), _NEGATIVE)
    # 一般化 (異方) の個々の係数は負でよい
    assert not _has(_warn({"0:0:Mustrain;1": -88.0}, _FIXED), _NEGATIVE)


def test_ids_and_enumeration_order_are_not_confused():
    """GSAS の変数名は id、報告は入力の並び。取り違えると別のヒストグラムを疑わせる。"""
    hists = (WidthHistogram(index=0, hid=5), WidthHistogram(index=1, hid=3))
    out = microstructure_warnings(
        {":3:X": 1.0, "7:3:Size;i": 0.3, "7:5:Size;i": 0.3}, ((7, "A"),), hists
    )
    degenerate = [w for w in out if _DEGENERATE in w]
    assert len(degenerate) == 1 and "ヒストグラム 1" in degenerate[0]


def test_the_skill_explains_every_warning_by_the_words_it_uses():
    """③ は警告の文言から手順書の行を引く。文言を変えたら手順書も変える。"""
    from pathlib import Path

    skill = Path("plugins/tsumugin/skills/analyze/SKILL.md").read_text(encoding="utf-8")
    section = skill.split("### 結晶子サイズ・微小歪みを引用してよいか (GSAS)")[1].split("**追加段階も")[0]
    everything = "\n".join(
        _warn({":0:X": 1.0, "0:0:Size;i": -1.0, "0:0:Mustrain;i": -1.0})
    )
    for words in (_DEGENERATE, _UNRESOLVED, _CLAMPED, _NEGATIVE):
        assert words in section and words in everything


def _fake_project(vary, *, size=1.0, strain=1000.0):
    from types import SimpleNamespace as NS

    cov = {"varyList": list(vary), "variables": [vary[k] for k in vary]}
    hist = NS(id=0, name="PWDR a")
    hap = {"Size": ["isotropic", [size, 1.0, 1.0]], "Mustrain": ["isotropic", [strain, 1.0, 1.0]]}
    phase = NS(id=0, name="A", data={"Histograms": {"PWDR a": hap}})
    return NS(data={"Covariance": {"data": cov}}), [phase], [hist]


def _spec(radiation=None):
    from tsumugin.autorietveld import Geometry, HistogramSpec, Radiation

    return HistogramSpec(
        data_path="a", instrument_path="b", radiation=radiation or Radiation.XRAY_LAB,
        geometry=Geometry.BRAGG_BRENTANO,
    )


def test_the_engine_counts_a_value_frozen_after_it_was_solved():
    """研磨や自動凍結で最後に止めた Size は共分散に出ない。値が動いていれば「解いた」に数える。"""
    from tsumugin.autorietveld.engine import _microstructure_warnings

    gpx, phases, hists = _fake_project({":0:W": 1.0})
    assert _microstructure_warnings(gpx, phases, hists, [_spec()]) == ()
    gpx, phases, hists = _fake_project({":0:W": 1.0}, size=0.3)
    assert _has(_microstructure_warnings(gpx, phases, hists, [_spec()]), _UNRESOLVED)


def test_the_engine_reads_the_value_before_gsas_clamps_it():
    from tsumugin.autorietveld.engine import _microstructure_warnings

    gpx, phases, hists = _fake_project({"0:0:Size;i": -1.2e16}, size=0.001)
    assert _has(_microstructure_warnings(gpx, phases, hists, [_spec()]), _CLAMPED)


def test_an_unreadable_project_does_not_break_the_fit_but_is_not_silent():
    from tsumugin.autorietveld.engine import _microstructure_warnings

    out = _microstructure_warnings(object(), [object()], [object()], [_spec()])
    assert len(out) == 1 and "判定できませんでした" in out[0]
