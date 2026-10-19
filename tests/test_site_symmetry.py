"""特殊位置への射影 — バックエンド非依存の `tsumugin.site_symmetry` (GSAS 非依存で測る)。

2026-10-15 実測: GSAS-II の ``GSASIIspc.SytSym`` は P6₃mc の ``(0.3333, 0.6667, 0)`` を
``('m(110)', 6)`` (一般位置扱い・多重度 3 倍) と判定し、``0.33333`` なら ``('3m(100)', 2)``。
CIF の座標欄が 4 桁だと特殊位置が網から漏れる。ここでは書かれた桁数から許容差を決めて
射影することを測る。
"""

from __future__ import annotations

import pytest

# P6₃mc (No. 186) の一般位置 (GSAS-II の SpcGroup が返す 12 操作と同じ集合)。
P63MC = (
    "x,y,z", "-y,x-y,z", "-x+y,-x,z", "-x,-y,z+1/2", "y,-x+y,z+1/2", "x-y,x,z+1/2",
    "-y,-x,z", "-x+y,y,z", "x,x-y,z", "y,x,z+1/2", "x-y,-y,z+1/2", "-x,-x+y,z+1/2",
)
FOUR_DECIMALS = (0.5e-4, 0.5e-4, 0.5e-4)
#: Pnma (No. 62) の一般位置 8 個。
PNMA = (
    "x,y,z", "1/2-x,1/2+y,1/2+z", "x,1/2-y,z", "1/2-x,-y,1/2+z",
    "-x,-y,-z", "1/2+x,1/2-y,1/2-z", "-x,1/2+y,-z", "1/2+x,y,1/2-z",
)


def test_four_decimal_third_is_snapped_when_precision_is_given():
    """★4 桁の 1/3 は、書かれた桁数の丸め誤差の範囲で 3m サイトと区別できない → 射影する。"""
    from tsumugin.site_symmetry import snap_to_special_position

    x, y, z = snap_to_special_position(P63MC, (0.3333, 0.6667, 0.0), coord_error=FOUR_DECIMALS)
    assert x == pytest.approx(1 / 3, abs=1e-12)
    assert y == pytest.approx(2 / 3, abs=1e-12)


def test_free_axis_is_not_moved():
    """★最小ノルム射影: 3m サイトの z は自由軸なので**ビット同一**で残る。"""
    from tsumugin.site_symmetry import snap_to_special_position

    _, _, z = snap_to_special_position(P63MC, (0.3333, 0.6667, 0.3817), coord_error=FOUR_DECIMALS)
    assert z == 0.3817


def test_displacement_beyond_written_precision_is_kept():
    """陽性対照: 0.3330 は 4 桁の丸めでは 1/3 に届かない (差 3.3e-4) — 実在の変位として残す。"""
    from tsumugin.site_symmetry import snap_to_special_position

    position = (0.3330, 0.6667, 0.0)
    assert snap_to_special_position(P63MC, position, coord_error=FOUR_DECIMALS) == position


def test_three_decimal_third_needs_the_written_precision():
    """★3 桁の 1/3 (``0.667``) は既定の ``tol=1e-4`` では拾えない (像のずれ 1e-3) — 桁数から
    許容差を決めて初めて射影される。4 桁は既定の 1e-4 のちょうど境界 (``-y, x-y`` のずれが
    1.0e-4) で浮動小数の丸め次第なので、精度を渡す形を正とする。"""
    from tsumugin.site_symmetry import snap_to_special_position

    position = (0.667, 0.333, 0.25)
    assert snap_to_special_position(P63MC, position) == position, "既定の挙動は変えない"
    x, y, z = snap_to_special_position(P63MC, position, coord_error=(0.5e-3, 0.5e-3, 0.5e-2))
    assert (x, y) == (pytest.approx(2 / 3, abs=1e-12), pytest.approx(1 / 3, abs=1e-12))
    assert z == 0.25


def test_topas_symmetry_reexports_the_same_functions():
    """`topas.symmetry` からの既存 import は同じ実体を指す (移設で二重実装にしない)。"""
    from tsumugin import site_symmetry
    from tsumugin.topas import symmetry

    for name in (
        "parse_symop", "site_symmetry_projector", "snap_to_special_position",
        "site_coord_axes", "free_coord_axes", "fixed_coord_axes", "site_symmetry_residual",
        "site_coord_classes", "CoordTie", "SiteCoordClasses",
    ):
        assert getattr(symmetry, name) is getattr(site_symmetry, name), name


def test_site_symmetry_module_does_not_import_a_backend():
    """バックエンド非依存: GSAS 経路が TOPAS パッケージを引き込まない。"""
    import ast
    from pathlib import Path

    import tsumugin.site_symmetry as module

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert not any(("topas" in name) or ("GSASII" in name) for name in imported), imported


def test_site_axes_use_the_written_precision():
    """★自由軸・固定軸の判定も、射影と**同じ許容差**で行う (3 桁の 1/3 は 3m サイト)。

    ``(0.333, 0.667, z)`` は既定の 1e-4 では鏡映 ``-y,-x,z`` 上の m サイト (x/y は結束して動ける)
    としか読めない。射影だけ桁数を見て (1/3, 2/3, z) へ載せ、軸判定は m サイトのまま —
    だと、**値が対称で固定される** x/y を「固定」と言えず、座標 esd ``0.0`` の根拠を失う。
    """
    from tsumugin.site_symmetry import site_coord_axes

    position = (0.333, 0.667, 0.25)
    assert site_coord_axes(P63MC, position) == (("z",), ()), "既定の挙動は変えない"
    assert site_coord_axes(P63MC, position, coord_error=(0.5e-3, 0.5e-3, 0.5e-2)) == (
        ("z",), ("x", "y"),
    )


# ---------------- 結束した軸 (#250) ----------------
#
# 軸が結束した特殊位置 — (x,x,x)・(x,-x,z)・(x,2x,1/4) — は「独立に解放してよい軸」(free) にも
# 「値が固定される軸」(fixed) にも入らない。以前の TOPAS 経路はこれを解放しないまま黙って
# 精密化し、GSAS (GetCSxinel で拘束付きで動かす) と変数集合が食い違った (#250)。
# 射影子の像が 1 次元なら「主軸 1 変数 + 従属軸 = 係数·主軸 + 定数」で書ける。

#: 立方晶の 3 回軸 [111] と鏡映 — Fm-3m の 32f (x,x,x) のサイト対称 3m を生成する。
CUBIC_3M = ("x,y,z", "z,x,y", "y,z,x", "y,x,z", "x,z,y", "z,y,x")
#: 三方晶の鏡映 ``-y,-x,z`` — (x,-x,z) を不変にする。
MIRROR_X_MINUS_X = ("x,y,z", "-y,-x,z")
#: 六方の鏡映 ``-x+y,y,z`` と z=1/4 の鏡映 (群として閉じた 4 操作) — P6₃/mmc の 6h (x,2x,1/4)。
HEX_6H = ("x,y,z", "-x+y,y,z", "x,y,-z+1/2", "-x+y,y,-z+1/2")
#: 1 つの操作で x,y,z の 3 軸が 2 次元の平面 (z = (x+y)/2) に結束する — 主軸 1 本では書けない。
PLANE_TIE = ("x,y,z", "x,y,x+y-z")


def _ties(classes):
    return {(t.dependent, t.lead): (t.coefficient, t.offset) for t in classes.ties}


def test_cubic_xxx_ties_y_and_z_to_x():
    """★(x,x,x): 主軸 x を 1 変数で解放し、y = x・z = x。どの軸も固定ではない。"""
    from tsumugin.site_symmetry import site_coord_classes

    classes = site_coord_classes(CUBIC_3M, (0.3, 0.3, 0.3))
    assert classes.free == ()
    assert classes.fixed == ()
    assert classes.unresolved == ()
    assert _ties(classes) == {("y", "x"): (1.0, 0.0), ("z", "x"): (1.0, 0.0)}


def test_mirror_x_minus_x_ties_y_with_a_negative_coefficient_and_a_lattice_offset():
    """★(x,-x,z) を CIF が ``(0.2, 0.8, z)`` と書いても、y = -x + 1 (格子並進は定数に入る)。"""
    from tsumugin.site_symmetry import site_coord_classes

    classes = site_coord_classes(MIRROR_X_MINUS_X, (0.2, 0.8, 0.3))
    assert classes.free == ("z",)
    assert classes.fixed == ()
    coefficient, offset = _ties(classes)[("y", "x")]
    assert coefficient == -1.0
    assert offset == pytest.approx(1.0, abs=1e-12)


def test_hexagonal_x_2x_takes_the_largest_component_as_the_lead():
    """★(x,2x,1/4): 像の基底は (1,2,0)。|成分| 最大の y を主軸にし、x = ½·y (係数 ≤ 1)。z は固定。"""
    from tsumugin.site_symmetry import site_coord_classes

    classes = site_coord_classes(HEX_6H, (0.2, 0.4, 0.25))
    assert classes.free == ()
    assert classes.fixed == ("z",)
    assert _ties(classes) == {("x", "y"): (0.5, 0.0)}


@pytest.mark.parametrize(
    ("ops", "position"),
    [(CUBIC_3M, (0.3, 0.3, 0.3)), (MIRROR_X_MINUS_X, (0.2, 0.8, 0.3)), (HEX_6H, (0.2, 0.4, 0.25))],
)
def test_every_allowed_displacement_obeys_the_ties(ops, position):
    """結束は射影子の像そのもの: 許される変位 ``P·w`` はどれも ``d_dep = 係数·d_lead`` を満たし、
    主軸は実際に動く (像が主軸方向に 0 でない)。"""
    import numpy as np

    from tsumugin.site_symmetry import site_coord_classes, site_symmetry_projector

    classes = site_coord_classes(ops, position)
    projector = site_symmetry_projector(ops, position)
    axes = {"x": 0, "y": 1, "z": 2}
    rng = np.random.default_rng(250)
    for _ in range(5):
        shift = projector @ rng.normal(size=3)
        for tie in classes.ties:
            assert shift[axes[tie.dependent]] == pytest.approx(
                tie.coefficient * shift[axes[tie.lead]], abs=1e-12
            )
            assert abs(shift[axes[tie.lead]]) > 1e-6


def test_a_tie_of_rank_two_is_reported_not_silently_fixed():
    """像が 2 次元以上の結束は主軸 1 本で書けない — 黙って固定扱いにせず ``unresolved`` で返す。"""
    from tsumugin.site_symmetry import site_coord_classes

    classes = site_coord_classes(PLANE_TIE, (0.1, 0.3, 0.2))
    assert classes.ties == ()
    assert classes.unresolved == ("x", "y", "z")
    assert classes.free == ()
    assert classes.fixed == ()


def test_untied_sites_have_no_ties():
    """一般位置・鏡面上の点・反転中心には結束が無い (分類は従来どおり)。"""
    from tsumugin.site_symmetry import site_coord_axes, site_coord_classes

    for position in ((0.123, 0.456, 0.789), (0.1882, 0.25, 0.167), (0.0, 0.0, 0.0)):
        classes = site_coord_classes(PNMA, position)
        assert classes.ties == () and classes.unresolved == ()
        assert (classes.free, classes.fixed) == site_coord_axes(PNMA, position)


def test_no_symops_means_no_ties():
    from tsumugin.site_symmetry import site_coord_classes

    assert site_coord_classes((), (0.3, 0.3, 0.3)) == ((), (), (), ())
