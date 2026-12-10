"""原点の選択が 2 通りある空間群 (#293) を実 tc.exe で確かめる — Si (Fd-3m)。

TOPAS は記号だけなら原点 1、``:2`` で原点 2 と読み、``:1`` では異常終了する (実測)。以前は
``F d -3 m`` + 原点 2 座標 (ループ無し) が**警告なしに**別の構造になり (禁制 222 が計算に出て
Rwp 10.67 → 19.96%)、``F d -3 m :1`` は ``TopasSymmetryError`` で止まっていた。

同じ Si を 4 通りの書き方で渡し、**どれも同じ構造 (同じ Rwp)** になること、決められない
書き方は精密化の前に止まることを見る。
"""

from __future__ import annotations

import math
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
from tsumugin.errors import OriginChoiceError
from tsumugin.topas import engine as eng
from tsumugin.topas.instrument import write_xye
from tsumugin.topas.symmetry import ensure_symops

pytestmark = pytest.mark.topas
pytest.importorskip("periodictable")

_LAMBDA = 0.7093
_A = 5.431
# Si の許される反射と、おおよその相対強度 (原点 1 / 2 どちらで書いても同じ構造)。
_REFLECTIONS = {
    (1, 1, 1): 1000, (2, 2, 0): 600, (3, 1, 1): 350, (4, 0, 0): 90, (3, 3, 1): 130,
    (4, 2, 2): 170, (5, 1, 1): 90, (4, 4, 0): 60, (5, 3, 1): 70,
}

_INSTPRM = (
    "#GSAS-II instrument parameter file\nType:PXC\nBank:1.0\nLam:0.709300\nZero:0.0\n"
    "Polariz.:0.5\nU:2\nV:-2\nW:5\nX:0\nY:0\nSH/L:0.002\n"
)


def _cif(hm: "str | None", x: float, ops: "tuple[str, ...]" = ()) -> str:
    lines = [
        "data_Si",
        f"_cell_length_a {_A}", f"_cell_length_b {_A}", f"_cell_length_c {_A}",
        "_cell_angle_alpha 90", "_cell_angle_beta 90", "_cell_angle_gamma 90",
        f"_symmetry_space_group_name_H-M '{hm}'" if hm else "_symmetry_Int_Tables_number 227",
    ]
    if ops:
        lines += ["loop_", "_space_group_symop_operation_xyz"] + [f"'{op}'" for op in ops]
    lines += [
        "loop_", "_atom_site_label", "_atom_site_type_symbol", "_atom_site_fract_x",
        "_atom_site_fract_y", "_atom_site_fract_z", "_atom_site_occupancy",
        "_atom_site_U_iso_or_equiv",
        f"Si1 Si {x} {x} {x} 1.0 0.005",
    ]
    return "\n".join(lines) + "\n"


def _histogram(tmp_path: Path) -> HistogramSpec:
    grid = np.arange(8.0, 45.0, 0.002)
    y = 20.0 + np.random.default_rng(0).random(grid.size)
    for hkl, height in _REFLECTIONS.items():
        d = _A / math.sqrt(sum(i * i for i in hkl))
        two_theta = 2.0 * math.degrees(math.asin(_LAMBDA / (2.0 * d)))
        y += height * np.exp(-0.5 * ((grid - two_theta) / 0.03) ** 2)
    data = tmp_path / "obs.xye"
    write_xye(data, grid, y)
    (tmp_path / "mo.instprm").write_text(_INSTPRM, encoding="ascii")
    return HistogramSpec(
        data_path=str(data), instrument_path=str(tmp_path / "mo.instprm"),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.DEBYE_SCHERRER, data_format="XYE",
    )


def _run(tmp_path: Path, name: str, text: str):
    path = tmp_path / f"{name}.cif"
    path.write_text(text, encoding="ascii")
    stages = (RefinementStage(label="scale", flags={"scale": True, "background": True}),)
    return eng.run_topas_rietveld(
        [_histogram(tmp_path)], [PhaseSpec(structure_path=str(path), phase_name="Si")],
        recipe=stages, save_gpx=False,
    )


def test_real_si_is_the_same_structure_in_every_explicit_setting(tmp_path):
    """★実 tc.exe: ``:1`` / ``:2`` / ループで設定を示した 4 通りが同じ Rwp に着く (``:1`` も通る)。"""
    # 原点 1 / 2 の一般位置は TOPAS 自身の展開から (ループ付き CIF を作るため; 無ければ生成)。
    origin1 = _run(tmp_path, "s1", _cif("F d -3 m :1", 0.0))
    origin2 = _run(tmp_path, "s2", _cif("F d -3 m :2", 0.125))
    loop2 = _run(tmp_path, "loop2", _cif("F d -3 m", 0.125, ensure_symops("Fd-3m:2", ())))
    loop1 = _run(tmp_path, "loop1", _cif("F d -3 m", 0.0, ensure_symops("Fd-3m", ())))
    # H-M 名の無い CIF (IT 番号 + ループ) は ``227:2`` を書く — tc.exe がそれを原点 2 と読む。
    number = _run(tmp_path, "number", _cif(None, 0.125, ensure_symops("Fd-3m:2", ())))
    rwps = [r.final_rwp for r in (origin1, origin2, loop2, loop1, number)]
    assert all(math.isfinite(r) for r in rwps), rwps
    assert max(rwps) - min(rwps) < 1e-3 * min(rwps), rwps


def test_real_si_without_setting_or_loop_stops_before_tc(tmp_path):
    """★#293 (a): 原点 2 の座標・記号だけ・ループ無し — 以前は禁制 222 が出たまま完走した。"""
    with pytest.raises(OriginChoiceError):
        _run(tmp_path, "plain", _cif("F d -3 m", 0.125))


def test_origin_1_inversion_table_matches_topas_sg_files():
    """`origin_choice` の原点 1 の反転の表を TOPAS 自身の ``Sg/`` (原点 1) と照合する (33 設定)。"""
    import numpy as np

    from tsumugin.origin_choice import _SHORT, resolve_origin_choice
    from tsumugin.site_symmetry import parse_symop

    for symbol in _SHORT:
        for suffix, expected in (("", 1), (":2", 2)):
            ops = ensure_symops(symbol + suffix, ())
            inversions = [op for op in ops if np.allclose(parse_symop(op)[0], -np.eye(3))]
            assert inversions, symbol + suffix
            assert resolve_origin_choice(symbol, None, ops).choice == expected, symbol + suffix
