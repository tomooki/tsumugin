"""選択配向の段が、指定したモデル (球面調和の次数) を実 GSAS で本当に解放すること (#188)。

以前の engine は ``G2Phase.HAPvalue`` に無効な引数名 ``'Pref.Ori.'`` (正しくは ``'PO'``) を渡し、その例外を
握り潰していた。次数は一度も設定されず、何次を指定しても March–Dollase として走る。段は受理される
ことも失敗することもあり、Rwp でも ``reverted`` でも指定との食い違いは分からない。**共分散の変数名**と
**埋めた係数の回収**で確かめる。公開ベンチも hold-out も使わない (合成 pyrite FeS2, Pa-3)。
"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.model import RefinementStage

pytestmark = pytest.mark.gsas

_FES2_CIF = """data_FeS2
_cell_length_a 5.4170
_cell_length_b 5.4170
_cell_length_c 5.4170
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M 'P a -3'
_symmetry_Int_Tables_number 205
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
Fe1 Fe 0.00000 0.00000 0.00000 1.0 0.004
S1  S  0.38480 0.38480 0.38480 1.0 0.006
"""

#: 埋める球面調和の係数 (立方晶の 4 次の項は C(4,1) だけ)。
_TRUE_C41 = 0.40


@pytest.fixture(scope="module")
def textured(tmp_path_factory):
    """4 次の配向を埋めた FeS2 のパターン (Poisson ノイズ付き) と装置ファイル・CIF。"""
    import numpy as np
    from GSASII import GSASIIscriptable as G2sc

    from tsumugin.autorietveld.engine import _apply_sample_geometry
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.instprm import build_instprm_text

    d = tmp_path_factory.mktemp("po")
    instprm = d / "cuka1.instprm"
    instprm.write_text(
        build_instprm_text(radiation=Radiation.XRAY_LAB, wavelength=1.5405980), encoding="utf-8"
    )
    cif = d / "fes2.cif"
    cif.write_text(_FES2_CIF, encoding="utf-8")
    sim = G2sc.G2Project(newgpx=str(d / "sim.gpx"))
    phase = sim.add_phase(str(cif), phasename="FeS2", fmthint="CIF")
    hist = sim.add_simulated_powder_histogram(
        "sim", str(instprm), 20.0, 120.0, Tstep=0.02, phases=sim.phases()
    )
    # 単色の装置ファイルだと GSAS は Debye–Scherrer と推定する。配向の角度の定義がジオメトリで
    # 変わる (`GSASIIstrMath.SHPOcal`) ので、解析側の宣言 (Bragg–Brentano) と揃える。
    _apply_sample_geometry(hist, Geometry.BRAGG_BRENTANO)
    # engine の書き方に依らず正解を作る (HAPvalue を使うと同じ誤りを共有しうる)。
    for hap in phase.data["Histograms"].values():
        po = hap["Pref.Ori."]
        po[0], po[4], po[5] = "SH", 4, {"C(4,1)": _TRUE_C41}
    sim.do_refinements([{}])
    x = np.asarray(hist.getdata("x"), dtype=float)
    ycalc = np.asarray(hist.getdata("ycalc"), dtype=float)
    y = np.random.default_rng(188).poisson(2.0e4 * ycalc / ycalc.max() + 100.0).astype(float)
    xye = d / "fes2.xye"
    np.savetxt(xye, np.column_stack([x, y, np.sqrt(np.maximum(y, 1.0))]), fmt="%.6f")
    return xye, instprm, cif


def _run(textured, tmp_path, value):
    """背景 → 選択配向の 2 段を回し、(結果, 選択配向の段, 最終の変数名, HAP の Pref.Ori.) を返す。"""
    from GSASII import GSASIIscriptable as G2sc

    from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation
    from tsumugin.autorietveld.engine import run_auto_rietveld

    xye, instprm, cif = textured
    hist = HistogramSpec(
        data_path=str(xye), instrument_path=str(instprm),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="XYE",
    )
    gpx_path = tmp_path / "po.gpx"
    result = run_auto_rietveld(
        [hist], [PhaseSpec(structure_path=str(cif), phase_name="FeS2", format_hint="CIF")],
        recipe=(
            RefinementStage("S0 background", {"background": {"coeffs": 3}, "scale": True}),
            RefinementStage("S1 po", {"preferred_orientation": value}),
        ),
        keep_gpx=str(gpx_path),
    )
    gpx = G2sc.G2Project(gpxfile=str(gpx_path))
    (hap,) = gpx.phases()[0].data["Histograms"].values()
    return (
        result, result.stage_results[-1], list(gpx.data["Covariance"]["data"]["varyList"]), hap["Pref.Ori."]
    )


def test_order_four_releases_the_harmonic_and_recovers_the_planted_texture(textured, tmp_path):
    result, stage, vary, po = _run(textured, tmp_path, 4)
    assert not stage.reverted, stage.note
    assert [v for v in vary if "C(" in v or v.endswith(":MD")] == ["0:0:C(4,1)"]
    assert po[0] == "SH" and po[4] == 4
    assert po[5]["C(4,1)"] == pytest.approx(_TRUE_C41, abs=0.03)
    assert stage.rwp < result.stage_results[0].rwp


def test_a_higher_order_releases_more_harmonics(textured, tmp_path):
    """次数の違いが手順の違いになる (以前は何次でもビット同一)。"""
    _, stage, vary, po = _run(textured, tmp_path, 6)
    assert not stage.reverted, stage.note
    # Laue 群 m-3 の 6 次までの項は C(4,1) と C(6,1)。
    assert {v for v in vary if "C(" in v} == {f"0:0:{name}" for name in po[5]}
    assert len(po[5]) > 1 and po[4] == 6


def test_an_order_without_harmonics_fails_by_name_instead_of_doing_nothing(textured, tmp_path):
    """立方晶の 2 次は解く係数が無い。何も解放せずに「段を通った」と答えない。"""
    _, stage, vary, _ = _run(textured, tmp_path, 2)
    assert stage.reverted
    assert "FeS2" in stage.note and "2 次" in stage.note
    assert not [v for v in vary if "C(" in v or v.endswith(":MD")]
