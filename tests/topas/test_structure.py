"""M12 T3: CIF → TOPAS `str` ブロック (純関数)。

`autorietveld.cif_normalize.read_structure_cif` を再利用して構造を読み、`topas.inp` の
`TopasPhase` へ写像する。**TOPAS は空間群から格子を自動拘束しない** (実測: topas.inc の
`Cubic(cv)` は `a cv b = Get(a); c = Get(a);` と明示展開する) ため、結晶系ごとの拘束を
こちら側で張らないと立方晶の a/b/c が独立に精密化されて対称性が壊れる。
"""

from __future__ import annotations

import math
import re

import pytest

from .conftest import requires_real_data

from tsumugin.autorietveld.cif_normalize import Atom, Structure
from tsumugin.topas.structure import (
    BEQ_PER_UISO,
    crystal_system,
    structure_to_topas_phase,
    to_topas_element,
    to_topas_spacegroup,
)

# ---------------- 空間群表記 ----------------


@pytest.mark.parametrize(
    ("hm", "expected"),
    [
        ("P n m a", "Pnma"),
        ("F m -3 m", "Fm-3m"),
        ("I a -3 d", "Ia-3d"),
        ("P 63/m", "P63/m"),
        ("P 21/n", "P21/n"),
        ("P -1", "P-1"),
    ],
)
def test_hm_symbol_becomes_topas_spacegroup(hm, expected):
    """TOPAS は空白を除いた H-M 記号を受け付ける (Sg/ の生成ファイル名がその小文字形)。"""
    assert to_topas_spacegroup(hm, None) == expected


def test_falls_back_to_it_number_when_symbol_is_missing():
    """記号が無ければ IT 番号。TOPAS は `space_group 62` を受け付ける (Tutorial 実例あり)。"""
    assert to_topas_spacegroup("", 62) == "62"
    assert to_topas_spacegroup(None, 62) == "62"


def test_raises_when_neither_symbol_nor_number_is_available():
    """黙って P1 に落とさない — 対称性の取り違えは Rwp に現れないまま構造を壊す。"""
    with pytest.raises(ValueError):
        to_topas_spacegroup("", None)


def test_nonstandard_setting_is_preserved():
    """P21/n を標準セッティング P21/c へ勝手に正準化しない (M9 Jana 教訓と同型)。"""
    assert to_topas_spacegroup("P 21/n", 14) == "P21/n"


# ---------------- 原点の選択が 2 通りある空間群 (#293) ----------------
# TOPAS は記号だけなら原点 1、``:2`` で原点 2 と読む。``:1`` は tc.exe が異常終了する (24 群で実測)。

_FD3M_ORIGIN2_OPS = ("x, y, z", "-x, -y, -z")
_FD3M_ORIGIN1_OPS = ("x, y, z", "-x+1/4, -y+1/4, -z+1/4")


@pytest.mark.parametrize(
    ("hm", "it", "symops", "expected"),
    [
        ("F d -3 m :1", 227, (), "Fd-3m"),  # :1 は TOPAS の既定 (原点 1) — 接尾辞を落とす
        ("F d -3 m :2", 227, (), "Fd-3m:2"),
        ("F d -3 m Z", 227, (), "Fd-3m:2"),  # ICSD の原点 2
        ("F d -3 m", 227, _FD3M_ORIGIN2_OPS, "Fd-3m:2"),  # ループが原点 2 → 明示する
        ("F d -3 m", 227, _FD3M_ORIGIN1_OPS, "Fd-3m"),
        ("C c c e :1", 68, (), "Ccca"),  # TOPAS は Ccce を受け付けない (実測)
        ("C c c a :2", 68, (), "Ccca:2"),
        (None, 227, _FD3M_ORIGIN2_OPS, "227:2"),
    ],
)
def test_origin_choice_is_made_explicit_for_topas(hm, it, symops, expected):
    assert to_topas_spacegroup(hm, it, symops=symops) == expected


def test_origin_choice_without_setting_or_symops_is_refused():
    """★#293 (a): 原点 2 の座標を TOPAS が原点 1 として読み、禁制 222 が計算に出ていた — 止める。"""
    from tsumugin.errors import OriginChoiceError

    with pytest.raises(OriginChoiceError):
        to_topas_spacegroup("F d -3 m", 227, symops=())
    with pytest.raises(OriginChoiceError):
        to_topas_spacegroup("F d -3 m", 227)  # 対称操作を渡さない呼び手も同じ (既定は「無い」)


def test_phase_carries_the_explicit_origin_choice():
    """`structure_to_topas_phase` の ``space_group`` も同じ判定を通る (CIF のループから)。"""
    si = _structure(
        a=5.431, b=5.431, c=5.431, spacegroup_hm="F d -3 m", it_number=227,
        atoms=(Atom(label="Si", type_symbol="Si", x=0.125, y=0.125, z=0.125, occ=1.0, uiso=0.005),),
        symops=_FD3M_ORIGIN2_OPS,
    )
    assert structure_to_topas_phase(si, "Si").space_group == "Fd-3m:2"


# ---------------- 元素/散乱種 ----------------


@pytest.mark.parametrize(
    ("cif_symbol", "expected"), [("Pb", "Pb"), ("O", "O"), ("Pb2+", "Pb"), ("O2-", "O")]
)
def test_neutral_element_is_the_default(cif_symbol, expected):
    """既定は中性原子。**常に TOPAS の散乱表に存在する**ので不明種で落ちない。"""
    assert to_topas_element(cif_symbol) == expected


@pytest.mark.parametrize(
    ("cif_symbol", "expected"), [("Pb2+", "Pb+2"), ("O2-", "O-2"), ("Fe3+", "Fe+3"), ("Pb", "Pb")]
)
def test_ionic_scattering_reorders_the_charge(cif_symbol, expected):
    """CIF は `Pb2+`、TOPAS は `Pb+2` の順。opt-in。"""
    assert to_topas_element(cif_symbol, ionic=True) == expected


# ---------------- 結晶系 ----------------


@pytest.mark.parametrize(
    ("it_number", "expected"),
    [
        (1, "triclinic"), (2, "triclinic"),
        (3, "monoclinic"), (15, "monoclinic"),
        (16, "orthorhombic"), (62, "orthorhombic"), (74, "orthorhombic"),
        (75, "tetragonal"), (142, "tetragonal"),
        (143, "trigonal"), (167, "trigonal"),
        (168, "hexagonal"), (194, "hexagonal"),
        (195, "cubic"), (225, "cubic"), (230, "cubic"),
    ],
)
def test_crystal_system_from_it_number(it_number, expected):
    assert crystal_system(it_number) == expected


@pytest.mark.parametrize(
    ("hm", "expected"),
    [
        ("P n m a", "orthorhombic"), ("P b c m", "orthorhombic"), ("P c a 21", "orthorhombic"),
        ("P m m m", "orthorhombic"), ("P 2 2 2", "orthorhombic"),
        ("F m -3 m", "cubic"), ("I a -3 d", "cubic"), ("P 21 3", "cubic"), ("P a -3", "cubic"),
        ("R -3 c", "trigonal"), ("P 31 2 1", "trigonal"), ("P -3 m 1", "trigonal"),
        ("P 63/m", "hexagonal"), ("P 63 m c", "hexagonal"), ("P 6/m m m", "hexagonal"),
        ("P 42/m n m", "tetragonal"), ("I 4/m", "tetragonal"), ("P -4 21 c", "tetragonal"),
        ("P 21/n", "monoclinic"), ("C 2/c", "monoclinic"), ("P 21", "monoclinic"),
        ("P m", "monoclinic"),
        ("P 1", "triclinic"), ("P -1", "triclinic"),
    ],
)
def test_crystal_system_inferred_from_hm_when_it_number_is_absent(hm, expected):
    """**実 CIF は IT 番号を持たないことが多い** (docs/benchmark の PbSO4-Wyckoff.cif がそう)。

    番号が無いからと triclinic に落とすと、直方晶の 90° 角を 3 本とも解放してしまう。
    90° 近傍では角度方向の微分がほぼ 0 なのでヘッシアンが特異になり最小二乗が失敗する
    (CLAUDE.md の CaTeO3 P1 展開と同じ病理)。**緩い拘束は安全ではない**。
    """
    assert crystal_system(None, hm) == expected


def test_it_number_wins_over_the_symbol():
    assert crystal_system(62, "F m -3 m") == "orthorhombic"


def test_crystal_system_is_triclinic_when_nothing_is_known():
    assert crystal_system(None) == "triclinic"


def test_right_angles_are_never_released_in_the_triclinic_fallback():
    """系が不明でも 90°/120° ちょうどの角は解放しない (特異ヘッシアン防止の安全網)。"""
    phase = structure_to_topas_phase(
        _structure(alpha=90.0, beta=90.0, gamma=90.0, spacegroup_hm="P 1", it_number=None), "u"
    )
    assert phase.free_cell_keys == ("a", "b", "c")


def test_genuinely_oblique_angles_are_released_in_the_triclinic_fallback():
    phase = structure_to_topas_phase(
        _structure(alpha=88.0, beta=99.0, gamma=101.0, spacegroup_hm="P 1", it_number=None), "u"
    )
    assert phase.free_cell_keys == ("a", "b", "c", "al", "be", "ga")


@requires_real_data
def test_real_pbso4_cif_without_it_number_is_orthorhombic():
    """回帰: 実 CIF (IT 番号なし・H-M のみ) で角度が解放されないこと。"""
    from tsumugin.autorietveld.cif_normalize import read_structure_cif

    st = read_structure_cif("docs/benchmark/testdata/PbSO4-Wyckoff.cif")
    assert st.it_number is None  # この CIF は番号を持たない
    phase = structure_to_topas_phase(st, "PbSO4")
    assert phase.space_group == "Pnma"
    assert phase.free_cell_keys == ("a", "b", "c")


# ---------------- 構造 → TopasPhase ----------------


def _structure(**kw) -> Structure:
    base = dict(
        a=8.482, b=5.397, c=6.959, alpha=90.0, beta=90.0, gamma=90.0,
        spacegroup_hm="P n m a", it_number=62,
        atoms=(
            Atom(label="Pb", type_symbol="Pb", x=0.1879, y=0.25, z=0.1667, occ=1.0, uiso=0.019),
            Atom(label="S", type_symbol="S", x=0.4367, y=0.75, z=0.1842, occ=1.0, uiso=0.0089),
        ),
    )
    base.update(kw)
    return Structure(**base)  # type: ignore[arg-type]


def test_uiso_is_converted_to_beq():
    """TOPAS は B (beq)、CIF/GSAS は Uiso。**B = 8π²·Uiso**。"""
    phase = structure_to_topas_phase(_structure(), "PbSO4")
    assert phase.sites[0].beq.value == pytest.approx(0.019 * 8.0 * math.pi**2)
    assert BEQ_PER_UISO == pytest.approx(8.0 * math.pi**2)


def test_orthorhombic_emits_three_independent_axes():
    phase = structure_to_topas_phase(_structure(), "PbSO4")
    assert set(phase.cell) == {"a", "b", "c"}
    assert phase.free_cell_keys == ("a", "b", "c")
    assert all(not p.is_reference for p in phase.cell.values())


def test_cubic_constrains_b_and_c_to_a():
    """**これが無いと立方晶の a/b/c が独立に精密化されて対称性が壊れる**。"""
    phase = structure_to_topas_phase(
        _structure(a=5.46, b=5.46, c=5.46, spacegroup_hm="F m -3 m", it_number=225), "CaF2"
    )
    assert phase.cell["b"].expression == "Get(a)"
    assert phase.cell["c"].expression == "Get(a)"
    assert phase.free_cell_keys == ("a",)  # 解放してよいのは a のみ


def test_tetragonal_constrains_b_to_a_only():
    phase = structure_to_topas_phase(
        _structure(a=4.59, b=4.59, c=2.96, spacegroup_hm="P 42/m n m", it_number=136), "TiO2"
    )
    assert phase.cell["b"].expression == "Get(a)"
    assert "c" in phase.free_cell_keys
    assert phase.free_cell_keys == ("a", "c")


def test_hexagonal_adds_the_gamma_120_constraint():
    phase = structure_to_topas_phase(
        _structure(a=3.25, b=3.25, c=5.21, gamma=120.0, spacegroup_hm="P 63 m c", it_number=186),
        "ZnO",
    )
    assert phase.cell["b"].expression == "Get(a)"
    assert phase.cell["ga"].value == pytest.approx(120.0)
    assert "ga" not in phase.free_cell_keys  # 120° は固定
    assert phase.free_cell_keys == ("a", "c")


def test_monoclinic_frees_the_unique_angle_only():
    phase = structure_to_topas_phase(
        _structure(a=5.0, b=9.0, c=7.0, beta=99.5, spacegroup_hm="P 21/n", it_number=14), "m"
    )
    assert phase.free_cell_keys == ("a", "b", "c", "be")
    assert phase.cell["be"].value == pytest.approx(99.5)
    assert phase.cell["al"].value == pytest.approx(90.0)
    assert "al" not in phase.free_cell_keys


def test_triclinic_frees_everything():
    phase = structure_to_topas_phase(
        _structure(alpha=88.0, beta=99.0, gamma=101.0, spacegroup_hm="P -1", it_number=2), "t"
    )
    assert phase.free_cell_keys == ("a", "b", "c", "al", "be", "ga")


def test_sites_carry_labels_occupancies_and_coordinates():
    phase = structure_to_topas_phase(_structure(), "PbSO4")
    pb = phase.sites[0]
    assert (pb.label, pb.element) == ("Pb", "Pb")
    assert pb.x.value == pytest.approx(0.1879)
    assert pb.occupancy.value == pytest.approx(1.0)


def test_everything_starts_fixed():
    """構造読み込み時点では**何も解放しない**。解放は段階フラグ (T6) の責務。"""
    phase = structure_to_topas_phase(_structure(), "PbSO4")
    assert not any(p.refine for p in phase.cell.values())
    for site in phase.sites:
        assert not (site.x.refine or site.y.refine or site.z.refine)
        assert not site.beq.refine and not site.occupancy.refine


def test_phase_spec_constraint_groups_are_carried_through():
    """`PhaseSpec` の混合占有/等値宣言が TopasPhase の拘束宣言へ写る。

    ⚠ 以前は構造に Fe1/Al1/O1/D1 が無いまま通っていた (相に無いラベルを黙って受けていた)。
    今は相に無いラベルを拒否するので、宣言する原子を構造に置く。
    """
    from tsumugin.autorietveld.model import PhaseSpec

    spec = PhaseSpec(
        structure_path="x.cif",
        phase_name="garnet",
        mixed_occupancy_groups=(("Fe1", "Al1"),),
        occupancy_equiv_groups=(("O1", "D1"),),
    )
    structure = _structure(
        atoms=(
            Atom(label="Fe1", type_symbol="Fe", x=0.0, y=0.0, z=0.0, occ=0.5, uiso=0.01),
            Atom(label="Al1", type_symbol="Al", x=0.0, y=0.0, z=0.0, occ=0.5, uiso=0.01),
            Atom(label="O1", type_symbol="O", x=0.1, y=0.2, z=0.3, occ=1.0, uiso=0.01),
            Atom(label="D1", type_symbol="H", x=0.15, y=0.2, z=0.35, occ=1.0, uiso=0.02),
        )
    )
    phase = structure_to_topas_phase(structure, "garnet", spec=spec)
    assert phase.mixed_occupancy_groups == (("Fe1", "Al1"),)
    assert phase.occupancy_equiv_groups == (("O1", "D1"),)
    # 混合占有サイトは Uiso 等価も張る (GSAS の add_EquivConstr 相当)
    assert ("Fe1", "Al1") in phase.beq_equiv_groups


def test_unknown_labels_in_the_phase_spec_are_refused():
    """綴り違いの拘束は**張ったつもりで何も効かない**。以前は黙って受けていた。"""
    from tsumugin.autorietveld.model import PhaseSpec
    from tsumugin.errors import InvalidPhaseSpecError

    spec = PhaseSpec(structure_path="x.cif", phase_name="g", occupancy_equiv_groups=(("Pb", "D1"),))
    with pytest.raises(InvalidPhaseSpecError, match="D1"):
        structure_to_topas_phase(_structure(), "g", spec=spec)


def test_duplicate_labels_are_rejected():
    """同名サイトは共有 prm 名が衝突して**黙って別サイトを結合する**ので弾く。GSAS 経路と同じ
    例外 (`DuplicateAtomLabelError`) で — ② の縮退と ③ の手順書が両エンジンで同じ型を見る。"""
    from tsumugin.errors import DuplicateAtomLabelError

    struct = _structure(
        atoms=(
            Atom(label="O", type_symbol="O", x=0.1, y=0.2, z=0.3, occ=1.0, uiso=0.01),
            Atom(label="O", type_symbol="O", x=0.4, y=0.5, z=0.6, occ=1.0, uiso=0.01),
        )
    )
    with pytest.raises(DuplicateAtomLabelError, match=r"相 'x'.*\{'O': \[1, 2\]\}"):
        structure_to_topas_phase(struct, "x")
    assert issubclass(DuplicateAtomLabelError, ValueError), "従来の ValueError の捕まえ方と互換"


# ---------------- 特殊位置の精度 (#172) ----------------

#: P6₃/m の一般位置 (fluoroapatite)。CIF が対称操作を持つときと同じ経路を通す。
_P63M = (
    "x,y,z", "-y,x-y,z", "-x+y,-x,z", "-x,-y,z+1/2", "y,-x+y,z+1/2", "x-y,x,z+1/2",
    "-x,-y,-z", "y,-x+y,-z", "x-y,x,-z", "x,y,-z+1/2", "-y,x-y,-z+1/2", "-x+y,-x,-z+1/2",
)


def _hexagonal(atoms) -> Structure:
    return Structure(
        a=9.37172, b=9.37172, c=6.88587, alpha=90.0, beta=90.0, gamma=120.0,
        spacegroup_hm="P 63/m", it_number=176, atoms=atoms, symops=_P63M,
    )


def test_special_position_coordinates_are_written_at_full_precision():
    """**CIF の 6 桁 1/3 では TOPAS が 4f を一般位置と誤り、原子が 8 個増える** (#172)。

    TOPAS は多重度を座標の一致 (許容差 ~1e-8) で決めるので、``0.333333`` のままでは
    4f サイトが多重度 12 へ化ける。実 fluoroapatite で cell_mass 1008.6 → 1329.2、
    Rwp 42%。ピーク位置は正しいままなので Rwp からは原因に辿り着けない。
    """
    struct = _hexagonal(
        (Atom(label="CA1", type_symbol="Ca", x=0.333333, y=0.666667, z=0.001913,
              occ=1.0, uiso=0.006),)
    )
    site = structure_to_topas_phase(struct, "FAP").sites[0]
    assert abs(site.x.value - 1 / 3) < 1e-12
    assert abs(site.y.value - 2 / 3) < 1e-12
    assert site.z.value == pytest.approx(0.001913)  # 自由軸は動かさない


def test_general_position_coordinates_are_not_touched():
    struct = _hexagonal(
        (Atom(label="O7", type_symbol="O", x=0.33951, y=0.258126, z=0.070641,
              occ=1.0, uiso=0.0067),)
    )
    site = structure_to_topas_phase(struct, "FAP").sites[0]
    assert (site.x.value, site.y.value, site.z.value) == (0.33951, 0.258126, 0.070641)


def test_snapping_does_not_change_which_axes_are_free():
    """吸着は**判定を変えない** — 自由軸判定と同じサイト対称群から出るため。"""
    struct = _hexagonal(
        (
            Atom(label="CA1", type_symbol="Ca", x=0.333333, y=0.666667, z=0.001913,
                 occ=1.0, uiso=0.006),
            Atom(label="F4", type_symbol="F", x=0.0, y=0.0, z=0.25, occ=1.0, uiso=0.014),
            Atom(label="O7", type_symbol="O", x=0.33951, y=0.258126, z=0.070641,
                 occ=1.0, uiso=0.0067),
        )
    )
    free = {s.label: s.free_coord_axes for s in structure_to_topas_phase(struct, "FAP").sites}
    assert free == {"CA1": ("z",), "F4": (), "O7": ("x", "y", "z")}


def test_sites_record_the_axes_site_symmetry_fixes():
    """サイトは**対称で厳密に固定される軸**も運ぶ (結果の座標 esd ``0.0`` の根拠)。

    結果を組む時点では対称操作が手元に無いので、自由軸と同じく構造の読み込みで決めておく。
    4f (1/3, 2/3, z) は x/y、2a (0, 0, 1/4) は 3 軸とも、一般位置はどれも固定されない。
    """
    struct = _hexagonal(
        (
            Atom(label="CA1", type_symbol="Ca", x=0.333333, y=0.666667, z=0.001913,
                 occ=1.0, uiso=0.006),
            Atom(label="F4", type_symbol="F", x=0.0, y=0.0, z=0.25, occ=1.0, uiso=0.014),
            Atom(label="O7", type_symbol="O", x=0.33951, y=0.258126, z=0.070641,
                 occ=1.0, uiso=0.0067),
        )
    )
    fixed = {s.label: s.fixed_coord_axes for s in structure_to_topas_phase(struct, "FAP").sites}
    assert fixed == {"CA1": ("x", "y"), "F4": ("x", "y", "z"), "O7": ()}


def test_snapping_is_skipped_when_the_cif_has_no_symops():
    """対称操作が無ければ触らない (判定できないものは動かさない)。"""
    struct = Structure(
        a=9.37172, b=9.37172, c=6.88587, alpha=90.0, beta=90.0, gamma=120.0,
        spacegroup_hm="P 63/m", it_number=176, symops=(),
        atoms=(Atom(label="CA1", type_symbol="Ca", x=0.333333, y=0.666667, z=0.0,
                    occ=1.0, uiso=0.006),),
    )
    site = structure_to_topas_phase(struct, "FAP").sites[0]
    assert site.x.value == 0.333333


_SITE_LINE = re.compile(r"^\s*site\s+(\S+)\s+x\s+(\S+)\s+y\s+(\S+)\s+z\s+(\S+)", re.M)


def _rendered_coords(structure: Structure, name: str) -> "dict[str, tuple[float, ...]]":
    """**INP の字面から**座標を読み戻す (TOPAS が実際に読む値で検算するため)。"""
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram

    doc = TopasDocument(
        histograms=(TopasHistogram(data_path="d.xye", background=Param(0.0)),),
        phases=(structure_to_topas_phase(structure, name),),
    )
    return {
        m.group(1): tuple(float(m.group(i)) for i in (2, 3, 4))
        for m in _SITE_LINE.finditer(doc.render())
    }


def test_rendered_coordinates_satisfy_the_topas_site_merge_tolerance():
    """**INP に書き出された数字**がサイト対称を 1e-8 精度で満たすこと (#172 の恒久ガード)。

    吸着を実装した後でも、整形が桁を落とせば同じ欠陥が戻る。TOPAS が多重度判定に使う量
    (`site_symmetry_residual`) を**レンダリング結果から**測ることで、float の値だけでなく
    字面の精度まで含めて縛る。
    """
    from tsumugin.topas.symmetry import SITE_MERGE_TOLERANCE, site_symmetry_residual

    struct = _hexagonal(
        (
            Atom(label="CA1", type_symbol="Ca", x=0.333333, y=0.666667, z=0.001913,
                 occ=1.0, uiso=0.006),
            Atom(label="CA2", type_symbol="Ca", x=0.241976, y=0.992603, z=0.25,
                 occ=1.0, uiso=0.0046),
            Atom(label="F4", type_symbol="F", x=0.0, y=0.0, z=0.25, occ=1.0, uiso=0.014),
            Atom(label="O7", type_symbol="O", x=0.33951, y=0.258126, z=0.070641,
                 occ=1.0, uiso=0.0067),
        )
    )
    for label, position in _rendered_coords(struct, "FAP").items():
        residual = site_symmetry_residual(_P63M, position)
        assert residual < SITE_MERGE_TOLERANCE, (
            f"{label}: 残差 {residual:.3e} — TOPAS が特殊位置を一般位置へ展開する"
        )


def test_three_decimal_thirds_from_the_cif_are_snapped(tmp_path):
    """★CIF に 3 桁で書かれた 1/3 (``0.333``/``0.667``) を TOPAS 経路も特殊位置へ載せる。

    既定の許容差 1e-4 では拾えない (像のずれ 1e-3)。GSAS 経路 (`special_positions`) と同じく
    **CIF に書かれた桁数**から許容差を決める — `read_structure_cif` は float を返すので、桁数は
    `Atom.coord_error` で運ぶ。拾えないと TOPAS は多重度を 3 倍に読む (#172 と同型)。
    """
    from tsumugin.autorietveld.cif_normalize import read_structure_cif

    ops = (
        "x,y,z", "-y,x-y,z", "-x+y,-x,z", "-x,-y,z+1/2", "y,-x+y,z+1/2", "x-y,x,z+1/2",
        "-y,-x,z", "-x+y,y,z", "x,x-y,z", "y,x,z+1/2", "x-y,-y,z+1/2", "-x,-x+y,z+1/2",
    )
    cif = tmp_path / "ZnO.cif"
    cif.write_text("\n".join([
        "data_ZnO", "_cell_length_a 3.2495", "_cell_length_b 3.2495", "_cell_length_c 5.2069",
        "_cell_angle_alpha 90", "_cell_angle_beta 90", "_cell_angle_gamma 120",
        "_symmetry_space_group_name_H-M 'P 63 m c'", "_symmetry_Int_Tables_number 186",
        "loop_", "_symmetry_equiv_pos_as_xyz", *[f"'{op}'" for op in ops],
        "loop_", "_atom_site_label", "_atom_site_type_symbol", "_atom_site_fract_x",
        "_atom_site_fract_y", "_atom_site_fract_z", "_atom_site_U_iso_or_equiv",
        "Zn1 Zn 0.333 0.667 0.000 0.006",
        "O1 O 0.333 0.667 0.382(3) 0.008",
    ]) + "\n", encoding="utf-8")
    structure = read_structure_cif(cif)
    assert structure.atoms[1].coord_error == (0.5e-3, 0.5e-3, 0.5e-3)

    sites = {s.label: s for s in structure_to_topas_phase(structure, "ZnO").sites}
    for label in ("Zn1", "O1"):
        assert abs(sites[label].x.value - 1 / 3) < 1e-12, label
        assert abs(sites[label].y.value - 2 / 3) < 1e-12, label
        assert sites[label].free_coord_axes == ("z",), label
        # 軸判定も同じ許容差で: 3m の x/y は対称で値が固定される (m サイトとしか読めないと空)
        assert sites[label].fixed_coord_axes == ("x", "y"), label
    assert sites["O1"].z.value == 0.382  # 自由軸は CIF の値のまま


def test_atoms_built_in_code_keep_the_default_tolerance():
    """コードで組んだ `Atom` (桁数を知らない) は従来どおり既定の 1e-4 — 3 桁の 1/3 は動かさない。"""
    struct = _hexagonal(
        (Atom(label="CA1", type_symbol="Ca", x=0.333, y=0.667, z=0.0019, occ=1.0, uiso=0.006),)
    )
    site = structure_to_topas_phase(struct, "FAP").sites[0]
    assert (site.x.value, site.y.value) == (0.333, 0.667)


# ---------------- 結束した特殊位置 (#250) ----------------

#: 立方晶 3m のサイト対称 (Fm-3m の 32f (x,x,x) を生成する 3 回軸 [111] + 鏡映)。
_CUBIC_3M = ("x,y,z", "z,x,y", "y,z,x", "y,x,z", "x,z,y", "z,y,x")


def _cubic(atoms, symops=_CUBIC_3M) -> Structure:
    return Structure(
        a=10.2, b=10.2, c=10.2, alpha=90.0, beta=90.0, gamma=90.0,
        spacegroup_hm="F m -3 m", it_number=225, atoms=atoms, symops=symops,
    )


def test_tied_site_releases_its_lead_axis_and_records_the_ties():
    """★(x,x,x) は**主軸 x を解放対象**にし、y・z は x への結束として運ぶ (#250)。

    以前は自由軸が空 (= 座標段で一度も動かない) で、TOPAS だけが K を CIF の値に固定したまま
    占有率を精密化し、GSAS と K 量が系統的にずれた。
    """
    site = structure_to_topas_phase(
        _cubic((Atom(label="K1", type_symbol="K", x=0.3, y=0.3, z=0.3, occ=0.25, uiso=0.02),)),
        "KMnHCF",
    ).sites[0]
    assert site.free_coord_axes == ("x",)
    assert site.fixed_coord_axes == ()
    assert {(t.dependent, t.lead, t.coefficient, t.offset) for t in site.coord_ties} == {
        ("y", "x", 1.0, 0.0), ("z", "x", 1.0, 0.0),
    }
    assert site.unreleased_coord_axes == ()


def test_tie_offsets_come_from_the_snapped_coordinates():
    """定数は**吸着後**の座標から決める — 4 桁の CIF の端数を式に持ち込まない。

    ``(0.2000, 0.8001, z)`` を鏡映 ``-y,-x,z`` 上の点として吸着すると ``(0.19995, 0.80005)`` で、
    y = 1 − x の定数は**ちょうど 1**。吸着前の値で決めると 1.0001 になり、主軸を動かした瞬間に
    特殊位置から外れる。
    """
    struct = _cubic(
        (Atom(label="A", type_symbol="O", x=0.2, y=0.8001, z=0.3, occ=1.0, uiso=0.01,
              coord_error=(0.5e-4, 0.5e-4, 0.5e-4)),),
        symops=("x,y,z", "-y,-x,z"),
    )
    site = structure_to_topas_phase(struct, "P").sites[0]
    (tie,) = site.coord_ties
    assert (tie.dependent, tie.lead, tie.coefficient) == ("y", "x", -1.0)
    assert tie.offset == pytest.approx(1.0, abs=1e-12)
    assert site.y.value == pytest.approx(tie.coefficient * site.x.value + tie.offset, abs=1e-12)
    assert site.free_coord_axes == ("x", "z")


def test_a_tie_that_cannot_be_written_is_carried_as_unreleased():
    """像が 2 次元の結束は書けない — **解放できなかった軸**としてサイトに残す (警告の材料)。"""
    site = structure_to_topas_phase(
        _cubic(
            (Atom(label="A", type_symbol="O", x=0.1, y=0.3, z=0.2, occ=1.0, uiso=0.01),),
            symops=("x,y,z", "x,y,x+y-z"),
        ),
        "P",
    ).sites[0]
    assert site.free_coord_axes == ()
    assert site.coord_ties == ()
    assert site.unreleased_coord_axes == ("x", "y", "z")


def test_position_groups_refuse_members_tied_differently():
    """座標の等値を張る組は、自由軸だけでなく**結束の形も**揃っていなければならない。

    (x,-x,z) と (x,x,z) は自由軸 (x の主軸と z) が同じでも、主軸を 1 つの共有変数にすると
    従属軸が逆向きに動き、どちらかが特殊位置から外れる。定数だけ違う結束 (格子並進ぶん) は
    同じ形なので組めてよい。
    """
    from tsumugin.autorietveld.model import PhaseSpec
    from tsumugin.errors import InvalidPhaseSpecError

    ops = ("x,y,z", "-y,-x,z", "y,x,z", "-x,-y,z")
    atoms = {
        "A": Atom(label="A", type_symbol="O", x=0.2, y=-0.2, z=0.3, occ=1.0, uiso=0.01),
        "B": Atom(label="B", type_symbol="O", x=0.2, y=0.8, z=0.3, occ=1.0, uiso=0.01),
        "C": Atom(label="C", type_symbol="O", x=0.3, y=0.3, z=0.3, occ=1.0, uiso=0.01),
    }

    def build(*labels):
        return structure_to_topas_phase(
            _cubic(tuple(atoms.values()), symops=ops),
            "P",
            spec=PhaseSpec(structure_path="unused.cif", phase_name="P",
                           position_equiv_groups=(labels,)),
        )

    assert build("A", "B").position_groups == (("A", "B"),)
    with pytest.raises(InvalidPhaseSpecError, match="結束"):
        build("A", "C")


def test_builtin_si_standard_is_written_in_origin_2():
    """分解能標準 Si の参照 CIF (#293): TOPAS には ``Fd-3m:2`` を渡す (原点 2 の座標)。"""
    import tempfile
    from pathlib import Path

    from tsumugin.autorietveld.cif_normalize import read_structure_cif
    from tsumugin.autorietveld.resolution import standard_reference_cif

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "Si.cif"
        path.write_text(standard_reference_cif("Si"), encoding="utf-8")
        st = read_structure_cif(path)
    assert to_topas_spacegroup(st.spacegroup_hm, st.it_number, symops=st.symops) == "Fd-3m:2"
    assert (st.atoms[0].x, st.atoms[0].y, st.atoms[0].z) == (0.125, 0.125, 0.125)
