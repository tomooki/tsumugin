"""#262 の陽性対照 (合成): 既知量の少数相を足したパターンで、実 GSAS-II の相集合選択を確かめる。

pyrite (FeS2) に fluorite (CaF2) を少量足し、esd を過大評価して GOF ≈ 0.3 にする (Issue の実データと
同じ条件)。固定母数 (1 相 = 12 変数) は少数相を落とし、実際の変数の数で数えると採る。相を足して
いないフレームではどちらも採らない (陰性対照)。公開ベンチや未公開データは使わない。
"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.model import Geometry, PhaseSpec, Radiation
from tsumugin.insitu import make_gsas_runner, run_anchored_sequential
from tsumugin.insitu.anchor.model import AnchorConfig
from tsumugin.insitu.model import FrameSpec

pytestmark = pytest.mark.gsas

_CIF = """data_{name}
_cell_length_a {a}
_cell_length_b {a}
_cell_length_c {a}
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M '{sg}'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
{atoms}
"""
_FES2 = _CIF.format(name="FeS2", a=5.4170, sg="P a -3", atoms=(
    "Fe1 Fe 0 0 0 1.0 0.004\nS1 S 0.3848 0.3848 0.3848 1.0 0.006"))
_CAF2 = _CIF.format(name="CaF2", a=5.4630, sg="F m -3 m", atoms=(
    "Ca1 Ca 0 0 0 1.0 0.006\nF1 F 0.25 0.25 0.25 1.0 0.008"))

#: 主相の最強線に対する少数相の最強線の高さ / esd の過大評価の倍率 (GOF ≈ 1/3)。
#: 0.018 は検出限界の際で、段の受理が計算機によって変わり、採否が割れた (Linux で −12、Windows で +3)。
#: 0.026 は「実際の数なら採る (< 0) / 固定母数なら落とす (> 0)」の両方に余裕がある高さ。
_MINORITY_HEIGHT = 0.026
_ESD_INFLATION = 3.3


def _simulate(tmp_path, cif, instprm):
    import numpy as np
    from GSASII import GSASIIscriptable as G2sc

    sim = G2sc.G2Project(newgpx=str(tmp_path / f"{cif.stem}_sim.gpx"))
    sim.add_phase(str(cif), phasename=cif.stem, fmthint="CIF")
    hist = sim.add_simulated_powder_histogram(
        "sim", str(instprm), 20.0, 80.0, Tstep=0.025, phases=sim.phases())
    sim.do_refinements([{}])
    y = np.asarray(hist.getdata("ycalc"), dtype=float)
    return np.asarray(hist.getdata("x"), dtype=float), y / y.max()


@pytest.fixture(scope="module")
def series(tmp_path_factory):
    import numpy as np

    from tsumugin.instprm import build_instprm_text

    tmp = tmp_path_factory.mktemp("minority")
    instprm = tmp / "cuka1.instprm"
    instprm.write_text(
        build_instprm_text(radiation=Radiation.XRAY_LAB, wavelength=1.5405980), encoding="utf-8")
    for name, text in (("FeS2", _FES2), ("CaF2", _CAF2)):
        (tmp / f"{name}.cif").write_text(text, encoding="utf-8")
    x, major = _simulate(tmp, tmp / "FeS2.cif", instprm)
    _, minor = _simulate(tmp, tmp / "CaF2.cif", instprm)
    rng = np.random.default_rng(262)

    def frames(heights):
        out = []
        for i, h in enumerate(heights):
            y = rng.poisson(1.0e4 * (major + h * minor) + 200.0).astype(float)
            path = tmp / f"h{h}_{i}.xye"
            np.savetxt(path, np.column_stack([x, y, _ESD_INFLATION * np.sqrt(y)]), fmt="%.6f")
            out.append(FrameSpec(str(path), axis_value=float(i), data_format="XYE"))
        return out

    return tmp, instprm, frames


def _select(series, heights, monkeypatch, **cfg):
    tmp, instprm, frames = series
    monkeypatch.setenv("TSUMUGIN_GPX_DIR", str(tmp / "gpx"))
    fes2, caf2 = (PhaseSpec(str(tmp / f"{n}.cif"), n) for n in ("FeS2", "CaF2"))
    runner = make_gsas_runner(
        instrument_path=str(instprm), radiation=Radiation.XRAY_LAB,
        geometry=Geometry.DEBYE_SCHERRER, max_cyc=8, background_coeffs=3)
    res = run_anchored_sequential(
        frames(heights), [fes2], runner=runner, cfg=AnchorConfig(anchor_rwp_max=100.0, **cfg),
        identifier=lambda f: (0.9 if f.axis_value != 1.0 else 0.1,
                              (fes2,) if f.axis_value < 2.0 else (fes2, caf2)))
    (choice,) = [e.payload for e in res.ledger.entries if e.kind == "m10_segment_choice"]
    return res.frames[1], choice


def test_refined_count_detects_a_minority_phase_that_the_fixed_count_misses(series, monkeypatch):
    frame, choice = _select(series, (0.0, _MINORITY_HEIGHT, 0.3), monkeypatch)
    (d,) = choice["delta_bic"]
    assert 0.2 < frame.gof < 0.5, "GOF ≈ 0.3 の条件になっていない"
    assert choice["bic_basis"] == "refined" and 0 < d["n_params_forward"]
    # 足した相の罰は必ず 2 変数分以上 (相分率 + CaF2 自身の変数)
    assert d["n_charged_backward"] >= d["n_charged_forward"] + 2
    assert "CaF2" in frame.phase_names
    assert d["refined"] < 0 < d["fixed"], "固定母数なら落としていた"
    assert [e["frame"] for e in choice["equalized"]] == [1]


def test_absent_phase_is_not_selected(series, monkeypatch):
    frame, choice = _select(series, (0.0, 0.0, 0.3), monkeypatch)
    assert frame.phase_names == ("FeS2",)
    (d,) = choice["delta_bic"]
    assert d["refined"] > 10.0, "僅差でなく明確に退けること (段の revert の差で罰が消えない)"
