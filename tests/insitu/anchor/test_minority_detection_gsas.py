"""#262 の陽性対照 (合成): 既知量の少数相を足したパターンで、実 GSAS-II の相集合選択を確かめる。

pyrite (FeS2) に fluorite (CaF2) を少量足し、esd を過大評価して GOF ≈ 0.3 にする (Issue の実データと
同じ条件)。固定母数 (1 相 = 12 変数) は少数相を落とし、実際の変数の数で数えると採る。相を足して
いないフレームではどちらも採らない (陰性対照)。公開ベンチや未公開データは使わない。
"""

from __future__ import annotations

import json
from pathlib import Path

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


@pytest.fixture(scope="module")
def detection_spec(tmp_path_factory):
    """引数は全部 JSON にできる値。"""
    import numpy as np

    from tsumugin.instprm import build_instprm_text

    tmp = tmp_path_factory.mktemp("detection")
    prm = tmp / "cuka1.instprm"
    prm.write_text(build_instprm_text(radiation=Radiation.XRAY_LAB, wavelength=1.5405980), encoding="utf-8")
    for name, text in (("FeS2", _FES2), ("CaF2", _CAF2)):
        (tmp / f"{name}.cif").write_text(text, encoding="utf-8")
    x, major = _simulate(tmp, tmp / "FeS2.cif", prm)
    y = np.random.default_rng(3).poisson(1.0e4 * major + 200.0).astype(float)
    np.savetxt(tmp / "f0.xye", np.column_stack([x, y, _ESD_INFLATION * np.sqrt(y)]), fmt="%.6f")
    return json.loads(json.dumps({
        "frames": [{"data_path": str(tmp / "f0.xye"), "data_format": "XYE"}],
        "phases": [{"structure_path": str(tmp / f"{n}.cif"), "phase_name": n} for n in ("FeS2", "CaF2")],
        "minority_phase": "CaF2", "target_frames": [0],
        "instrument": {"path": str(prm), "radiation": "xray_lab", "geometry": "debye_scherrer",
                       "background_coeffs": 3, "max_cyc": 8},
        "anchor_config": {"anchor_rwp_max": 100.0}, "gpx_dir": str(tmp / "gpx"),
    }))


def test_detection_limit_from_json_only(detection_spec):
    """#262 要望 3: 既知量を足して検出限界を測る手順が、② から JSON だけで端から端まで走る。

    足す量の正しさは、足す計算と別の経路 — 2 相の精密化が返す重量分率 — で確かめる。
    """
    from tsumugin.mcp.anchor_tools import measure_detection_limit

    out = measure_detection_limit(**detection_spec, detection={"doses": [0.002, 0.03, 0.10]})
    assert "error" not in out, out
    json.dumps(out, allow_nan=False)
    by_dose = {o["dose"]: o for o in out["outcomes"]}
    assert {d: o["status"] for d, o in by_dose.items()} == {
        0.0: "not_detected", 0.002: "not_detected", 0.03: "detected", 0.10: "detected"}
    assert (out["detection_limit"], out["status"]) == (0.03, "bracketed")
    # 足した量が、独立な 2 相の精密化の重量分率として返ってくる
    assert by_dose[0.10]["weight_fraction"] == pytest.approx(0.10, abs=0.01)
    assert by_dose[0.03]["weight_fraction"] == pytest.approx(0.03, abs=0.006)
    assert by_dose[0.10]["delta_bic"]["refined"] < by_dose[0.03]["delta_bic"]["refined"] < 0


def test_dose_is_a_fraction_of_all_phases_when_the_major_side_has_two(detection_spec, tmp_path):
    """主相側が 2 相 (相分率の和の拘束つき) でも、足す量は全結晶相に対する重量分率になる。"""
    import numpy as np

    from tsumugin.mcp.anchor_tools import measure_detection_limit

    s = detection_spec
    (tmp_path / "KCl.cif").write_text(_CIF.format(name="KCl", a=6.2917, sg="F m -3 m", atoms=(
        "K1 K 0 0 0 1.0 0.02\nCl1 Cl 0.5 0.5 0.5 1.0 0.02")), encoding="utf-8")
    curves = [
        _simulate(tmp_path, cif, s["instrument"]["path"])
        for cif in (Path(s["phases"][0]["structure_path"]), tmp_path / "KCl.cif")]
    y = np.random.default_rng(4).poisson(1.0e4 * (curves[0][1] + curves[1][1]) + 200.0).astype(float)
    np.savetxt(tmp_path / "two.xye", np.column_stack([curves[0][0], y, np.sqrt(y)]), fmt="%.6f")
    out = measure_detection_limit(**{
        **s, "frames": [{"data_path": str(tmp_path / "two.xye"), "data_format": "XYE"}],
        "phases": [*s["phases"], {"structure_path": str(tmp_path / "KCl.cif"), "phase_name": "KCl"}],
        "gpx_dir": str(tmp_path / "gpx")}, detection={"doses": [0.1]})
    assert out["base_phases"] == {"0": ["FeS2", "KCl"]}
    at10 = out["outcomes"][-1]
    assert at10["status"] == "detected" and at10["weight_fraction"] == pytest.approx(0.10, abs=0.01)


def test_injected_phase_takes_the_given_cell_and_width(detection_spec, tmp_path):
    """`injected_cell` は線の位置を、`crystallite_size_um` は線幅を動かす (指定が黙って無視されない)。"""
    import numpy as np

    from tsumugin.autorietveld.model import PhaseSpec
    from tsumugin.insitu.anchor import DetectionConfig
    from tsumugin.insitu.anchor.injection import gsas_injector

    s = detection_spec
    runner = make_gsas_runner(
        instrument_path=s["instrument"]["path"], radiation=Radiation.XRAY_LAB,
        geometry=Geometry.DEBYE_SCHERRER, max_cyc=8, background_coeffs=3)
    frame = FrameSpec.from_dict(s["frames"][0])
    major, minor = (PhaseSpec.from_dict(p) for p in s["phases"])
    from tsumugin.gpxstore import GpxContext, gpx_context

    with gpx_context(GpxContext(run_dir=str(tmp_path))):
        base = runner(frame, (major,), None)

    def added(name, **kw):
        out = tmp_path / name
        out.mkdir()
        cfg = DetectionConfig(noise_seed=None, **kw)
        got = gsas_injector(frame, base, minor, (0.0, 0.2, 0.5), str(out), cfg)
        blank, y20, y50 = (np.loadtxt(got[d].data_path) for d in (0.0, 0.2, 0.5))
        assert blank[:, 1] == pytest.approx(np.loadtxt(frame.data_path)[:, 1], rel=1e-6)
        d20, d50 = y20[:, 1] - blank[:, 1], y50[:, 1] - blank[:, 1]
        assert d50.max() / d20.max() == pytest.approx((0.5 / 0.5) / (0.2 / 0.8), rel=1e-3)
        return blank[:, 0], d50

    def peak(a, h, k, l_):
        return 2 * np.degrees(np.arcsin(1.540598 / (2 * a / np.sqrt(h * h + k * k + l_ * l_))))

    def assert_lines_at(d, a):
        # (111) と (220) は高さがほぼ同じで、どちらが最大かは主相の fit (ゼロ点など) しだい。両方を見る
        for hkl in ((1, 1, 1), (2, 2, 0)):
            near = np.abs(x - peak(a, *hkl)) < 0.5
            top = d[near].argmax()
            assert d[near][top] > 0.5 * d.max(), f"{hkl} の線が a = {a} の位置に無い"
            assert x[near][top] == pytest.approx(peak(a, *hkl), abs=0.05)

    x, plain = added("plain")
    assert_lines_at(plain, 5.463)
    _, moved = added("cell", injected_cell=(5.6, 5.6, 5.6, 90, 90, 90))
    assert_lines_at(moved, 5.6)
    _, broad = added("size", crystallite_size_um=0.01)
    assert broad.max() < 0.5 * plain.max()
    assert broad.sum() == pytest.approx(plain.sum(), rel=0.1), "線幅だけが変わり、量は変わらない"

    # 測れない指定は、もっともらしい限界を返さずに止まる (主相の fit は使い回す)
    from tsumugin.errors import InjectionError

    (tmp_path / "bad.cif").write_text("not a cif", encoding="utf-8")
    for phase, cfg, text in (
        (minor, DetectionConfig(injected_cell=(5.463, 5.463, 6.2, 90, 90, 90)), "対称性"),
        (PhaseSpec(str(tmp_path / "bad.cif"), "CaF2"), DetectionConfig(), "bad.cif"),
    ):
        with pytest.raises(InjectionError, match=text):
            gsas_injector(frame, base, phase, (0.1,), str(tmp_path), cfg)


def test_points_at_or_below_zero_are_kept_so_that_injected_peaks_have_no_holes(detection_spec, tmp_path):
    """背景を引いて 0 以下になった点は GSAS が重み 0 で読む。足した相のピークがそこに立つなら使う点に戻す。"""
    import numpy as np

    from tsumugin.autorietveld.model import PhaseSpec
    from tsumugin.gpxstore import GpxContext, gpx_context
    from tsumugin.insitu.anchor import DetectionConfig
    from tsumugin.insitu.anchor.injection import gsas_injector

    s = detection_spec
    x, y, esd = np.loadtxt(s["frames"][0]["data_path"]).T
    net = y - np.percentile(y, 30)
    path = tmp_path / "net.xye"
    np.savetxt(path, np.column_stack([x, net, esd]), fmt="%.6f")
    runner = make_gsas_runner(
        instrument_path=s["instrument"]["path"], radiation=Radiation.XRAY_LAB,
        geometry=Geometry.DEBYE_SCHERRER, max_cyc=8, background_coeffs=3)
    frame = FrameSpec(str(path), data_format="XYE")
    major, minor = (PhaseSpec.from_dict(p) for p in s["phases"])
    with gpx_context(GpxContext(run_dir=str(tmp_path))):
        base = runner(frame, (major,), None)
    got = gsas_injector(frame, base, minor, (0.0, 0.1), str(tmp_path), DetectionConfig(noise_seed=None))
    assert (net <= 0).sum() > 500
    blank, dosed = (np.loadtxt(got[d].data_path)[:, 1] for d in (0.0, 0.1))
    assert blank == pytest.approx(net, abs=1e-3), "負の強度が 0 に切り上げられていない"
    assert ((dosed - blank) > 0).any() and (dosed - blank).min() > -1e-3
    for dose in (0.0, 0.1):
        written = np.loadtxt(got[dose].data_path)
        assert len(written) == len(x)
        assert written[:, 2].max() < 1.5 * esd.max(), "誤差が発散していない"
