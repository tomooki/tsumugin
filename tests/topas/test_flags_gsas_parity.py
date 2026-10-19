"""#222: TOPAS の段フラグが GSAS (`autorietveld.engine._apply_stage`) と**同じ手順**になること。

TOPAS バックエンドは `run_auto_rietveld` と同一の入出力契約を名乗るので、同じ `RefinementStage`
はバックエンドを問わず同じ手順でなければならない。以前は次の 2 点で食い違っていた:

- ``freeze_others``: 選択配向を凍結ではなく**削除**し (精密化した係数が行き先を失う)、
  凍結範囲がゼロ点・プロファイル・サイズ/歪みを漏らし、静水圧歪みは逆に凍らせ、
  「凍結しない名前の列」(``["cell"]`` 等) を無視して常に全部凍らせていた
- **値付きフラグ**を真偽でしか読まず、``{"coords": 0}`` (最重元素だけ) が no-op 段に、
  ``{"profile": ["W"]}`` が U,V,W 全解放に、``{"size_strain": "uniaxial"}`` が等方に化けていた

方針: GSAS と同じ意味で実装できるものは実装し、できないものは `UnsupportedStageFlagError` で
**理由付きで**止める (黙って別の手順に化けさせない)。
"""

from __future__ import annotations

import ast
import inspect

import pytest

from tsumugin.autorietveld.model import RefinementStage
from tsumugin.topas.flags import (
    FREEZE_KEEP_NAMES,
    UnsupportedStageFlagError,
    apply_stage,
)
from tsumugin.topas.inp import (
    Param,
    PhaseHistogramTerms,
    TopasDocument,
    TopasHistogram,
    TopasPhase,
    TopasSite,
)

_TCHZ = (
    "TCHZ_Peak_Type(!pku0, 0.0, !pkv0, 0.0, !pkw0, 0.003, "
    "!pkz0, 0.0, !pkx0, 0.0, !pky0, 0.03)"
)
_TOF_PEAK = (
    "prm !tofw10_P 31.6 min 0.0001 max = 2 Val + 1;\n"
    "prm !tofw20_P 0.0001 min 0.0001 max = 2 Val + 1;\n"
    "peak_type pv pv_lor !tofl0_P 0.1 pv_fwhm = tofw10_P D_spacing + tofw20_P D_spacing^2;"
)
#: 精密化後に `topas.carry` が書く係数展開形 (実 tc.exe の .out から取った形と同じ並び)。
_PO_EXPANDED = (
    "PO_Spherical_Harmonics(po_P_h0, 4 load sh_Cij_prm { "
    "y00 !po_P_h0_c00 1 y20 po_P_h0_c20 -0.066 y22p po_P_h0_c22p 0.012 } )"
)


def _site(label, element, axes=("x", "y", "z")):
    return TopasSite(
        label, element, Param(0.1), Param(0.2), Param(0.3),
        occupancy=Param(1.0), beq=Param(1.0), free_coord_axes=axes,
    )


def _phase(**kw) -> TopasPhase:
    base = dict(
        phase_name="P",
        space_group="P1",
        cell={"a": Param(8.0), "b": Param(5.0), "c": Param(7.0)},
        sites=(_site("Pb1", "Pb"), _site("S1", "S"), _site("O1", "O"), _site("O2", "O")),
        free_cell_keys=("a", "b", "c"),
        free_occupancy_labels=("Pb1", "O1"),
    )
    base.update(kw)
    return TopasPhase(**base)  # type: ignore[arg-type]


def _hist(index=0, **kw) -> TopasHistogram:
    base = dict(
        data_path=f"d{index}.xye",
        preamble=(f"prm !ze{index} 0.0 min -0.5 max 0.5", f"th2_offset = ze{index};"),
        background=Param(0.0),
        background_coeffs=6,
        phase_terms={"P": PhaseHistogramTerms(peak_type=_TCHZ.replace("0,", f"{index},"))},
    )
    base.update(kw)
    return TopasHistogram(**base)  # type: ignore[arg-type]


def _doc(phase=None, hists=None) -> TopasDocument:
    return TopasDocument(histograms=tuple(hists or (_hist(),)), phases=(phase or _phase(),))


def _apply(flags: dict, doc: TopasDocument | None = None, label="S") -> TopasDocument:
    return apply_stage(doc or _doc(), RefinementStage(label=label, flags=flags))


def _peak(doc, hist=0):
    return doc.histograms[hist].phase_terms["P"].peak_type


def _extras(doc, hist=0):
    return doc.histograms[hist].phase_terms["P"].extras


def _released_sites(doc, attr):
    out = []
    for site in doc.phases[0].sites:
        param = site.x if attr == "coords" else getattr(site, attr)
        if param.refine:
            out.append(site.label)
    return out


# ================================================================ 1. 選択配向は凍結であって削除でない


def _po_doc(line=_PO_EXPANDED):
    return _doc(hists=(_hist(phase_terms={"P": PhaseHistogramTerms(
        peak_type=_TCHZ, extras=(line,))}),))


def test_freeze_others_keeps_the_refined_preferred_orientation_with_bang():
    """精密化した係数は `!` 付きで**残る** — 行を消すと補正そのものがモデルから外れる。"""
    frozen = _apply({"freeze_others": True}, _po_doc())
    assert _extras(frozen) == (
        "PO_Spherical_Harmonics(po_P_h0, 4 load sh_Cij_prm { "
        "y00 !po_P_h0_c00 1 y20 !po_P_h0_c20 -0.066 y22p !po_P_h0_c22p 0.012 } )",
    )


def test_reapplying_preferred_orientation_after_freeze_releases_the_coefficients():
    """**#218 の「同じ次数なら既存の行を保つ」規則の罠**: 凍結した行をそのまま保つと係数が
    二度と動かない。再適用で `!` を外す (``y00`` の係数は常に固定 — 規格化の基準)。"""
    frozen = _apply({"freeze_others": True}, _po_doc())
    released = _apply({"preferred_orientation": 4}, frozen)
    assert _extras(released) == (_PO_EXPANDED,)


def test_freeze_then_release_of_preferred_orientation_does_not_touch_values():
    frozen = _apply({"freeze_others": True}, _po_doc())
    assert "-0.066" in _extras(frozen)[0] and "0.012" in _extras(frozen)[0]


def test_freeze_others_drops_a_never_refined_short_preferred_orientation_line():
    """短い形 = 係数を TOPAS が 0 から自動生成する形で、`!` を付ける先が無い。

    短い形のまま凍結段に来るのは**係数が一度も持ち越されていない** (精密化値 = 出発値の 0)
    ときだけなので、行を落とすことは値の上で「0 で固定」と同じ (``y00`` だけの補正 = 1)。
    """
    frozen = _apply({"freeze_others": True}, _po_doc("PO_Spherical_Harmonics(po_P_h0, 4)"))
    assert not any("PO_Spherical" in x for x in _extras(frozen))


def test_preferred_orientation_survives_freeze_when_size_strain_is_kept():
    """GSAS の `_freeze_all` は ``Pref.Ori.`` を ``size_strain`` の名前で残す (同じ HAP の組)。"""
    kept = _apply({"freeze_others": ["size_strain"]}, _po_doc())
    assert _extras(kept) == (_PO_EXPANDED,)


# ================================================================ 2. freeze_others の範囲と名前の列


def _everything_released() -> TopasDocument:
    phase = _phase(
        mixed_occupancy_groups=(("O1", "O2"),), beq_equiv_groups=(("S1", "Pb1"),),
    )
    hists = (
        _hist(0, phase_terms={"P": PhaseHistogramTerms(peak_type=_TCHZ, extras=(_PO_EXPANDED,))}),
        _hist(1, is_tof=True, preamble=(), phase_terms={"P": PhaseHistogramTerms(
            peak_type=_TOF_PEAK)}),
    )
    doc = _doc(phase=phase, hists=hists)
    return _apply(
        {
            "background": {"coeffs": 6}, "scale": True, "cell": True, "coords": True,
            "uiso": True, "occupancy": True, "size_strain": True, "displacement": True,
            "profile": True, "profile_lorentzian": True, "profile_asymmetry": True,
            "tof_profile": True, "hydrostatic_strain": True, "absorption": True,
        },
        doc,
    )


#: 名前 → 「その名前で残るものが解放されたままか」を見る述語。GSAS の `_freeze_all` の組:
#: cell / displacement (試料変位) / profile (U,V,W,X,Y,SH/L,TOF の幅) / size_strain (Size,
#: Mustrain, Pref.Ori.) / atoms (座標・占有率・Uiso)。
_GROUPS = {
    "cell": lambda d: all(p.refine for p in d.phases[0].cell.values()),
    # TOPAS の `displacement` 段が解放するのはゼロ点 ze (flags.py の v1 方針)。
    "displacement": lambda d: d.histograms[0].preamble[0].startswith("prm ze0"),
    "profile": lambda d: (
        "!pk" not in _peak(d).replace("!pkz0", "")
        and any(line.startswith("Simple_Axial_Model(axial_h0") for line in d.histograms[0].preamble)
        and "prm tofw10_P" in _peak(d, 1)
    ),
    "size_strain": lambda d: (
        d.histograms[0].phase_terms["P"].size_lorentzian.refine
        and d.histograms[0].phase_terms["P"].strain_lorentzian.refine
        and "y20 po_P_h0_c20" in _extras(d)[0]
    ),
    "atoms": lambda d: (
        _released_sites(d, "coords") == ["Pb1", "S1", "O1", "O2"]
        and _released_sites(d, "beq") == ["Pb1", "S1", "O1", "O2"]
        and _released_sites(d, "occupancy") == ["Pb1", "O1"]
        and d.phases[0].release_occupancy_groups and d.phases[0].release_beq_groups
    ),
}


def _all_frozen(name, doc) -> bool:
    """名前 ``name`` の組が**全部凍結されているか** (半分凍結も「凍結していない」と読まない)。"""
    if name == "cell":
        return not any(p.refine for p in doc.phases[0].cell.values())
    if name == "displacement":
        return doc.histograms[0].preamble[0].startswith("prm !ze0")
    if name == "profile":
        peak = _peak(doc)
        return (
            all(f"!pk{k}0" in peak for k in "uvwxy")
            and any(line.startswith("Simple_Axial_Model(!axial_h0")
                    for line in doc.histograms[0].preamble)
            and "prm !tofw10_P" in _peak(doc, 1) and "prm !tofw20_P" in _peak(doc, 1)
        )
    if name == "size_strain":
        terms = doc.histograms[0].phase_terms["P"]
        return (
            not terms.size_lorentzian.refine and not terms.strain_lorentzian.refine
            and "y20 !po_P_h0_c20" in _extras(doc)[0]
        )
    if name == "atoms":
        phase = doc.phases[0]
        return (
            not any(s.x.refine or s.y.refine or s.z.refine or s.beq.refine
                    or s.occupancy.refine for s in phase.sites)
            and not phase.release_occupancy_groups and not phase.release_beq_groups
        )
    raise AssertionError(name)


def test_the_fixture_really_releases_every_group():
    """前提の自己検査: 凍結の検査が空振りしない (解放されていないものを「凍結された」と読まない)。"""
    doc = _everything_released()
    for name, released in _GROUPS.items():
        assert released(doc), f"{name} がフィクスチャで解放されていない"
        assert not _all_frozen(name, doc)


@pytest.mark.parametrize("name", sorted(_GROUPS))
def test_freeze_others_true_freezes_every_group(name):
    frozen = _apply({"freeze_others": True}, _everything_released())
    assert _all_frozen(name, frozen), f"{name} が凍結されていない"


@pytest.mark.parametrize("name", sorted(_GROUPS))
def test_freeze_others_keeps_exactly_the_named_group(name):
    """名前の列は GSAS と同じ語彙で、**その組だけ**を残す (以前は無視して全部凍結していた)。"""
    out = _apply({"freeze_others": [name]}, _everything_released())
    assert _GROUPS[name](out), f"{name} を残すと言ったのに凍結された"
    for other in set(_GROUPS) - {name}:
        assert _all_frozen(other, out), f"{name} だけ残すはずが {other} も残った"


def test_freeze_others_leaves_what_gsas_leaves_released():
    """GSAS の `_freeze_all` が触らないもの (背景・スケール・吸収・静水圧歪み) は凍結しない。

    ⚠ 以前の TOPAS は静水圧歪み ε を凍結していた (GSAS の HStrain は凍結されない)。
    """
    frozen = _apply({"freeze_others": True}, _everything_released())
    hist0, hist1 = frozen.histograms
    assert hist0.background.refine and hist1.background.refine
    assert hist0.phase_terms["P"].scale.refine
    assert all(p.refine for p in hist1.phase_terms["P"].cell_strain.values())
    assert all(p.refine for p in frozen.shared_params if p.name.startswith("mur_"))


@pytest.mark.parametrize("value", [["background"], ["scale"], ["scale", "background"]])
def test_always_released_names_are_accepted_as_no_ops(value):
    """② の語彙 (`mcp._recipe_spec.FREEZE_KEEP_NAMES`) は ``scale``/``background`` を含む —
    GSAS でも元から凍結しない名前なので、残すと言われても全部凍結と同じ。"""
    doc = _everything_released()
    assert _apply({"freeze_others": value}, doc) == _apply({"freeze_others": True}, doc)


@pytest.mark.parametrize(
    ("value", "needle"),
    [
        (["zero"], "zero"),            # 綴り違いを「何も残さない」と読まない
        (["zero_offset"], "zero_offset"),  # TOPAS にはゼロ点だけの段が無い (下の理由)
        ([], "空"),                    # GSAS は空列を「凍結しない」と読む — 正反対の意味
        ("cell", "cell"),              # 裸の文字列 (GSAS は「何も残さない」へ縮退する)
        ([1], "1"),
    ],
)
def test_freeze_others_rejects_values_it_cannot_honour(value, needle):
    with pytest.raises(UnsupportedStageFlagError, match=needle):
        _apply({"freeze_others": value}, _everything_released())


def test_freeze_others_false_is_not_a_freeze():
    doc = _everything_released()
    assert _apply({"freeze_others": False}, doc) == doc


def test_keep_vocabulary_matches_the_mcp_entry_minus_what_topas_refuses():
    """② が通す名前は TOPAS も読むか、理由付きで拒否する (語彙の drift を検出する)。"""
    from tsumugin.mcp._recipe_spec import FREEZE_KEEP_NAMES as MCP_NAMES

    assert FREEZE_KEEP_NAMES == MCP_NAMES - {"zero_offset"}


def test_keep_vocabulary_covers_every_group_gsas_freeze_all_tests():
    """GSAS `_freeze_all` が ``"x" not in keep`` で調べる名前を AST で拾い、TOPAS の語彙と突き合わせる。"""
    from tsumugin.autorietveld import engine

    tree = ast.parse(inspect.getsource(engine._freeze_all))
    names = {
        node.left.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Constant)
        and isinstance(node.left.value, str)
        and any(isinstance(c, ast.Name) and c.id == "keep" for c in node.comparators)
    }
    assert names == {"cell", "displacement", "profile", "size_strain", "atoms", "zero_offset"}
    assert names - {"zero_offset"} <= FREEZE_KEEP_NAMES


# ================================================================ 3. 値付きフラグ


@pytest.mark.parametrize(
    ("flag", "attr", "rank", "expected"),
    [
        ("coords", "coords", 0, ["Pb1"]),
        ("coords", "coords", 1, ["S1"]),
        ("coords", "coords", 2, ["O1", "O2"]),
        ("coords", "coords", 3, []),      # 存在しないランク = GSAS と同じく何も解放しない
        ("uiso", "beq", 0, ["Pb1"]),
        ("uiso", "beq", 2, ["O1", "O2"]),
        ("occupancy", "occupancy", 0, ["Pb1"]),
        ("occupancy", "occupancy", 1, ["O1"]),  # 候補は free_occupancy_labels (Pb1, O1) の中の順位
    ],
)
def test_element_rank_releases_only_that_element(flag, attr, rank, expected):
    """``{"coords": 0}`` = 最重元素だけ (GSAS `_element_rank_labels`)。以前は 0 が falsy で no-op。"""
    out = _apply({flag: rank})
    assert _released_sites(out, attr) == expected


def test_element_rank_reads_charged_symbols_like_gsas():
    phase = _phase(sites=(_site("Fe1", "Fe+3"), _site("O1", "O-2")))
    assert _released_sites(_apply({"coords": 0}, _doc(phase=phase)), "coords") == ["Fe1"]


def test_element_rank_candidates_respect_frozen_coords():
    """順位は**解放候補の中で**数える (GSAS は frozen_coord_labels を除いた coord_atoms で数える)。"""
    phase = _phase(frozen_coord_labels=("Pb1",))
    assert _released_sites(_apply({"coords": 0}, _doc(phase=phase)), "coords") == ["S1"]


@pytest.mark.parametrize(
    ("flag", "phase_kw"),
    [
        ("uiso", {"beq_equiv_groups": (("Pb1", "O1"),)}),
        ("occupancy", {"mixed_occupancy_groups": (("Pb1", "O2"),)}),
        ("coords", {"position_groups": (("Pb1", "O1"),)}),
    ],
)
def test_element_rank_that_splits_a_shared_group_is_refused(flag, phase_kw):
    """共有 prm の組は全員まとめてしか解放できない。ランクが組を割るなら黙って全員/0 人にしない
    (GSAS も Uiso の組の部分解放は `InvalidPhaseSpecError`)。"""
    with pytest.raises(UnsupportedStageFlagError, match="組"):
        _apply({flag: 0}, _doc(phase=_phase(**phase_kw)))


def test_element_rank_releases_a_group_that_lies_wholly_inside_the_rank():
    phase = _phase(beq_equiv_groups=(("O1", "O2"),))
    out = _apply({"uiso": 2}, _doc(phase=phase))
    assert out.phases[0].release_beq_groups
    assert _released_sites(out, "beq") == ["O1", "O2"]


def test_element_rank_that_releases_one_group_but_not_another_is_refused():
    """組の解放は相ごとに 1 つのスイッチ (`release_beq_groups`) — ランクの外の組まで一緒に
    解放してしまうので、黙って解放せずに止める。"""
    phase = _phase(
        sites=(_site("Pb1", "Pb"), _site("Pb2", "Pb"), _site("O1", "O"), _site("O2", "O")),
        beq_equiv_groups=(("Pb1", "Pb2"), ("O1", "O2")),
    )
    with pytest.raises(UnsupportedStageFlagError, match="一括"):
        _apply({"uiso": 0}, _doc(phase=phase))


def test_element_rank_leaves_a_group_wholly_outside_the_rank_frozen():
    phase = _phase(beq_equiv_groups=(("O1", "O2"),))
    out = _apply({"uiso": 0}, _doc(phase=phase))
    assert not out.phases[0].release_beq_groups


@pytest.mark.parametrize(
    ("flags", "needle"),
    [
        ({"coords": "heavy_first"}, "heavy_first"),   # GSAS は ValueError (未実装の展開宣言)
        ({"uiso": "by_element"}, "by_element"),
        ({"coords": False}, "coords"),                # GSAS は False を**全解放**と読む
        ({"occupancy": 1.5}, "occupancy"),
        ({"profile": ["Zero"]}, "Zero"),              # TOPAS のゼロ点 ze は displacement 段の担当
        ({"profile": ["SH/L"]}, "SH/L"),
        ({"profile": []}, "profile"),
        ({"profile": False}, "profile"),              # GSAS は False でも U,V,W を解放する
        ({"profile_lorentzian": ["X", "Zero"]}, "Zero"),
        ({"size_strain": "uniaxial"}, "uniaxial"),    # 異方 mustrain は未翻訳
        ({"size_strain": "generalized"}, "generalized"),
        ({"size_strain": "isotropc"}, "isotropc"),    # GSAS は語彙外を黙って等方にする
        ({"preferred_orientation": 1}, "March-Dollase"),
        ({"preferred_orientation": 3}, "偶数"),
        ({"preferred_orientation": False}, "preferred_orientation"),
        ({"tof_profile": ["sig-1"]}, "tof_profile"),
        ({"absorption": False}, "absorption"),        # GSAS は `in flags` なので False でも解放する
        ({"profile_asymmetry": False}, "profile_asymmetry"),
        ({"scale": 1}, "scale"),
        ({"cell": 0}, "cell"),
        ({"displacement": {0: ["Transparency"]}}, "Transparency"),
        ({"displacement": {3: ["Shift"]}}, "3"),
        ({"displacement": False}, "displacement"),
        ({"background": {"coeffs": 6, "type": "chebyschev-1"}}, "type"),
        ({"background": {"coeffs": 6, "by_index": {5: 3}}}, "5"),
        ({"background": False}, "background"),
    ],
)
def test_values_topas_cannot_honour_fail_loudly(flags, needle):
    """**真偽として読まない**: 値の意味を翻訳できないなら止める (別の手順に化けさせない)。"""
    with pytest.raises(UnsupportedStageFlagError, match=needle):
        _apply(flags)


def test_value_errors_and_name_errors_are_reported_together():
    with pytest.raises(UnsupportedStageFlagError) as excinfo:
        _apply({"coords": "heavy_first", "no_such_flag": True, "size_strain": "uniaxial"})
    message = str(excinfo.value)
    assert "heavy_first" in message and "no_such_flag" in message and "uniaxial" in message


@pytest.mark.parametrize(
    ("value", "released"),
    [
        (["W"], {"w"}),
        (["U", "V", "W"], {"u", "v", "w"}),
        # GSAS の X (1/cosθ) は TOPAS の y、Y (tanθ) は x — 名前が入れ替わる (instrument.py)。
        (["X"], {"y"}),
        (["Y"], {"x"}),
        (["U", "V", "W", "X", "Y"], {"u", "v", "w", "x", "y"}),
    ],
)
def test_profile_key_list_releases_only_the_listed_terms(value, released):
    out = _apply({"profile": value})
    peak = _peak(out)
    for key in "uvwxyz":
        assert (f"!pk{key}0" not in peak) == (key in released), (key, peak)


@pytest.mark.parametrize(("value", "released"), [(["X"], {"y"}), (["Y"], {"x"}), (True, {"x", "y"})])
def test_profile_lorentzian_key_list(value, released):
    peak = _peak(_apply({"profile_lorentzian": value}))
    for key in "xy":
        assert (f"!pk{key}0" not in peak) == (key in released)


def test_profile_lorentzian_false_is_a_no_op_like_gsas():
    """GSAS は ``flags.get("profile_lorentzian")`` の真偽で読む (False は解放しない)。"""
    assert _apply({"profile_lorentzian": False}) == _doc()


def test_size_strain_isotropic_string_is_the_same_as_true():
    assert _apply({"size_strain": "isotropic"}) == _apply({"size_strain": True})


def test_preferred_orientation_accepts_even_orders():
    assert any("PO_Spherical_Harmonics(po_P_h0, 6)" == x for x in _extras(
        _apply({"preferred_orientation": 6})))


def test_displacement_mapping_releases_only_the_named_histograms():
    """GSAS は ``{ヒストグラム番号: キー}`` の番号のヒストグラムだけを解放する。以前の TOPAS は全部。"""
    doc = _doc(hists=(_hist(0), _hist(1)))
    out = _apply({"displacement": {1: ["Shift"]}}, doc)
    assert out.histograms[0].preamble[0].startswith("prm !ze0")
    assert out.histograms[1].preamble[0].startswith("prm ze1")


def test_displacement_true_still_releases_every_histogram():
    doc = _doc(hists=(_hist(0), _hist(1)))
    out = _apply({"displacement": True}, doc)
    assert all(h.preamble[0].startswith(f"prm ze{i}") for i, h in enumerate(out.histograms))


def test_background_by_index_sets_per_histogram_coefficient_counts():
    doc = _doc(hists=(_hist(0), _hist(1)))
    out = _apply({"background": {"coeffs": 8, "by_index": {1: 3}}}, doc)
    assert [h.background_coeffs for h in out.histograms] == [8, 3]


def test_profile_asymmetry_reapplied_after_freeze_releases_again():
    """凍結した ``Simple_Axial_Model(!axial…)`` を「既にある」として据え置くと二度と動かない
    (選択配向と同じ罠)。"""
    released = _apply({"profile_asymmetry": True})
    frozen = _apply({"freeze_others": True}, released)
    again = _apply({"profile_asymmetry": True}, frozen)
    lines = [x for x in again.histograms[0].preamble if "Simple_Axial_Model" in x]
    assert lines == ["Simple_Axial_Model(axial_h0, 5.0)"]
