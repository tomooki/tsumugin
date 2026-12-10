"""固定の選択配向の項の系統 (y/k) を相の Laue 群と照合する (#287)。

TOPAS は ``PO_Spherical_Harmonics`` の項を相の Laue 群で書き分ける — 立方晶 (m-3, m-3m) は立方調和
``k00``/``k41``/…、それ以外は球面調和 ``y00``/``y20``/…。相と合わない系統の係数を固定値で張ると
tc.exe は ``Abnormal program termination`` で落ち、原因の分からない ``TopasRunError`` になる
(実測: 立方晶 Cu に ``{ y00 !c00 1 y40 !c40 0.5 }``)。精密化の**前に**相の対称操作で判定して止める。

判定の入力は空間群記号ではなく**対称操作** (記号の文字列解析は ``P2_13``・``Ia-3d``・``:2`` で誤判定しうる)。
"""

from __future__ import annotations

from fractions import Fraction
from itertools import product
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
from tsumugin.errors import InvalidPhaseSpecError
from tsumugin.site_symmetry import is_cubic_symmetry, parse_symop

# ---------------- 群の一般位置を生成元から作る (テスト用) ----------------


def _fmt(rotation: np.ndarray, translation: np.ndarray) -> str:
    parts = []
    for row, t in zip(rotation, translation):
        terms = []
        for coeff, axis in zip(row, "xyz"):
            if coeff:
                terms.append(("-" if coeff < 0 else "+") + axis)
        frac = Fraction(float(t)).limit_denominator(12)
        if frac:
            terms.append(f"+{frac}")
        parts.append("".join(terms).lstrip("+"))
    return ",".join(parts)


def _general_positions(generators: "list[str]", centering: "tuple[tuple[float, ...], ...]" = ()) -> "list[str]":
    """生成元 (+ 中心並進) の閉包 = 一般位置の並び (``.sg`` / CIF と同じ形の文字列)。"""
    ops = {(tuple(np.eye(3, dtype=int).ravel()), (0.0, 0.0, 0.0))}
    gens = [parse_symop(g) for g in generators]
    gens = [(r.astype(int), t) for r, t in gens]
    frontier = list(ops)
    while frontier:
        new = []
        for (rk, tk), (rg, tg) in product(frontier, gens):
            r1 = np.array(rk).reshape(3, 3)
            r = rg @ r1
            t = np.mod(rg @ np.array(tk) + tg, 1.0).round(6) % 1.0
            key = (tuple(r.ravel()), tuple(t))
            if key not in ops:
                ops.add(key)
                new.append(key)
        frontier = new
    out = []
    for c in ((0.0, 0.0, 0.0), *centering):
        for r, t in sorted(ops):
            out.append(_fmt(np.array(r).reshape(3, 3), np.mod(np.array(t) + c, 1.0)))
    return out


_FM3M = _general_positions(
    ["z,x,y", "-x,-y,z", "-x,y,-z", "y,x,-z", "-x,-y,-z"],
    ((0, 0.5, 0.5), (0.5, 0, 0.5), (0.5, 0.5, 0)),
)
_PM3 = _general_positions(["z,x,y", "-x,-y,z", "-x,y,-z", "-x,-y,-z"])
_P213 = _general_positions(["z,x,y", "-x+1/2,-y,z+1/2", "-x,y+1/2,-z+1/2"])
#: Ia-3d は生成元の閉包だけで体心並進 (1/2,1/2,1/2) まで生じる (中心並進を足すと二重になる)。
_IA3D = _general_positions(
    ["-x+1/2,-y,z+1/2", "-x,y+1/2,-z+1/2", "z,x,y", "y+3/4,x+1/4,-z+1/4", "-x,-y,-z"],
)
#: R-3m の**菱面体軸設定**: ``z,x,y`` (3 回軸 [111]) を持つが立方晶ではない — 座標軸方向の 2 回軸が無い。
_R3M_RHOMB = _general_positions(["z,x,y", "-y,-x,-z", "-x,-y,-z"])
_R3M_HEX = _general_positions(["-y,x-y,z", "y,x,-z", "-x,-y,-z"], ((2 / 3, 1 / 3, 1 / 3), (1 / 3, 2 / 3, 2 / 3)))
_P4MMM = _general_positions(["-y,x,z", "x,-y,-z", "-x,-y,-z"])
_PNMA = _general_positions(["-x+1/2,-y,z+1/2", "-x,y+1/2,-z", "-x,-y,-z"])


def test_generated_groups_have_the_textbook_orders():
    """生成器の検算 (群位数が国際表と合わないなら以下のテストは何も示さない)。"""
    assert [len(g) for g in (_FM3M, _PM3, _P213, _IA3D, _R3M_RHOMB, _R3M_HEX, _P4MMM, _PNMA)] == [
        192, 24, 12, 96, 12, 36, 16, 8,
    ]


@pytest.mark.parametrize(
    ("ops", "expected"),
    [
        (_FM3M, True), (_PM3, True), (_P213, True), (_IA3D, True),
        (_R3M_RHOMB, False), (_R3M_HEX, False), (_P4MMM, False), (_PNMA, False),
    ],
    ids=["Fm-3m", "Pm-3", "P2_13", "Ia-3d", "R-3m:R", "R-3m:H", "P4/mmm", "Pnma"],
)
def test_cubic_is_decided_from_the_symmetry_operations(ops, expected):
    assert is_cubic_symmetry(ops) is expected


def test_cubic_is_undecided_without_operations():
    """判定できないものは拒否しない — 呼び手は素通しにする。"""
    assert is_cubic_symmetry(()) is None


def test_unreadable_operations_are_skipped_not_fatal():
    assert is_cubic_symmetry(["not an op", *_PM3]) is True
    assert is_cubic_symmetry(["not an op"]) is None


# ---------------- エンジン: tc.exe を呼ぶ前に止まる ----------------

_CU_CIF = """\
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
 _symmetry_equiv_pos_as_xyz
{ops}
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

_Y_FAMILY = FixedPreferredOrientation(order=4, coefficients={"y20": 0.1, "y40": 0.5})
_K_FAMILY = FixedPreferredOrientation(order=4, coefficients={"k41": 0.3})
_EMPTY = FixedPreferredOrientation(order=2, coefficients={})


@pytest.fixture()
def cu_cif(tmp_path) -> Path:
    path = tmp_path / "cu.cif"
    path.write_text(_CU_CIF.format(ops="\n".join(f" '{op}'" for op in _FM3M)), encoding="ascii")
    return path


@pytest.fixture()
def no_sg_cache(monkeypatch):
    """TOPAS の ``Sg/`` キャッシュを空にする (CIF の対称操作だけで判定させる; 環境非依存)。"""
    from tsumugin.topas import symmetry

    monkeypatch.setattr(symmetry, "read_sg_symops", lambda sg, home=None: ())


@pytest.fixture()
def tc_calls(monkeypatch) -> "list[str]":
    """tc.exe の代わり。呼ばれた INP を記録し、精密化は 1 段も進めない。"""
    from tsumugin.topas import engine as eng

    calls: list[str] = []

    class _Run:
        out_text = "r_p 1.0 r_wp 10.0 r_exp 5.0 gof 1.5\np0 1.0`_0.01\n"
        results_text = "r_wp\t10.0\ngof\t1.5\n"
        stdout = ""

    def fake_run_tc(inp_text, **kwargs):
        calls.append(inp_text)
        return _Run()

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    return calls


def _hist(synthetic_data) -> HistogramSpec:
    return HistogramSpec(
        data_path=str(synthetic_data[0]), instrument_path=str(synthetic_data[1]),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="XYE",
    )


def _run(synthetic_data, phase: PhaseSpec):
    from tsumugin.topas import engine as eng

    return eng.run_topas_rietveld(
        [_hist(synthetic_data)], [phase],
        recipe=(RefinementStage(label="scale", flags={"scale": True}),), save_gpx=False,
    )


@pytest.mark.usefixtures("no_sg_cache")
@pytest.mark.parametrize(
    ("which", "fixed", "family"),
    [("cubic", _Y_FAMILY, "y"), ("pnma", _K_FAMILY, "k")],
    ids=["cubic-with-y", "orthorhombic-with-k"],
)
def test_mismatched_family_stops_before_tc_exe(
    synthetic_data, synthetic_cif, cu_cif, tc_calls, which, fixed, family
):
    cif = cu_cif if which == "cubic" else synthetic_cif
    phase = PhaseSpec(structure_path=str(cif), phase_name="Ph", fixed_preferred_orientation=fixed)
    with pytest.raises(InvalidPhaseSpecError) as excinfo:
        _run(synthetic_data, phase)
    assert tc_calls == [], "tc.exe を起動する前に止まっていない"
    message = str(excinfo.value)
    assert "Ph" in message
    for name in fixed.coefficients:
        assert name in message
    assert "代表フレーム" in message
    # 相の Laue 群の系統を正しく名指しする (逆の系統を案内すると利用者は直せない)
    assert f"({'k' if which == 'cubic' else 'y'} 系)" in message
    assert ("立方晶以外" in message) is (which != "cubic")


@pytest.mark.usefixtures("no_sg_cache")
@pytest.mark.parametrize(
    ("which", "fixed"),
    [("cubic", _K_FAMILY), ("pnma", _Y_FAMILY), ("cubic", _EMPTY), ("pnma", _EMPTY)],
    ids=["cubic-with-k", "orthorhombic-with-y", "cubic-empty", "orthorhombic-empty"],
)
def test_matching_family_and_empty_coefficients_pass(
    synthetic_data, synthetic_cif, cu_cif, tc_calls, which, fixed
):
    cif = cu_cif if which == "cubic" else synthetic_cif
    phase = PhaseSpec(structure_path=str(cif), phase_name="Ph", fixed_preferred_orientation=fixed)
    _run(synthetic_data, phase)
    assert tc_calls, "正しい組が tc.exe まで届いていない"


def test_judgement_follows_the_sg_file_tc_exe_reads(synthetic_data, synthetic_cif, tc_calls, monkeypatch):
    """tc.exe は INP の ``space_group`` (記号) から ``Sg/*.sg`` を引く — 判定もそれに従う (CIF と食い違うとき)。

    CIF は Pnma の対称操作だが、記号の ``.sg`` が立方晶なら tc.exe は k 系で書く。
    """
    from tsumugin.topas import symmetry

    monkeypatch.setattr(symmetry, "read_sg_symops", lambda sg, home=None: tuple(_PM3))
    phase = PhaseSpec(structure_path=str(synthetic_cif), phase_name="Ph", fixed_preferred_orientation=_Y_FAMILY)
    with pytest.raises(InvalidPhaseSpecError):
        _run(synthetic_data, phase)
    assert tc_calls == []


@pytest.mark.parametrize("fixed", [_Y_FAMILY, _K_FAMILY], ids=["y", "k"])
def test_undecidable_symmetry_is_passed_through(synthetic_data, tmp_path, tc_calls, monkeypatch, fixed):
    """対称操作がどこからも取れない相は判定しない (現状どおり tc.exe に任せる)。

    両系統で確かめる — 片方だけだと「判定不能を立方晶以外とみなす」等の退行が素通りする。
    """
    from tsumugin.topas import engine as eng

    monkeypatch.setattr(eng, "_phase_symops_for_po_check", lambda sg, symops: ())
    cif = tmp_path / "cu.cif"
    cif.write_text(_CU_CIF.format(ops="\n".join(f" '{op}'" for op in _FM3M)), encoding="ascii")
    phase = PhaseSpec(structure_path=str(cif), phase_name="Ph", fixed_preferred_orientation=fixed)
    _run(synthetic_data, phase)
    assert tc_calls


# ---------------- Sg/ のファイル名: 原点選択の ``:`` ----------------


def test_sg_file_name_encodes_the_origin_choice_colon(tmp_path):
    """tc.exe は ``Fd-3m:2`` の ``.sg`` を ``fd-3mq2.sg`` に書く (``:`` → ``q``, 実測)。

    符号化を知らないと原点選択つきの群で ``Sg/`` から操作を引けず、判定は CIF 頼みになり、
    CIF に操作が無ければ `TopasSymmetryError` で止まる (生成は成功しているのに)。
    """
    from tsumugin.topas.symmetry import read_sg_symops

    sg = tmp_path / "Sg" / "fd-3mq2.sg"
    sg.parent.mkdir(parents=True)
    sg.write_text("space_group\n{\n}\nxyzs\n{\n\tx, y, z \n\t-x, -y, -z \n}\n", encoding="utf-8")
    assert read_sg_symops("Fd-3m:2", home=tmp_path) == ("x, y, z", "-x, -y, -z")


# ---------------- ★実 tc.exe: 判定器と tc.exe の系統の対応表 ----------------

#: (INP の space_group, 格子行, tc.exe が書く系統)。2026-11-04 に実 tc.exe (TOPAS 7) の ``.out`` で実測。
#: R-3m の菱面体軸設定は記号で渡す手段が無い (``R-3m:R``/``R-3mR``/``166:R`` はいずれも異常終了)
#: — 菱面体軸の CIF でも INP には ``R-3m`` が渡り tc.exe は六方晶軸として y 系で書く。
_TC_TABLE = [
    ("Fm-3m", "a 4 b 4 c 4", "k"),
    ("Pm-3", "a 4 b 4 c 4", "k"),
    ("P213", "a 6 b 6 c 6", "k"),
    ("Ia-3d", "a 12 b 12 c 12", "k"),
    ("Fd-3m:2", "a 8 b 8 c 8", "k"),
    ("Pa-3", "a 6 b 6 c 6", "k"),
    ("I-43d", "a 7 b 7 c 7", "k"),
    ("R-3m", "a 3 b 3 c 15 ga 120", "y"),
    ("P4/mmm", "a 3.6 b 3.6 c 3.8", "y"),
    ("Pnma", "a 6 b 4 c 5", "y"),
]


@pytest.mark.topas
@pytest.mark.parametrize(("space_group", "cell", "family"), _TC_TABLE, ids=[r[0] for r in _TC_TABLE])
def test_real_tc_exe_harmonic_family_matches_the_cubic_judgement(tmp_path, space_group, cell, family):
    """★実 tc.exe: 短い形 ``PO_Spherical_Harmonics(po, 8)`` の ``.out`` の系統 = 判定器の答え。

    判定器は tc.exe が読むのと同じ ``Sg/<sg>.sg`` の操作で判定する。
    """
    import re

    from tsumugin.topas.driver import run_tc
    from tsumugin.topas.symmetry import read_sg_symops

    (tmp_path / "d.xye").write_text(
        "\n".join(f"{5 + 0.02 * i:.3f} {110 if i % 500 < 5 else 10} 1" for i in range(2000)) + "\n",
        encoding="ascii",
    )
    inp = (
        "iters 3\n"
        'xdd "d.xye"\n  bkg @ 0\n  lam ymin_on_ymax 0.001 la 1 lo 1.5406 lh 0.1\n'
        "  CS_L(@, 100)\n  str\n"
        f"    space_group {space_group}\n    {cell}\n"
        "    site A x 0 y 0 z 0 occ Cu 1 beq 1\n    scale @ 0.0001\n"
        "    PO_Spherical_Harmonics(po, 8)\n"
    )
    run_tc(inp, workdir=tmp_path, basename="p", timeout=120)
    out = (tmp_path / "p.out").read_text(encoding="utf-8", errors="replace")
    block = re.search(r"PO_Spherical_Harmonics\([^{]*\{(.*?)\}", out, re.S)
    assert block is not None, out[-2000:]
    written = {name[0] for name in re.findall(r"\b([yk]\d\d[pm]?)\b", block.group(1))}
    assert written == {family}, (space_group, block.group(1))

    ops = read_sg_symops(space_group)
    assert ops, f"Sg/ から {space_group} の操作を引けない"
    assert is_cubic_symmetry(ops) is (family == "k")
