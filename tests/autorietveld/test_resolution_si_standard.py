"""組み込みの分解能標準 Si は原点 2 で書く (#293)。

以前は原点 1 の座標 (0,0,0) を設定記号なしで書いており、GSAS-II (常に原点 2) は Si を 8a でなく
16c (多重度 16) と読んでいた — ピーク位置は同じで強度だけが別の構造になる。
"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.cif_normalize import read_structure_cif
from tsumugin.autorietveld.resolution import standard_reference_cif


def test_si_standard_is_written_in_origin_2(tmp_path):
    cif = tmp_path / "Si.cif"
    cif.write_text(standard_reference_cif("Si"), encoding="utf-8")
    structure = read_structure_cif(cif)
    assert structure.spacegroup_hm.replace(" ", "") == "Fd-3m:2"
    (atom,) = structure.atoms
    assert (atom.x, atom.y, atom.z) == (0.125, 0.125, 0.125)


@pytest.mark.gsas
def test_real_gsas_reads_the_builtin_si_standard_as_8a(tmp_path):
    """★実 GSAS-II: 群 F d -3 m・Si が 8a (多重度 8)。"""
    pytest.importorskip("GSASII")
    from GSASII import GSASIIscriptable as G2sc
    from GSASII import GSASIIspc as G2spc

    cif = tmp_path / "Si.cif"
    cif.write_text(standard_reference_cif("Si"), encoding="utf-8")
    phase = G2sc.G2Project(newgpx=str(tmp_path / "si.gpx")).add_phase(
        str(cif), phasename="Si", fmthint="CIF"
    )
    general = phase.data["General"]
    cx = general["AtomPtrs"][0]
    atom = phase.data["Atoms"][0]
    assert general["SGData"]["SpGrp"] == "F d -3 m"
    assert G2spc.SytSym(atom[cx:cx + 3], general["SGData"])[1] == 8


def test_si_standard_is_snapped_with_the_origin_2_group(tmp_path):
    """':2' の Si 標準は吸着を skipped にせず、印を外した名 (GSAS の原点 2 の群) で引く。"""
    from tsumugin.autorietveld.special_positions import snap_cif_special_positions

    cif = tmp_path / "Si.cif"
    cif.write_text(standard_reference_cif("Si"), encoding="utf-8")
    asked = []

    def ops(hm):
        asked.append(hm)
        return ("x,y,z", "-x,-y,-z")

    report = snap_cif_special_positions(cif, tmp_path / "out", phase_name="Si", space_group_symops=ops)
    assert asked == ["F d -3 m"] and report.status != "skipped"
