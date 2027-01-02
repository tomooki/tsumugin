"""除外窓を使った fit の Rwp を、残した点だけで測り直した値が結果に載ること (#192, 実 GSAS・合成データ)。

正解は保存した gpx の観測・計算・重みから、残した点だけで直接計算した Rwp。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)

pytestmark = pytest.mark.gsas
pytest.importorskip("GSASII")

_CIF = """data_x
_cell_length_a 7.0
_cell_length_b 7.0
_cell_length_c 17.0
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 120
_symmetry_space_group_name_H-M 'R -3'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
Fe1 Fe 0 0 0 1 0.005
Mn1 Mn 0 0 0.5 1 0.005
"""
_LIMITS = (4.0, 45.0)


def _fit(tmp_path: Path, windows):
    from tsumugin.autorietveld.engine import run_auto_rietveld
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern

    (tmp_path / "x.cif").write_text(_CIF, encoding="utf-8")
    sim = simulate_pattern(
        [SimPhase(str(tmp_path / "x.cif"), "x", 1.0)], instrument="sync_ds",
        out_dir=str(tmp_path), stem="p", max_counts=1e4, seed=1,
    )
    if windows is None:  # いちばん強いピークを窓で外す
        x, y = np.loadtxt(sim.xye_path, comments=("#", "/"), usecols=(0, 1)).T
        used = (x >= _LIMITS[0]) & (x <= _LIMITS[1])
        top = float(x[used][np.argmax(y[used])])
        windows = ((top - 0.4, top + 0.4),)
    result = run_auto_rietveld(
        [HistogramSpec(
            data_path=sim.xye_path, instrument_path=sim.instprm_path,
            radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
            data_format="XYE", two_theta_limits=_LIMITS, excluded_regions=windows,
        )],
        [PhaseSpec(str(tmp_path / "x.cif"), "x", format_hint="CIF")],
        recipe=(
            RefinementStage("bg", {"scale": True, "background": {"coeffs": 3}}, ""),
            RefinementStage("cell", {"cell": True}, ""),
        ),
        keep_gpx=str(tmp_path / "f.gpx"), blas_threads=1,
    )
    return result, windows


def test_the_result_carries_the_rwp_of_the_points_that_were_fitted(tmp_path):
    from tsumugin.autorietveld.engine import _g2sc

    result, windows = _fit(tmp_path, None)
    hist = _g2sc().G2Project(result.gpx_path).histograms()[0]
    x, yo, yc, w = (np.asarray(np.ma.getdata(hist.getdata(k)), float) for k in ("x", "yobs", "ycalc", "yweight"))
    keep = (x >= _LIMITS[0]) & (x <= _LIMITS[1])
    for lo, hi in windows:
        keep &= ~((x >= lo) & (x <= hi))
    direct = 100.0 * np.sqrt((w * (yo - yc) ** 2)[keep].sum() / (w * yo**2)[keep].sum())
    assert result.rwp_included == pytest.approx(direct, rel=2e-3)
    assert result.final_rwp < 0.96 * direct  # GSAS の報告値は小さく出る (実測 7.37 と 7.75)
    assert any("除外窓" in t and f"{result.rwp_included:.2f}" in t for t in result.validity.warnings)


def test_without_windows_nothing_is_added(tmp_path):
    result, _ = _fit(tmp_path, ())
    assert result.rwp_included is None
    assert not any("除外窓" in t for t in result.validity.warnings)


@pytest.mark.topas
def test_topas_already_reports_the_rwp_of_the_points_it_fitted(tmp_path):
    """TOPAS は除外した点の重みを 0 にするので、補正が要らない (``rwp_included`` は None のまま)。"""
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern
    from tsumugin.topas.engine import run_topas_rietveld

    (tmp_path / "x.cif").write_text(_CIF, encoding="utf-8")
    sim = simulate_pattern(
        [SimPhase(str(tmp_path / "x.cif"), "x", 1.0)], instrument="sync_ds",
        out_dir=str(tmp_path), stem="p", max_counts=1e4, seed=1,
    )
    x, y = np.loadtxt(sim.xye_path, comments=("#", "/"), usecols=(0, 1)).T
    used = (x >= _LIMITS[0]) & (x <= _LIMITS[1])
    top = float(x[used][np.argmax(y[used])])
    window = (top - 0.4, top + 0.4)
    result = run_topas_rietveld(
        [HistogramSpec(
            data_path=sim.xye_path, instrument_path=sim.instprm_path,
            radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
            data_format="XYE", two_theta_limits=_LIMITS, excluded_regions=(window,),
        )],
        [PhaseSpec(str(tmp_path / "x.cif"), "x", format_hint="CIF")],
        recipe=(
            RefinementStage("bg", {"scale": True, "background": {"coeffs": 3}}, ""),
            RefinementStage("cell", {"cell": True}, ""),
        ),
        gpx_dir=str(tmp_path / "out"), final_checks=False,
    )
    (path,) = result.fit_pattern_paths
    rows = [ln.split("\t") for ln in Path(path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    head = [h.strip().lstrip("#") for h in rows[0]]
    col = {k: np.array([float(r[head.index(k)]) for r in rows[1:]]) for k in ("x", "yobs", "ycalc", "weight")}
    keep = ~((col["x"] >= window[0]) & (col["x"] <= window[1]))
    assert 0 < (~keep).sum() < keep.sum()
    w, yo, yc = (col[k][keep] for k in ("weight", "yobs", "ycalc"))
    direct = 100.0 * np.sqrt((w * (yo - yc) ** 2).sum() / (w * yo**2).sum())
    assert result.final_rwp == pytest.approx(direct, rel=5e-3)
    assert result.rwp_included is None
