"""立方晶の選択配向 (立方調和 ``k00``/``k41``/``k61``/``k81``) を実 tc.exe で往復させる。

PR #285 (T7) で発見: 立方晶では tc.exe が ``.out`` に ``k00 !…_c00 1`` + ``k41`` … と書くが、
`FixedPreferredOrientation` は ``y`` 系の項名しか受理せず、固定の種付けは ``y00`` を基準に書いて
いた (``y00`` と ``k41`` の混在・立方晶で ``y00`` だけの行は**どちらも tc.exe が異常終了する**, 実測)。
代表フレームの結果をそのまま系列の固定値へ渡せることを、観測を作って実 tc.exe で確かめる。
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from tsumugin.autorietveld.model import (
    FixedPreferredOrientation,
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)
from tsumugin.topas import engine as eng
from tsumugin.topas.instrument import write_xye

pytestmark = pytest.mark.topas
pytest.importorskip("periodictable")

_CIF = """\
data_Cu
_cell_length_a 3.615
_cell_length_b 3.615
_cell_length_c 3.615
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M 'F m -3 m'
_symmetry_Int_Tables_number 225
loop_
 _atom_site_label
 _atom_site_type_symbol
 _atom_site_fract_x
 _atom_site_fract_y
 _atom_site_fract_z
 _atom_site_occupancy
 _atom_site_U_iso_or_equiv
 Cu Cu 0 0 0 1 0.008
"""

_INSTPRM = (
    "#GSAS-II instrument parameter file\nType:PXC\nBank:1.0\nLam:0.709300\nZero:0.0\n"
    "Polariz.:0.5\nU:2\nV:-2\nW:5\nX:0\nY:0\nSH/L:0.002\n"
)


def _inputs(tmp_path: Path) -> "tuple[HistogramSpec, PhaseSpec]":
    """Cu (Fm-3m) の反射に**強度の偏り**を持たせた観測 (立方調和の係数が非零に決まる)。"""
    grid = np.arange(8.0, 45.0, 0.002)
    y = 10.0 + np.random.default_rng(0).random(grid.size)
    for position, height in ((19.9, 1000), (23.0, 300), (32.7, 500), (38.6, 800), (40.4, 120)):
        y += height * np.exp(-0.5 * ((grid - position) / 0.03) ** 2)
    data = tmp_path / "obs.xye"
    write_xye(data, grid, y)
    (tmp_path / "cu.cif").write_text(_CIF, encoding="ascii")
    (tmp_path / "mo.instprm").write_text(_INSTPRM, encoding="ascii")
    hist = HistogramSpec(
        data_path=str(data), instrument_path=str(tmp_path / "mo.instprm"),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.DEBYE_SCHERRER, data_format="XYE",
    )
    return hist, PhaseSpec(structure_path=str(tmp_path / "cu.cif"), phase_name="Cu")


@pytest.mark.parametrize("order", [8, 2])
def test_real_cubic_orientation_can_be_fixed_for_a_series(tmp_path, order):
    """★実 tc.exe: 立方晶の代表フレームの選択配向を**そのまま**固定値として渡せ、値が動かずに報告される。

    2 次は立方晶では ``k00`` しか無い (係数が空) — 補正は恒等的に 1 で、固定でも落ちない。
    """
    hist, phase = _inputs(tmp_path)
    stages = (
        RefinementStage(label="scale", flags={"scale": True, "background": True}),
        RefinementStage(label="po", flags={"preferred_orientation": order}),
    )
    first = eng.run_topas_rietveld([hist], [phase], recipe=stages, save_gpx=False)
    assert math.isfinite(first.final_rwp)
    po = first.preferred_orientation["Cu"]["h0"]
    assert po["order"] == order
    names = set(po["coefficients"])
    assert names == ({"k41", "k61", "k81"} if order == 8 else set()), names

    fixed = FixedPreferredOrientation.from_dict(po)
    second = eng.run_topas_rietveld(
        [hist], [phase.__class__(**{**phase.__dict__, "fixed_preferred_orientation": fixed})],
        recipe=stages, save_gpx=False,
    )
    assert math.isfinite(second.final_rwp)
    if order == 8:
        assert FixedPreferredOrientation.from_dict(second.preferred_orientation["Cu"]["h0"]) == fixed
    assert second.final_rwp < first.final_rwp * 1.1, (first.final_rwp, second.final_rwp)
