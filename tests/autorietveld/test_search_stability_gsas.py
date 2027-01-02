"""探索に渡した実行設定が、どの候補でも効くこと (#191, 実 GSAS・合成データ)。

格子の箱 (±0.02%) を渡す。修正前は、自分の実行設定を持つ ``polish`` だけ箱が外れて 7.0102 Å (−0.05%) へ動いて
いた — 手順の差ではなく条件の差で順位が決まる。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    StabilityOptions,
)

pytestmark = pytest.mark.gsas
pytest.importorskip("GSASII")

_CIF = """data_x
_cell_length_a {a}
_cell_length_b {a}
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


def test_a_cell_box_given_to_the_search_also_holds_for_polish(tmp_path: Path):
    from tsumugin.autorietveld.search import run_recipe_search
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern

    for name, a in (("truth", 7.0), ("start", 7.014)):
        (tmp_path / f"{name}.cif").write_text(_CIF.format(a=a), encoding="utf-8")
    sim = simulate_pattern(
        [SimPhase(str(tmp_path / "truth.cif"), "x", 1.0)], instrument="sync_ds",
        out_dir=str(tmp_path), stem="p", max_counts=1e4, seed=1,
    )
    hist = HistogramSpec(
        data_path=sim.xye_path, instrument_path=sim.instprm_path,
        radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
        data_format="XYE", two_theta_limits=(4.0, 45.0),
    )
    summary = run_recipe_search(
        [hist], [PhaseSpec(str(tmp_path / "start.cif"), "x", format_hint="CIF")],
        names=("default", "polish"), stability=StabilityOptions(bound_cell=0.0002),
        max_cyc=8, save_gpx=False, blas_threads=1,
    )
    cells = {o.candidate.name: o.result.refined_cells["x"][0] for o in summary.outcomes}
    assert set(cells) == {"default", "polish"}
    for name, a in cells.items():
        assert a == pytest.approx(7.014, rel=0.00021), (name, a)
