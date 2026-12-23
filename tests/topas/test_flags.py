"""M12 T6: 段階フラグ → TOPAS 解放指示 (純関数)。

`autorietveld.engine._apply_stage` の TOPAS 版。中立な宣言的フラグを受け取り、
`TopasDocument` を「そのパラメータが解放された新しい文書」へ純粋変換する。

**未対応フラグを黙って無視しない**ことが要点 — 無視すると「段を適用したのに何も解放されて
いない」段が rwp にも reverted にも現れないまま完走する (CLAUDE.md の無言 no-op と同型)。
"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.model import RefinementStage
from tsumugin.topas.flags import SUPPORTED_FLAGS, UnsupportedStageFlagError, apply_stage
from tsumugin.topas.inp import (
    Param,
    PhaseHistogramTerms,
    TopasDocument,
    TopasHistogram,
    TopasPhase,
    TopasSite,
)


def _phase(**kw) -> TopasPhase:
    base = dict(
        phase_name="P",
        space_group="Pnma",
        cell={"a": Param(8.0), "b": Param(5.0), "c": Param(7.0)},
        sites=(
            TopasSite(
                "Pb", "Pb", Param(0.1), Param(0.25), Param(0.2),
                occupancy=Param(1.0), beq=Param(1.0), free_coord_axes=("x", "z"),
            ),
            TopasSite(
                "O", "O", Param(0.3), Param(0.4), Param(0.5),
                occupancy=Param(1.0), beq=Param(1.0), free_coord_axes=("x", "y", "z"),
            ),
        ),
        free_cell_keys=("a", "b", "c"),
    )
    base.update(kw)
    return TopasPhase(**base)  # type: ignore[arg-type]


def _hist(**kw) -> TopasHistogram:
    base = dict(
        data_path="d.xye",
        preamble=(
            "prm !ze0 0.0 min -0.5 max 0.5",
            "th2_offset = ze0;",
            "TCHZ_Peak_Type(!pku0, 0.0, !pkw0, 0.003, !pky0, 0.03)",
        ),
        background=Param(0.0),
        background_coeffs=6,
    )
    base.update(kw)
    return TopasHistogram(**base)  # type: ignore[arg-type]


def _doc(phase=None, hist=None) -> TopasDocument:
    return TopasDocument(histograms=(hist or _hist(),), phases=(phase or _phase(),))


def _apply(flags: dict, doc: TopasDocument | None = None) -> TopasDocument:
    return apply_stage(doc or _doc(), RefinementStage(label="S", flags=flags))


# ---------------- 未対応フラグ (最重要) ----------------


@pytest.mark.parametrize("flag", ["no_such_flag", "anisotropic_adp"])
def test_unsupported_flags_raise_instead_of_being_ignored(flag):
    """**黙って無視しない**。無視すると解放されていない段が完走する (無言 no-op 病理)。"""
    with pytest.raises(UnsupportedStageFlagError, match=flag):
        _apply({flag: True})


def test_error_names_the_stage_so_it_can_be_located():
    with pytest.raises(UnsupportedStageFlagError, match="S9"):
        apply_stage(_doc(), RefinementStage(label="S9", flags={"no_such_flag": True}))


# ---------------- hydrostatic_strain (#173) ----------------


def _joint_doc(phase=None) -> TopasDocument:
    """joint (2 ヒストグラム) の文書。格子は `render()` が共有 prm へ持ち上げる。"""
    return TopasDocument(
        histograms=(_hist(), _hist(data_path="n.xye", is_neutron=True)),
        phases=(phase or _phase(),),
    )


def test_hydrostatic_strain_offsets_every_histogram_but_the_first():
    """ヒストグラム間の温度差を per-xdd の格子オフセットで吸収する (GSAS の Dij 相当)。

    **先頭は 0 固定**にする — 共有セルそのものと完全に縮退するため、両方を解放すると
    最小二乗が定まらない (GSAS は SVD 減衰で吸収しているが TOPAS では明示的に潰す)。
    """
    out = _apply({"hydrostatic_strain": True}, _joint_doc())
    first = out.histograms[0].phase_terms.get("P", PhaseHistogramTerms()).cell_strain
    second = out.histograms[1].phase_terms["P"].cell_strain
    assert not first, "先頭ヒストグラムには歪みを張らない (共有セルと縮退する)"
    assert set(second) == {"a", "b", "c"}, "直方晶は 3 軸とも独立"
    assert all(p.refine for p in second.values())


def test_hydrostatic_strain_skips_dependent_axes_and_angles():
    """従属軸 (=Get(a)) と角度には張らない。

    従属軸は独立軸に追随するので二重に張ると縮退する。角度は熱膨張の等方成分ではない。
    """
    phase = _phase(
        space_group="P121",
        cell={
            "a": Param(8.0), "b": Param.reference("Get(a)"), "c": Param(7.0),
            "be": Param(93.0),
        },
        free_cell_keys=("a", "c", "be"),
    )
    out = _apply({"hydrostatic_strain": True}, _joint_doc(phase=phase))
    assert set(out.histograms[1].phase_terms["P"].cell_strain) == {"a", "c"}


def test_hydrostatic_strain_is_rejected_for_a_single_histogram():
    """単一ヒストグラムでは**格子そのものと縮退する**ので、黙って no-op にせず落とす。"""
    with pytest.raises(UnsupportedStageFlagError, match="hydrostatic_strain"):
        _apply({"hydrostatic_strain": True})


def test_hydrostatic_strain_false_re_freezes():
    released = _apply({"hydrostatic_strain": True}, _joint_doc())
    out = apply_stage(released, RefinementStage(label="S", flags={"hydrostatic_strain": False}))
    strain = out.histograms[1].phase_terms["P"].cell_strain
    assert strain and not any(p.refine for p in strain.values())


def test_supported_flag_set_matches_what_the_recipe_can_emit():
    """`build_topas_recipe` が出すフラグはすべて翻訳できること (自分で吐いて自分で落ちない)。"""
    from tsumugin.autorietveld.model import Geometry, HistogramSpec, PhaseSpec, Radiation
    from tsumugin.topas.recipe import build_topas_recipe

    hist = HistogramSpec(
        data_path="d", instrument_path="i",
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
    )
    spec = PhaseSpec(structure_path="p.cif", phase_name="P")
    emitted = {k for stage in build_topas_recipe([hist], [spec]) for k in stage.flags}
    assert emitted <= SUPPORTED_FLAGS, f"レシピが未対応フラグを出す: {emitted - SUPPORTED_FLAGS}"


# ---------------- 個々のフラグ ----------------


def test_background_sets_coefficient_count_and_releases():
    out = _apply({"background": {"coeffs": 12}})
    assert out.histograms[0].background_coeffs == 12
    assert out.histograms[0].background.refine is True


def test_scale_releases_per_phase_histogram_term():
    out = _apply({"scale": True})
    assert out.histograms[0].phase_terms["P"].scale.refine is True


def test_cell_releases_only_symmetry_free_axes():
    phase = _phase(
        cell={"a": Param(8.0), "b": Param.reference("Get(a)"), "c": Param(7.0)},
        free_cell_keys=("a", "c"),
    )
    out = _apply({"cell": True}, _doc(phase=phase))
    assert out.phases[0].cell["a"].refine is True
    assert out.phases[0].cell["c"].refine is True
    assert out.phases[0].cell["b"].is_reference  # 従属軸は解放しない


def test_cell_false_re_freezes():
    released = _apply({"cell": True})
    out = apply_stage(released, RefinementStage(label="S", flags={"cell": False}))
    assert not any(p.refine for p in out.phases[0].cell.values())


def test_skipped_phase_cell_is_left_untouched():
    """``skip_cell_phases`` の相は格子段で**触らない** (#249 の分率連動の自動凍結)。

    解放しないだけで落としもしない — 前の段で解放済みならそのまま (GSAS は ``Cell: True`` を
    立てないだけ)。他の相は通常どおり解放する。
    """
    doc = _doc(phase=_phase())
    doc = doc.with_updates(phases=(doc.phases[0], _phase(phase_name="Q")))
    stage = RefinementStage(label="S", flags={"cell": True})

    frozen = apply_stage(doc, stage, skip_cell_phases=frozenset({"Q"}))
    assert all(p.refine for p in frozen.phases[0].cell.values())
    assert not any(p.refine for p in frozen.phases[1].cell.values())

    released = apply_stage(doc, stage)
    kept = apply_stage(released, stage, skip_cell_phases=frozenset({"Q"}))
    assert all(p.refine for p in kept.phases[1].cell.values()), "解放済みの格子を落とした"


def test_coords_release_only_free_axes():
    """特殊位置を解放すると対称性が壊れる (しかも Rwp は下がりうる)。"""
    out = _apply({"coords": True})
    pb, o = out.phases[0].sites
    assert (pb.x.refine, pb.y.refine, pb.z.refine) == (True, False, True)  # y=1/4 は固定
    assert (o.x.refine, o.y.refine, o.z.refine) == (True, True, True)


def test_uiso_releases_beq():
    out = _apply({"uiso": True})
    assert all(s.beq.refine for s in out.phases[0].sites)


def test_occupancy_releases_only_declared_sites():
    """占有率はスケールと大域的に縮退するので全サイト一斉解放をしない。"""
    out = _apply({"occupancy": True}, _doc(phase=_phase(free_occupancy_labels=("O",))))
    released = {s.label for s in out.phases[0].sites if s.occupancy.refine}
    assert released == {"O"}


def test_occupancy_with_no_declaration_releases_nothing():
    out = _apply({"occupancy": True})
    assert not any(s.occupancy.refine for s in out.phases[0].sites)


def test_shared_group_prms_are_released_by_their_stage():
    phase = _phase(mixed_occupancy_groups=(("Pb", "O"),), beq_equiv_groups=(("Pb", "O"),))
    assert phase.release_occupancy_groups is False
    occ = _apply({"occupancy": True}, _doc(phase=phase))
    assert occ.phases[0].release_occupancy_groups is True
    uiso = _apply({"uiso": True}, _doc(phase=phase))
    assert uiso.phases[0].release_beq_groups is True


def test_size_strain_releases_both_terms():
    out = _apply({"size_strain": True})
    terms = out.histograms[0].phase_terms["P"]
    assert terms.size_lorentzian.refine and terms.strain_lorentzian.refine


def test_displacement_releases_the_zero_point():
    out = _apply({"displacement": {0: ["Shift"]}})
    assert any(line.startswith("prm ze0 ") for line in out.histograms[0].preamble)


def test_releasing_the_zero_point_does_not_corrupt_the_reference_expression():
    """**同じ名前が参照側にも現れる** — ``th2_offset = ze0;`` を ``= !ze0;`` にしない。

    ``!`` が意味を持つのは宣言のときだけ。行全体を置換対象にすると INP が壊れる。
    """
    hist = _hist(preamble=("prm !ze0 0.0 min -0.5 max 0.5", "th2_offset = ze0;"))
    out = _apply({"displacement": {0: ["Shift"]}}, _doc(hist=hist))
    assert out.histograms[0].preamble == (
        "prm ze0 0.0 min -0.5 max 0.5",
        "th2_offset = ze0;",
    )


def test_the_zero_point_box_survives_release_and_freeze():
    """束縛は解放/凍結で消えない (箱が消えるとゼロ点が暴走する)。"""
    hist = _hist(preamble=("prm !ze0 0.0 min -0.5 max 0.5", "th2_offset = ze0;"))
    released = _apply({"displacement": {0: ["Shift"]}}, _doc(hist=hist))
    frozen = apply_stage(released, RefinementStage(label="S", flags={"freeze_others": True}))
    for doc in (released, frozen):
        assert any("min -0.5 max 0.5" in line for line in doc.histograms[0].preamble)


@pytest.mark.parametrize(
    ("flag", "released"), [("profile", ("pku", "pkw")), ("profile_lorentzian", ("pky",))]
)
def test_profile_flags_unfreeze_the_named_tchz_terms(flag, released):
    hist = _hist(
        phase_terms={
            "P": PhaseHistogramTerms(
                peak_type="TCHZ_Peak_Type(!pku0, 0.0, !pkw0, 0.003, !pkx0, 0.0, !pky0, 0.03)"
            )
        }
    )
    out = _apply({flag: True}, _doc(hist=hist))
    line = out.histograms[0].phase_terms["P"].peak_type
    for marker in released:
        assert f"!{marker}" not in line, f"{marker} が解放されていない"


def test_profile_asymmetry_is_added_once():
    once = _apply({"profile_asymmetry": True})
    twice = _apply({"profile_asymmetry": True}, once)
    assert sum("Simple_Axial_Model" in x for x in twice.histograms[0].preamble) == 1


def test_phase_fraction_sum_fails_with_a_reason_instead_of_being_accepted():
    """**受理して no-op にしない**。③ から見て「拘束を掛けた」ことになってしまう。

    TOPAS では相ごとの ``scale`` が相分率そのもので、``MVW`` が重量分率を正規化して返すため
    和=1 の拘束は存在しない (GSAS は per-histogram の HAP Scale を別々に持つので要る)。
    以前は黙って受理していたので、相分率の段が丸ごと空振りしていた。
    """
    with pytest.raises(UnsupportedStageFlagError, match="phase_fraction_sum") as excinfo:
        _apply({"phase_fraction_sum": True})
    assert "scale" in str(excinfo.value), "代わりに何を使えばよいかが書かれていない"


def test_freeze_others_drops_accumulated_releases():
    released = _apply({"cell": True, "coords": True, "uiso": True})
    frozen = apply_stage(released, RefinementStage(label="S", flags={"freeze_others": True}))
    assert not any(p.refine for p in frozen.phases[0].cell.values())
    assert not any(s.x.refine or s.beq.refine for s in frozen.phases[0].sites)


# ---------------- 純関数性 ----------------


def test_apply_stage_does_not_mutate_the_input_document():
    doc = _doc()
    before = doc.render()
    _apply({"cell": True, "coords": True, "uiso": True}, doc)
    assert doc.render() == before


def test_releases_accumulate_across_stages():
    """段は既定で累積 (解放を落とすのは freeze_others だけ)。"""
    doc = _apply({"cell": True})
    doc = apply_stage(doc, RefinementStage(label="S2", flags={"uiso": True}))
    assert doc.phases[0].cell["a"].refine is True
    assert all(s.beq.refine for s in doc.phases[0].sites)


# ---------------- 選択配向 / 吸収 (#173) ----------------


def _extras(doc, phase="P", hist=0):
    return doc.histograms[hist].phase_terms[phase].extras


def test_preferred_orientation_uses_spherical_harmonics():
    """GSAS の ``Pref.Ori.`` (次数付き) は TOPAS の ``PO_Spherical_Harmonics`` に対応する。

    March-Dollase (``PO``) は**hkl 方向を引数に要求する**が、中立フラグはその情報を運ばない。
    方向を勝手に決めると「別のモデルを黙って当てはめた」ことになるので球面調和を使う。
    """
    out = _apply({"preferred_orientation": 4})
    assert any("PO_Spherical_Harmonics" in x and " 4)" in x for x in _extras(out))


def test_preferred_orientation_true_defaults_to_order_four():
    assert any(" 4)" in x for x in _extras(_apply({"preferred_orientation": True})))


def test_preferred_orientation_names_are_unique_per_phase_and_histogram():
    """**TOPAS のパラメータ名は大域** — 相ごと/ヒストグラムごとに別の配向分布を持てること。"""
    doc = TopasDocument(
        histograms=(_hist(), _hist()),
        phases=(_phase(), _phase(phase_name="Q")),
    )
    out = _apply({"preferred_orientation": 4}, doc)
    names = [
        x.split("(")[1].split(",")[0]
        for h in out.histograms
        for terms in h.phase_terms.values()
        for x in terms.extras
        if "PO_Spherical" in x
    ]
    assert len(names) == 4 and len(set(names)) == 4


def test_preferred_orientation_is_added_once():
    once = _apply({"preferred_orientation": 4})
    twice = _apply({"preferred_orientation": 4}, once)
    assert sum("PO_Spherical" in x for x in _extras(twice)) == 1


def test_absorption_is_a_shared_cylindrical_correction():
    """吸収は**試料**の性質なので、多相でも 1 つの µR を共有する。

    TOPAS の ``scale_pks`` は ``str`` ブロックにしか書けないため各相へ行を出すが、
    値は共有 ``prm`` を参照させる (相ごとに別の µR を持つと物理的に誤り)。

    **マクロではなくその展開形**を書く: ``Cylindrical_I_Correction(=mur_h0;)`` は
    ``Error loading sstring_in`` で異常終了する (実測)。マクロは自分で ``prm`` を宣言する
    形しか通らないので、共有したい場合は展開形を書くしかない。
    """
    doc = TopasDocument(histograms=(_hist(),), phases=(_phase(), _phase(phase_name="Q")))
    out = _apply({"absorption": True}, doc)
    lines = [x for terms in out.histograms[0].phase_terms.values() for x in terms.extras]
    assert len(lines) == 2
    assert all(x.startswith("scale_pks = AL_Cyl_Corr(mur_h0)") for x in lines)
    assert all("Cylindrical_I_Correction" not in x for x in lines)
    assert any(p.name == "mur_h0" and p.refine for p in out.shared_params)


def test_absorption_is_refused_for_bragg_brentano():
    """反射光学系に円筒吸収を当てない — **黙って別のモデルを適用しない**。"""
    hist = _hist(is_bragg_brentano=True)
    with pytest.raises(UnsupportedStageFlagError, match="absorption"):
        _apply({"absorption": True}, _doc(hist=hist))


# ---------------- TOF プロファイル (#173 の 3/4, #174) ----------------


def _tof_terms():
    return PhaseHistogramTerms(
        peak_type=(
            "prm !tofw10_P 31.6 min 0.0001 max = 2 Val + 1;\n"
            "prm !tofw20_P 0.0001 min 0.0001 max = 2 Val + 1;\n"
            "peak_type pv pv_lor !tofl0_P 0.1 "
            "pv_fwhm = tofw10_P D_spacing + tofw20_P D_spacing^2;"
        )
    )


def test_tof_profile_releases_the_d_dependent_widths():
    """GSAS の ``sig-1``/``sig-2`` に相当する d 依存幅を解放する。

    TOF の装置プロファイルは較正済みなので**既定レシピには載せない** (GSAS 経路 T4 と同じ
    教訓)。近似的な instprm を実測へ寄せたいときの opt-in 段。
    """
    hist = _hist(is_tof=True, phase_terms={"P": _tof_terms()})
    out = _apply({"tof_profile": True}, _doc(hist=hist))
    line = out.histograms[0].phase_terms["P"].peak_type
    assert "prm tofw10_P" in line and "prm tofw20_P" in line
    assert "!tofl0_P" in line  # ローレンツ成分は別扱い (解放しない)


def test_tof_profile_leaves_cw_histograms_alone():
    """CW ヒストグラムに TOF の解放を当てない (混在 joint でありうる)。"""
    out = _apply({"tof_profile": True})
    assert out.histograms[0].phase_terms == _doc().histograms[0].phase_terms


def test_freeze_others_refreezes_the_tof_widths():
    hist = _hist(is_tof=True, phase_terms={"P": _tof_terms()})
    released = _apply({"tof_profile": True}, _doc(hist=hist))
    frozen = apply_stage(released, RefinementStage(label="S", flags={"freeze_others": True}))
    assert "prm !tofw10_P" in frozen.histograms[0].phase_terms["P"].peak_type


# ---------------- size/歪みは角度分散のモデル (#179) ----------------


def _tof_hist(**kw) -> TopasHistogram:
    base = dict(data_path="t.xye", is_tof=True, background=Param(0.0), background_coeffs=6)
    base.update(kw)
    return TopasHistogram(**base)  # type: ignore[arg-type]


def test_size_strain_is_not_applied_to_tof_histograms():
    """``CS_L``/``Strain_L`` は **Lam と Th を使う角度分散のマクロ**で、TOF には無い。

    実 tc.exe は ``Negative FWHM encountered`` を出して**異常終了する** (実測: TOF を 1 本
    含めるだけで落ち、X 線だけなら完走する)。TOF で同じ物理を担うのは幅の d/d² 項
    (``tof_profile``) であって、size/歪みを「当てられないから黙って飛ばす」のではなく
    **モデルが違う**。
    """
    doc = TopasDocument(histograms=(_hist(), _tof_hist()), phases=(_phase(),))
    out = _apply({"size_strain": True}, doc)
    assert out.histograms[0].phase_terms["P"].size_lorentzian.refine is True
    tof_terms = out.histograms[1].phase_terms.get("P", PhaseHistogramTerms())
    assert tof_terms.size_lorentzian is None and tof_terms.strain_lorentzian is None


def test_size_strain_on_an_all_tof_document_fails_loudly():
    """全部 TOF なら**張れる先が無い** — 黙って no-op にせず落とす。"""
    doc = TopasDocument(histograms=(_tof_hist(),), phases=(_phase(),))
    with pytest.raises(UnsupportedStageFlagError, match="size_strain"):
        _apply({"size_strain": True}, doc)


def test_unsupported_and_inapplicable_flags_are_reported_together():
    """1 回でまとめて報告する — 別々に投げると 1 つ直すたびに実データを回し直すことになる。"""
    with pytest.raises(UnsupportedStageFlagError) as excinfo:
        _apply({"phase_fraction_sum": True, "no_such_flag": True})
    message = str(excinfo.value)
    assert "phase_fraction_sum" in message and "no_such_flag" in message


# ---------------- 値を持ち越すための名前 (#218) ----------------


def test_profile_asymmetry_is_named_per_histogram():
    """無名の ``@`` は次段へ値を持ち越せない。名前はヒストグラムごとに一意。"""
    doc = TopasDocument(histograms=(_hist(), _hist()), phases=(_phase(),))
    out = _apply({"profile_asymmetry": True}, doc)
    assert "Simple_Axial_Model(axial_h0, 5.0)" in out.histograms[0].preamble
    assert "Simple_Axial_Model(axial_h1, 5.0)" in out.histograms[1].preamble


def test_size_strain_terms_are_named_per_phase_and_histogram():
    doc = TopasDocument(histograms=(_hist(), _hist()), phases=(_phase(), _phase(phase_name="Q")))
    out = _apply({"size_strain": True}, doc)
    names = {
        (t.size_lorentzian.name, t.strain_lorentzian.name)
        for h in out.histograms
        for t in h.phase_terms.values()
    }
    assert ("csl_P_h0", "strl_P_h0") in names and ("csl_Q_h1", "strl_Q_h1") in names
    assert len(names) == 4


def test_reapplying_preferred_orientation_keeps_the_refined_block():
    """精密化後の係数展開形 (`topas.carry`) を同じ次数の再適用で短い形に戻さない。"""
    expanded = (
        "PO_Spherical_Harmonics(po_P_h0, 4 load sh_Cij_prm { "
        "y00 !po_P_h0_c00 1.0 y20 po_P_h0_c20 -0.066 } )"
    )
    doc = _doc(hist=_hist(phase_terms={"P": PhaseHistogramTerms(extras=(expanded,))}))
    assert _extras(_apply({"preferred_orientation": 4}, doc)) == (expanded,)
    # 次数を変えたら新しい形で張り直す (係数の集合が変わる)。
    assert _extras(_apply({"preferred_orientation": 6}, doc)) == (
        "PO_Spherical_Harmonics(po_P_h0, 6)",
    )


def test_releasing_a_cubic_block_keeps_the_origin_coefficient_fixed():
    """立方晶の 0 次は ``k00`` (実 tc.exe の .out)。解放するとスケールと縮退するので ``!`` のまま。"""
    frozen = (
        "PO_Spherical_Harmonics(po_P_h0, 6 load sh_Cij_prm { "
        "k00 !po_P_h0_c00 1.00000 k41 !po_P_h0_c41 -0.10307 k61 !po_P_h0_c61 -0.98243 } )"
    )
    doc = _doc(hist=_hist(phase_terms={"P": PhaseHistogramTerms(extras=(frozen,))}))
    assert _extras(_apply({"preferred_orientation": 6}, doc)) == (
        "PO_Spherical_Harmonics(po_P_h0, 6 load sh_Cij_prm { "
        "k00 !po_P_h0_c00 1.00000 k41 po_P_h0_c41 -0.10307 k61 po_P_h0_c61 -0.98243 } )",
    )


def test_seeding_a_fixed_cubic_orientation_uses_the_cubic_origin():
    """固定の立方晶の選択配向は ``k00`` を基準に書く — ``y00`` と ``k41`` を混ぜると実 tc.exe が異常終了する。"""
    from tsumugin.topas.flags import seed_fixed_values
    from tsumugin.topas.inp import TopasPhase

    phase = TopasPhase(phase_name="P", space_group="Fm-3m", cell={},
                       fixed_preferred_orientation=(6, (("k41", -0.1), ("k61", 0.5))))
    (seeded,) = seed_fixed_values([_hist()], [phase])
    assert seeded.phase_terms["P"].extras == (
        "PO_Spherical_Harmonics(po_P_h0, 6 load sh_Cij_prm { "
        "k00 !po_P_h0_c00 1 k41 !po_P_h0_c41 -0.1 k61 !po_P_h0_c61 0.5 } )",
    )


def test_seeding_a_fixed_orientation_without_coefficients_writes_no_line():
    """係数が無い (立方晶の 2 次 = ``k00`` だけ) なら補正は恒等的に 1 — 行を張らない。

    基準の項名は係数の系統からしか決まらず、``y00`` だけの行は立方晶で実 tc.exe が異常終了する。
    """
    from tsumugin.topas.flags import seed_fixed_values
    from tsumugin.topas.inp import TopasPhase

    phase = TopasPhase(phase_name="P", space_group="Fm-3m", cell={},
                       fixed_preferred_orientation=(2, ()))
    (seeded,) = seed_fixed_values([_hist()], [phase])
    assert "P" not in seeded.phase_terms or not any(
        "PO_Spherical_Harmonics" in line for line in seeded.phase_terms["P"].extras
    )


def test_po_line_key_reads_both_the_short_and_the_refined_form():
    """再適用の判定と持ち越しの置換が同じ読み方をする (次数 4 と 40 を取り違えない)。"""
    from tsumugin.topas.flags import po_line_key

    assert po_line_key("PO_Spherical_Harmonics(po_P_h0, 4)") == ("po_P_h0", 4)
    assert po_line_key(
        "PO_Spherical_Harmonics(po_P_h0, 4 load sh_Cij_prm { y00 !po_P_h0_c00 1.0 } )"
    ) == ("po_P_h0", 4)
    assert po_line_key("PO_Spherical_Harmonics(po_P_h0, 40)") == ("po_P_h0", 40)
    assert po_line_key("scale_pks = AL_Cyl_Corr(mur_h0) Cos(Th)^2;") is None


def test_coords_release_the_lead_of_a_tied_site_and_leave_its_dependents_as_equations():
    """★(x,x,x): 座標段は主軸 x だけを解放し、y・z は主軸の式のまま (#250)。

    以前は自由軸が空で、座標段を通っても (x,x,x) は CIF の値から一度も動かなかった。
    """
    from tsumugin.site_symmetry import CoordTie

    site = TopasSite(
        "K1", "K", Param(0.3), Param(0.3), Param(0.3), free_coord_axes=("x",),
        coord_ties=(CoordTie("y", "x", 1.0, 0.0), CoordTie("z", "x", 1.0, 0.0)),
    )
    doc = _doc(phase=_phase(sites=(site,)))
    out = apply_stage(doc, RefinementStage(label="S", flags={"coords": True}))
    (released,) = out.phases[0].sites
    assert (released.x.refine, released.y.refine, released.z.refine) == (True, False, False)
    assert " x P_K1_x 0.3 y =P_K1_x; z =P_K1_x; " in out.render()


# ---------------- ヒストグラム別の profile 指定 ----------------


def _tchz_doc(n: int = 2) -> TopasDocument:
    def hist(i: int) -> TopasHistogram:
        line = f"TCHZ_Peak_Type(!pku{i}, 0.0, !pkv{i}, 0.0, !pkw{i}, 0.003, !pkx{i}, 0.0, !pky{i}, 0.03)"
        return _hist(preamble=(), phase_terms={"P": PhaseHistogramTerms(peak_type=line)})

    return TopasDocument(histograms=tuple(hist(i) for i in range(n)), phases=(_phase(),))


def test_profile_mapping_releases_each_histogram_separately():
    """joint では放射源で始める項が違う (X 線は W だけ・中性子は U,V,W)。"""
    doc = _apply({"profile": {0: ["W"], 1: ["U", "V", "W"]}}, _tchz_doc())
    first, second = (h.phase_terms["P"].peak_type for h in doc.histograms)
    assert "!pku0" in first and "!pkv0" in first and "(!pku0" in first and " pkw0" in first
    assert "(pku1" in second and " pkv1" in second and " pkw1" in second and "!pky1" in second


def test_profile_mapping_leaves_unlisted_histograms_alone():
    doc = _apply({"profile": {1: ["W"]}}, _tchz_doc())
    assert "!pkw0" in doc.histograms[0].phase_terms["P"].peak_type
    assert "!pkw1" not in doc.histograms[1].phase_terms["P"].peak_type


@pytest.mark.parametrize("value", [{}, {2: ["W"]}, {0: []}, {0: ["Zero"]}, {"0": ["W"]}])
def test_profile_mapping_that_cannot_be_read_is_refused(value):
    from tsumugin.topas.flags import check_stage_flags

    with pytest.raises(UnsupportedStageFlagError):
        check_stage_flags(RefinementStage(label="S", flags={"profile": value}), 2)


# ---------------- サイズ/歪みと TCHZ を同時に解放しない ----------------


def _peak(doc, i=0) -> str:
    return doc.histograms[i].phase_terms["P"].peak_type


def test_size_strain_freezes_the_tchz_terms_of_the_same_histogram():
    """``CS_L`` は y/cosθ、``Strain_L`` は x·tanθ と同じ式 — 両方の解放は値を決めない。"""
    released = _apply({"profile": True, "profile_lorentzian": True}, _tchz_doc(1))
    assert "!pk" not in _peak(released).replace("!pkz", "")
    out = _apply({"size_strain": True}, released)
    for key in "uvwxy":
        assert f"!pk{key}0" in _peak(out)
    terms = out.histograms[0].phase_terms["P"]
    assert terms.size_lorentzian.refine and terms.strain_lorentzian.refine


def test_measured_resolution_is_never_released():
    doc = _tchz_doc(1)
    doc = doc.with_updates(histograms=(doc.histograms[0].with_updates(fixed_profile=True),))
    out = _apply({"profile": True, "profile_lorentzian": True}, doc)
    assert _peak(out) == _peak(doc)


def test_size_strain_goes_only_where_the_resolution_is_measured():
    doc = _tchz_doc(2)
    first, second = doc.histograms
    doc = doc.with_updates(histograms=(first, second.with_updates(fixed_profile=True)))
    out = _apply({"size_strain": True}, _apply({"profile": True}, doc))
    assert out.histograms[0].phase_terms["P"].size_lorentzian is None
    assert "!pkw0" not in _peak(out, 0), "広がりを TCHZ が担うヒストグラムを凍結した"
    assert out.histograms[1].phase_terms["P"].size_lorentzian.refine


# ---------------- 共有 ADP ----------------


def test_shared_uiso_uses_one_parameter_for_every_atom():
    out = _apply({"uiso": "shared"})
    text = out.with_updates(results_path="r.txt").render()
    assert text.count("prm P_beq_all ") == 1
    assert text.count("beq =P_beq_all;") == 2
    assert text.count('"beq\\tP\\t') == 2, "精密化した共有 ADP の出版値が欠けた"


def test_individual_uiso_starts_from_the_shared_value():
    """配らないと CIF の値から始まり、共有段の結果が黙って捨てられる。"""
    pooled = _apply({"uiso": "shared"}).with_updates(
        carried_values={"P_beq_all": 2.5, "P_Pb_beq": 9.0, "P_a": 8.1}
    )
    out = _apply({"uiso": True}, pooled)
    assert [s.beq.value for s in out.phases[0].sites] == [2.5, 2.5]
    assert all(s.beq.refine for s in out.phases[0].sites)
    assert dict(out.carried_values) == {"P_a": 8.1}
    assert out.with_updates(results_path="r.txt").render_with_report()[1] == ()


def test_shared_uiso_respects_frozen_atoms_and_absorbs_equal_groups():
    phase = _phase(beq_release_labels=("O",))
    out = _apply({"uiso": "shared"}, _doc(phase=phase))
    assert out.phases[0].beq_pool == ("O",)
    grouped = _apply({"uiso": "shared"}, _doc(phase=_phase(beq_equiv_groups=(("Pb", "O"),))))
    text = grouped.with_updates(results_path="r.txt").render()
    assert "P_beq_g0" not in text and "prm P_beq_all " in text
    back = _apply({"uiso": True}, grouped.with_updates(carried_values={"P_beq_all": 3.0}))
    assert "prm P_beq_g0 3.0" in back.with_updates(results_path="r.txt").render()


def test_shared_uiso_with_every_atom_frozen_releases_nothing():
    phase = _phase(beq_release_labels=())
    assert _apply({"uiso": "shared"}, _doc(phase=phase)).phases[0].beq_pool == ()


@pytest.mark.parametrize("flag", ["coords", "occupancy"])
def test_shared_is_only_a_uiso_value(flag):
    from tsumugin.topas.flags import check_stage_flags

    with pytest.raises(UnsupportedStageFlagError):
        check_stage_flags(RefinementStage(label="S", flags={flag: "shared"}), 1)


# ---------------- 重い元素の座標から先に (R27) ----------------


def _released_axes(doc) -> "dict[str, str]":
    return {
        s.label: "".join(a for a in "xyz" if getattr(s, a).refine)
        for p in doc.phases for s in p.sites
    }


def _site(label, element, axes=("x", "y", "z")):
    return TopasSite(label, element, Param(0.1), Param(0.2), Param(0.3), free_coord_axes=axes)


def test_heavy_coords_release_only_atoms_with_at_least_half_the_largest_z():
    """Ca (20)・P (15) は先、F (9)・O (8) は後。境界は Z_max/2 ちょうどを含む。"""
    phase = _phase(sites=tuple(
        _site(x, x) for x in ("Ca", "P", "Ne", "F", "O")
    ))
    out = _apply({"coords": "heavy"}, _doc(phase=phase))
    assert _released_axes(out) == {"Ca": "xyz", "P": "xyz", "Ne": "xyz", "F": "", "O": ""}
    assert _released_axes(_apply({"coords": True}, out))["O"] == "xyz"


def test_heaviest_atom_counts_even_when_symmetry_fixes_it():
    """自由軸の無い Pb を基準から外すと S や O が「重い元素」に化ける。"""
    phase = _phase(sites=(_site("Pb", "Pb", ()), _site("S", "S"), _site("O", "O")))
    out = _apply({"coords": "heavy"}, _doc(phase=phase))
    assert set(_released_axes(out).values()) == {""}


def test_heavy_coords_respect_frozen_atoms_and_keep_shared_positions_together():
    phase = _phase(
        sites=(_site("Fe", "Fe"), _site("Al", "Al"), _site("Mn", "Mn"), _site("O", "O")),
        frozen_coord_labels=("Mn",), position_groups=(("Fe", "O"),),
    )
    out = _apply({"coords": "heavy"}, _doc(phase=phase))
    released = {k for k, v in _released_axes(out).items() if v}
    assert released == {"Fe", "Al", "O"}, "共有位置の相手を置き去りにした、または凍結を無視した"


@pytest.mark.parametrize("flag", ["uiso", "occupancy"])
def test_heavy_is_only_a_coords_value(flag):
    from tsumugin.topas.flags import check_stage_flags

    with pytest.raises(UnsupportedStageFlagError):
        check_stage_flags(RefinementStage(label="S", flags={flag: "heavy"}), 1)


@pytest.mark.parametrize(
    "sites, kept",
    [
        ((_site("Pb", "Pb"), _site("O", "O")), True),
        ((_site("Pb", "Pb", ()), _site("O", "O")), False),  # 重い原子に自由軸が無い
        ((_site("Si", "Si"), _site("O", "O")), False),  # 全員が重い側 = 次の段と同じ
    ],
)
def test_heavy_stage_is_dropped_when_it_cannot_split_the_atoms(sites, kept):
    """残すと何も変えない段が「重い元素を先に解いた」という顔で段列に残る。"""
    from tsumugin.topas.flags import drop_redundant_heavy_coords

    stages = (
        RefinementStage("a", {"coords": "heavy"}), RefinementStage("b", {"coords": True}),
    )
    out = drop_redundant_heavy_coords(stages, (_phase(sites=sites),))
    assert [s.label for s in out] == (["a", "b"] if kept else ["b"])


def test_heavy_stage_is_kept_when_nothing_later_releases_the_coordinates():
    from tsumugin.topas.flags import drop_redundant_heavy_coords

    phase = _phase(sites=(_site("Si", "Si"), _site("O", "O")))
    alone = (RefinementStage("a", {"coords": "heavy"}),)
    assert drop_redundant_heavy_coords(alone, (phase,)) == alone
    mixed = (
        RefinementStage("a", {"coords": "heavy", "scale": True}),
        RefinementStage("b", {"coords": True}),
    )
    assert drop_redundant_heavy_coords(mixed, (phase,)) == mixed, "他の解放まで捨てた"
