"""GSAS 経路の原点選択 (#293) — GSAS-II が**別の構造を作ると実測で確かめた** CIF だけを止める。

GSAS-II の読み方 (実測 2026-11-22, Si; ``_symmetry_Int_Tables_number`` があれば群は番号から作る):

| CIF                                                    | GSAS が作った Si / 群     | 検査   |
|--------------------------------------------------------|--------------------------|--------|
| ``F d -3 m`` (+227) 原点 2 座標・ループ無し             | 8a 多重度 8              | 通す   |
| ``Fd-3m`` / ``F d -3 m :1`` + 原点 1 のループ           | 1→2 にずらして 8a        | 通す   |
| ``Fd-3m:1`` / ``F d -3 m S`` + 227 + 原点 1 のループ    | 8a                       | 通す   |
| ``Fddd`` + ループ (GSAS 自身の書き出し, CuCr2O4)        | Cu 8                     | 通す   |
| ``F d -3 m :1`` 原点 1・ループ無し                      | **16c 多重度 16**        | 止める |
| ``Fd-3m:2`` / ``Fd-3m:1`` (番号無し)                   | **P 1**                  | 止める |
| ``F d -3 m S`` (番号無し) + 原点 1 のループ             | **ずらさず 16c**         | 止める |
| Pn-3 の原点 1 + ループ                                  | **ずらさない** (表の綴り違い) | 止める |

記号だけ・ループ無しの原点 1 座標は CIF から区別できないので止めない (GSAS は原点 2 と読む;
事後確認は #302)。
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import pytest

from tsumugin.errors import OriginChoiceError

_REPO = Path(__file__).resolve().parents[2]
_CUCR2O4 = _REPO / "docs/benchmark/testdata/m9/cucr2o4/CuCr2O4.cif"
_SI_ORIGIN1_OPS = ("x, y, z", "-x+1/4, -y+1/4, -z+1/4")


def _si_cif(
    tmp_path: Path, hm: str, x: str, ops: "tuple[str, ...]" = (), *, extra: str = "",
    name: str = "Si.cif",
) -> Path:
    lines = [
        "data_Si",
        "_cell_length_a 5.431",
        "_cell_length_b 5.431",
        "_cell_length_c 5.431",
        "_cell_angle_alpha 90",
        "_cell_angle_beta 90",
        "_cell_angle_gamma 90",
        f"_symmetry_space_group_name_H-M '{hm}'",
    ]
    if extra:
        lines.append(extra)
    if ops:
        lines += ["loop_", "_space_group_symop_operation_xyz"] + [f"'{op}'" for op in ops]
    lines += [
        "loop_",
        "_atom_site_label",
        "_atom_site_type_symbol",
        "_atom_site_fract_x",
        "_atom_site_fract_y",
        "_atom_site_fract_z",
        "_atom_site_occupancy",
        "_atom_site_U_iso_or_equiv",
        f"Si1 Si {x} {x} {x} 1.0 0.005",
    ]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


_NUM = "_symmetry_Int_Tables_number 227"
# (H-M, x, 原点 1 のループか, extra) — GSAS が正しく読む (実 GSAS で 8a を下で確かめる)
_PASSED = [
    ("F d -3 m", "0.125", False, _NUM),  # Issue の当該ケース (原点 2 座標・記号だけ)
    ("F d -3 m", "0.125", False, ""),
    ("Fd-3m", "0.125", False, ""),
    ("F d -3 m :2", "0.125", False, ""),
    ("Fd-3m", "0", True, ""),  # pymatgen 形式 (詰めた記号 + 原点 1 のループ, 番号無し)
    ("F d -3 m :1", "0", True, ""),
    ("Fd-3m:1", "0", True, _NUM),
    ("F d -3 m S", "0", True, _NUM),  # 番号があれば GSAS は番号の群で作りずらす
]
# (H-M, x, 原点 1 のループか, extra, match) — GSAS が別の構造を作る
_REFUSED = [
    ("F d -3 m :1", "0", False, "", "ループが無く"),
    ("F d -3 m :1", "0", False, _NUM, "ループが無く"),
    ("Fd-3m:2", "0.125", False, "", "P 1"),
    ("Fd-3m:1", "0", True, "", "P 1"),
    ("F d -3 m S", "0", True, "", "末尾の S"),
]


@pytest.mark.parametrize(("hm", "x", "loop", "extra"), _PASSED)
def test_gsas_check_passes_what_gsas_reads_correctly(tmp_path, hm, x, loop, extra):
    from tsumugin.autorietveld.special_positions import check_gsas_cif

    check_gsas_cif(_si_cif(tmp_path, hm, x, _SI_ORIGIN1_OPS if loop else (), extra=extra))


@pytest.mark.parametrize(("hm", "x", "loop", "extra", "match"), _REFUSED)
def test_gsas_check_refuses_what_gsas_misreads(tmp_path, hm, x, loop, extra, match):
    from tsumugin.autorietveld.special_positions import check_gsas_cif

    with pytest.raises(OriginChoiceError, match=match):
        check_gsas_cif(_si_cif(tmp_path, hm, x, _SI_ORIGIN1_OPS if loop else (), extra=extra))


def test_gsas_check_refuses_pn3_origin_1_even_with_a_loop(tmp_path):
    from tsumugin.autorietveld.special_positions import check_gsas_cif

    ops = ("x, y, z", "-x+1/2, -y+1/2, -z+1/2")  # Pn-3 の原点 1 の反転
    with pytest.raises(OriginChoiceError, match="Pn-3"):
        check_gsas_cif(_si_cif(tmp_path, "P n -3", "0", ops, extra="_symmetry_Int_Tables_number 201"))


def test_gsas_check_passes_gsas_written_fddd(tmp_path):
    from tsumugin.autorietveld.special_positions import check_gsas_cif

    check_gsas_cif(_CUCR2O4)


def test_snap_for_gsas_runs_the_check(tmp_path):
    from tsumugin.autorietveld.special_positions import snap_for_gsas

    with pytest.raises(OriginChoiceError):
        snap_for_gsas(_si_cif(tmp_path, "F d -3 m :1", "0"), tmp_path / "out", phase_name="Si")


def test_gsas_check_leaves_unreadable_cifs_to_gsas(tmp_path):
    from tsumugin.autorietveld.special_positions import check_gsas_cif

    bad = tmp_path / "bad.cif"
    bad.write_text("data_x\n_symmetry_space_group_name_H-M 'Fd-3m:2'\n", encoding="utf-8")
    check_gsas_cif(bad)  # セル定数・原子が無い — GSAS 自身のエラーに任せる


# ---------------------------------------------------------------- 実 GSAS


def _shift_to_origin_1(ops: "tuple[str, ...]", s: Fraction) -> "tuple[str, ...]":
    """原点 2 の操作 ``x' = Rx + t`` を原点 1 (原点を ``-s`` だけずらす) へ: ``t' = t + s - Rs``。"""
    out = []
    for op in ops:
        parts = op.split(",")
        rows = []
        for part in parts:
            f = lambda x, y, z: eval(part, {}, {"x": x, "y": y, "z": z})  # noqa: E731, S307
            t = Fraction(f(Fraction(0), Fraction(0), Fraction(0)))
            r = [Fraction(f(*v)) - t for v in ((1, 0, 0), (0, 1, 0), (0, 0, 1))]
            t2 = (t + s - sum(r) * s) % 1
            terms = "".join(f"{'+' if c > 0 else '-'}{a}" for c, a in zip(r, "xyz") if c)
            rows.append(terms.lstrip("+") + (f"+{t2}" if t2 else ""))
        out.append(",".join(rows))
    return tuple(out)


def _real_gsas(path: Path, tmp_path: Path):
    from GSASII import GSASIIscriptable as G2sc
    from GSASII import GSASIIspc as G2spc

    phase = G2sc.G2Project(newgpx=str(tmp_path / f"{path.stem}.gpx")).add_phase(
        str(path), phasename="x", fmthint="CIF"
    )
    general = phase.data["General"]
    cx = general["AtomPtrs"][0]
    mults = [G2spc.SytSym(a[cx:cx + 3], general["SGData"])[1] for a in phase.data["Atoms"]]
    return general["SGData"]["SpGrp"], mults


def _origin1_ops() -> "tuple[str, ...]":
    from tsumugin.autorietveld.special_positions import gsas_space_group_symops

    return _shift_to_origin_1(gsas_space_group_symops("F d -3 m"), Fraction(1, 8))


@pytest.mark.gsas
@pytest.mark.parametrize(("hm", "x", "loop", "extra"), _PASSED)
def test_real_gsas_reads_every_passed_si_as_8a(tmp_path, hm, x, loop, extra):
    """★実 GSAS-II: 検査が通す書き方はどれも群 F d -3 m・Si が 8a (多重度 8)。"""
    pytest.importorskip("GSASII")
    from tsumugin.autorietveld.special_positions import snap_for_gsas

    cif = _si_cif(tmp_path, hm, x, _origin1_ops() if loop else (), extra=extra)
    report = snap_for_gsas(cif, tmp_path / "out", phase_name="Si")
    group, mults = _real_gsas(Path(report.path), tmp_path)
    assert (group, mults) == ("F d -3 m", [8]), hm


@pytest.mark.gsas
@pytest.mark.parametrize(("hm", "x", "loop", "extra", "match"), _REFUSED)
def test_real_gsas_misreads_every_refused_si(tmp_path, hm, x, loop, extra, match):
    """★証人: 検査が止める書き方を実 GSAS-II に渡すと P 1 か 16c (別の構造) になる。"""
    pytest.importorskip("GSASII")
    cif = _si_cif(tmp_path, hm, x, _origin1_ops() if loop else (), extra=extra)
    group, mults = _real_gsas(cif, tmp_path)
    assert group == "P 1" or mults != [8], (hm, group, mults)


@pytest.mark.gsas
def test_real_gsas_reads_gsas_written_fddd(tmp_path):
    """★GSAS 自身が書き出した ``Fddd`` + ループ (番号無し) は正しく読まれ、検査も通す。"""
    pytest.importorskip("GSASII")
    from tsumugin.autorietveld.special_positions import snap_for_gsas

    report = snap_for_gsas(_CUCR2O4, tmp_path / "out", phase_name="CuCr2O4")
    group, mults = _real_gsas(Path(report.path), tmp_path)
    assert group == "F d d d" and mults[0] == 8
