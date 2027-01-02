"""近すぎる原子の警告が、**精密化後の座標**から出ること (#198, 実 GSAS / 実 TOPAS・合成データ)。

真の構造では Mn が Fe から 1.40 Å (共有結合半径の和 2.71 Å の 0.52 倍) にある。1.75 Å (0.65 倍) から始めると、
入力の構造は検査を通るが、精密化は 1.40 Å へ動かす。Rwp は良く、``validity.passed`` は距離を見ない。
"""

from __future__ import annotations

from pathlib import Path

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
Mn1 Mn 0 0 {z} 1 0.005
"""
_TRUE, _START = 1.40 / 17.0, 1.75 / 17.0
_RECIPE = (
    RefinementStage("bg", {"scale": True, "background": {"coeffs": 3}}, ""),
    RefinementStage("cell", {"cell": True}, ""),
    RefinementStage("coords", {"coords": True}, ""),
)


def _inputs(tmp_path: Path) -> tuple[list[HistogramSpec], list[PhaseSpec]]:
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern

    for name, z in (("truth", _TRUE), ("start", _START)):
        (tmp_path / f"{name}.cif").write_text(_CIF.format(z=f"{z:.6f}"), encoding="utf-8")
    sim = simulate_pattern(
        [SimPhase(str(tmp_path / "truth.cif"), "x", 1.0)], instrument="sync_ds",
        out_dir=str(tmp_path), stem="p", max_counts=1e4, seed=1,
    )
    return (
        [HistogramSpec(
            data_path=sim.xye_path, instrument_path=sim.instprm_path,
            radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
            data_format="XYE", two_theta_limits=(4.0, 45.0),
        )],
        [PhaseSpec(str(tmp_path / "start.cif"), "x", format_hint="CIF")],
    )


def _contact(result) -> list[str]:
    return [w for w in result.validity.warnings if "近すぎます" in w]


def _check(before, after) -> None:
    assert before.validity.passed and not _contact(before)
    assert after.atom_coords["x"]["Mn1"][2] * 17.0 == pytest.approx(1.40, abs=0.05)
    (text,) = _contact(after)
    assert "Fe1" in text and "Mn1" in text


def test_gsas_warns_about_the_refined_coordinates(tmp_path):
    from tsumugin.autorietveld.engine import run_auto_rietveld

    hists, phases = _inputs(tmp_path)
    runs = [
        run_auto_rietveld(hists, phases, recipe=recipe, save_gpx=False, blas_threads=1)
        for recipe in (_RECIPE[:2], _RECIPE)
    ]
    _check(*runs)


@pytest.mark.topas
def test_topas_warns_about_the_refined_coordinates(tmp_path):
    from tsumugin.topas.availability import topas_available
    from tsumugin.topas.engine import run_topas_rietveld

    if not topas_available():
        pytest.skip("tc.exe が無い")
    hists, phases = _inputs(tmp_path)
    runs = [
        run_topas_rietveld(hists, phases, recipe=recipe, save_gpx=False, final_checks=False)
        for recipe in (_RECIPE[:2], _RECIPE)
    ]
    _check(*runs)
