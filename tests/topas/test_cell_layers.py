"""電池セルの層補正 → TOPAS INP (設計 T3/T4 の純関数部分; tc.exe を起動しない)。

実 tc.exe での一致 (展開形 ↔ numpy 参照実装・合成データの証人) は `test_cell_layers_tc.py`。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from tsumugin.autorietveld.cell_layers import CellLayer, CellLayerStack
from tsumugin.autorietveld.model import Geometry, HistogramSpec, PhaseSpec, Radiation, RefinementStage
from tsumugin.errors import TopasInputError, UnsupportedHistogramSpecError
from tsumugin.topas.cell_layers import (
    apply_cell_layers,
    cell_displacement_name,
    cell_displacement_reference_warnings,
    cell_displacements_from_records,
    check_cell_layer_specs,
    check_cell_layer_stages,
)
from tsumugin.topas.flags import UnsupportedStageFlagError, apply_stage, check_stage_flags
from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase, TopasSite

pytest.importorskip("periodictable")


def _cubic(name: str, a: float) -> TopasPhase:
    return TopasPhase(
        phase_name=name, space_group="Fm-3m",
        cell={"a": Param(a, name=f"{name}_a"), "b": Param.reference("Get(a)"), "c": Param.reference("Get(a)")},
        sites=(TopasSite(name, name, Param(0.0), Param(0.0), Param(0.0)),),
        site_multiplicity={name: 4.0},
    )


def _stack(**kw) -> CellLayerStack:
    base = dict(
        layers=(
            CellLayer("Cu", 0.010, phases=("Cu",)),
            CellLayer("anode", 0.046, mu_cm=1.3),
            CellLayer("NMC", 0.139, phases=("N",), mu_cm=80.0),
            CellLayer("Al", 0.015, phases=("Al",)),
        ),
        radius_mm=280.0,
    )
    base.update(kw)
    return CellLayerStack(**base)  # type: ignore[arg-type]


def _spec(stack=None, geometry=Geometry.DEBYE_SCHERRER, **kw) -> HistogramSpec:
    return HistogramSpec(
        data_path="d.xye", instrument_path="i.instprm", radiation=kw.pop("radiation", Radiation.XRAY_LAB),
        geometry=geometry, data_format="XYE", cell_layers=stack if stack is not None else _stack(), **kw,
    )


def _doc(tmp_path: Path, two_theta_max: float = 45.0) -> TopasDocument:
    x = np.linspace(8.0, two_theta_max, 50)
    (tmp_path / "hist0.xye").write_text("\n".join(f"{v} 1 1" for v in x), encoding="ascii")
    return TopasDocument(
        histograms=(TopasHistogram(data_path="hist0.xye", background=Param(0.0)),),
        phases=(_cubic("Cu", 3.615), _cubic("N", 4.2), _cubic("Al", 4.0495)),
        results_path="results.txt",
    )


def _apply(tmp_path, spec=None, **kw):
    return apply_cell_layers(_doc(tmp_path, **kw), [spec or _spec()], [0.7093], tmp_path)


# ---------------------------------------------------------------- INP への写像


def test_declarations_name_every_layer_and_derive_positions_from_thickness(tmp_path):
    doc, report = _apply(tmp_path)
    text = doc.render()
    assert "prm !cl_h0_t_Cu 0.01" in text and "prm !cl_h0_t_NMC 0.139" in text
    assert "prm !cl_h0_mu_NMC 80.0" in text  # 直接指定はそのまま
    # s₀ は固定で宣言する (解放は cell_displacement 段)。精密化は出発値 ±2 mm と箱の共通部分 (#295)。
    assert "prm !cl_h0_sd 0.0 min -2.0 max 2.0" in text
    # 透過: 下流ほど s が小さい (s_k = s_{k-1} − t_{k-1})
    assert "prm cl_h0_sd_Cu =cl_h0_sd;" in text
    assert "prm cl_h0_sd_anode =cl_h0_sd_Cu - cl_h0_t_Cu;" in text
    assert "prm cl_h0_sd_Al =cl_h0_sd_NMC - cl_h0_t_NMC;" in text
    assert report.layer_mu[0][2] == ("NMC", 80.0, "direct")
    assert report.layer_mu[0][0][2] == "dense"
    assert report.layer_mu[0][0][1] == pytest.approx(442.6, rel=0.01)  # Cu 箔は構造から緻密体


def test_reflection_positions_grow_with_depth(tmp_path):
    spec = _spec(_stack(terms=frozenset({"displacement", "self_intensity", "pre_layers"})),
                 geometry=Geometry.BRAGG_BRENTANO)
    text = _apply(tmp_path, spec)[0].render()
    assert "prm cl_h0_sd_anode =cl_h0_sd_Cu + cl_h0_t_Cu;" in text
    assert "th2_offset = -2 (cl_h0_sd_Al / 280.0) Cos(Th) Rad;" in text
    assert "scale_pks = Exp(-2 (cl_h0_mu_Cu / 10) cl_h0_t_Cu / Sin(Th));" in text


def test_phase_with_two_upstream_layers_keeps_both_lines_and_reapplying_is_idempotent(tmp_path):
    """目印は行末の ``' cl:h{i}:{項}:{層}`` 全体 — 共通の部分文字列を目印にすると前置層の行が互いを消す。"""
    doc, _ = _apply(tmp_path)
    extras = doc.histograms[0].phase_terms["Al"].extras
    pre = [line for line in extras if ":pre_layers:" in line]
    assert len(pre) == 3  # Cu・anode・NMC
    assert {line.rsplit(":", 1)[1] for line in pre} == {"Cu", "anode", "NMC"}
    again, _ = apply_cell_layers(doc.with_updates(shared_params=()), [_spec()], [0.7093], tmp_path)
    assert again.histograms[0].phase_terms["Al"].extras == extras


def test_each_phase_gets_the_terms_of_its_own_layer(tmp_path):
    doc, _ = _apply(tmp_path)
    terms = doc.histograms[0].phase_terms
    cu = "\n".join(terms["Cu"].extras)
    assert "th2_offset = (cl_h0_sd_Cu / 280.0) (Sin(2 Th) / Sin(90.0 Deg)) Rad;" in cu
    assert ":pre_layers:" not in cu  # 先頭層の上流には何も無い
    assert cu.count(":post_layers:") == 3
    assert "user_defined_convolution = Exp(-(cl_h0_mu_Cu / 10)" in cu
    assert "min = (-cl_h0_t_Cu / 280.0) (Sin(2 Th) / Sin(90.0 Deg)) Rad; max 0" in cu
    al = "\n".join(terms["Al"].extras)
    assert ":post_layers:" not in al  # 末尾層の下流には何も無い
    assert "If(Abs(" in al  # 自層強度は 0/0 を避ける形


def test_terms_subset_emits_only_those_terms(tmp_path):
    spec = _spec(_stack(terms=frozenset({"displacement", "profile"})))
    doc, _ = _apply(tmp_path, spec)
    lines = [line for t in doc.histograms[0].phase_terms.values() for line in t.extras]
    assert lines and all(":displacement:" in line or ":profile:" in line for line in lines)
    assert not any("scale_pks" in line for line in lines)


def test_result_line_reports_the_entry_displacement(tmp_path):
    text = _apply(tmp_path)[0].render()
    assert 'Out(cl_h0_sd, "cell_displacement\\th0\\t%.8f", "\\t%.8f\\n")' in text
    # ``out "results.txt"`` の後に置く (先にあると先頭ヒストグラムでは行き先が無い)
    assert text.index('out "results.txt"') < text.index("Out(cl_h0_sd")


def test_records_map_to_per_histogram_values_and_unrefined_esd_is_none():
    specs = [_spec(), replace(_spec(), cell_layers=None), _spec()]
    keyed = {"cell_displacement": {"h0": (0.81, 0.004), "h2": (0.5, 0.0)}}
    values, esds = cell_displacements_from_records(keyed, 3, specs)
    assert values == (0.81, None, 0.5)
    assert esds == (0.004, None, None)  # 固定値の esd 0 を捏造しない
    # 受理した段が無い (レコードが無い) なら宣言した出発値 (固定の s₀ を消さない)
    fixed = replace(_spec(), cell_layers=_stack(entry_displacement_mm=0.7, refine_displacement=False))
    assert cell_displacements_from_records({}, 1, [fixed]) == ((0.7,), (None,))


def test_two_theta_near_the_sin_beta_singularity_is_refused(tmp_path):
    with pytest.raises(TopasInputError, match="1/sinβ"):
        _apply(tmp_path, two_theta_max=86.0)
    # 位置補正だけなら発散しないので通す
    spec = _spec(_stack(terms=frozenset({"displacement", "pre_layers"})))
    _apply(tmp_path, spec, two_theta_max=86.0)


def test_unresolvable_multiphase_mu_is_an_input_error(tmp_path):
    stack = _stack(layers=(CellLayer("mix", 0.05, phases=("Cu", "Al", "N")),))
    with pytest.raises(TopasInputError, match="食い違います"):
        _apply(tmp_path, _spec(stack))


# ---------------------------------------------------------------- 段


def test_cell_displacement_stage_releases_the_entry_displacement(tmp_path):
    doc, _ = _apply(tmp_path)
    released = apply_stage(doc, RefinementStage("S", {"cell_displacement": True}))
    assert "prm cl_h0_sd 0.0 min -2.0 max 2.0" in released.render()
    frozen = apply_stage(released, RefinementStage("F", {"freeze_others": True, "scale": True}))
    assert "prm !cl_h0_sd" in frozen.render()
    kept = apply_stage(released, RefinementStage("K", {"freeze_others": ["cell_displacement"], "scale": True}))
    assert "prm cl_h0_sd 0.0" in kept.render()


def test_fixed_displacement_is_never_released(tmp_path):
    """``refine_displacement=False`` (系列で固定する量) は解放しない — 解放先が無い段は無言 no-op なので止める。"""
    spec = _spec(_stack(entry_displacement_mm=0.8, refine_displacement=False))
    doc, _ = _apply(tmp_path, spec)
    assert "prm !cl_h0_sd 0.8" in doc.render()
    with pytest.raises(UnsupportedStageFlagError, match="固定"):
        apply_stage(doc, RefinementStage("S", {"cell_displacement": True}))
    frozen = apply_stage(doc, RefinementStage("F", {"freeze_others": True, "scale": True}))
    assert "prm !cl_h0_sd 0.8" in frozen.render()


def test_default_terms_work_in_reflection(tmp_path):
    """terms を省くと反射は profile を除いた既定 — 既定のままで拒否されない。"""
    spec = _spec(_stack(), geometry=Geometry.BRAGG_BRENTANO)
    check_cell_layer_specs([spec], ["Cu", "N", "Al"])
    lines = [x for t in _apply(tmp_path, spec)[0].histograms[0].phase_terms.values() for x in t.extras]
    assert lines and not any("user_defined_convolution" in x for x in lines)


def test_cell_displacement_without_layers_is_refused():
    plain = TopasDocument(histograms=(TopasHistogram(data_path="d.xye"),), phases=(_cubic("Cu", 3.6),))
    with pytest.raises(UnsupportedStageFlagError, match="無言 no-op"):
        apply_stage(plain, RefinementStage("S", {"cell_displacement": True}))
    with pytest.raises(UnsupportedStageFlagError, match="cell_layers"):
        check_cell_layer_stages([replace(_spec(), cell_layers=None)],
                                [RefinementStage("S", {"cell_displacement": True})])


def test_cell_displacement_reads_bool_only():
    with pytest.raises(UnsupportedStageFlagError, match="bool"):
        check_stage_flags(RefinementStage("S", {"cell_displacement": 1}), 1)


def test_cylindrical_absorption_stage_with_cell_layers_is_refused():
    with pytest.raises(UnsupportedStageFlagError, match="二重"):
        check_cell_layer_stages([_spec()], [RefinementStage("A", {"absorption": True})])


def test_reference_warning_when_no_phase_lattice_is_frozen():
    stages = [RefinementStage("S", {"cell_displacement": True})]
    phases = [PhaseSpec("cu.cif", "Cu"), PhaseSpec("n.cif", "N"), PhaseSpec("al.cif", "Al")]
    assert len(cell_displacement_reference_warnings([_spec()], phases, stages)) == 1
    phases[0] = replace(phases[0], refine_cell=False)
    assert cell_displacement_reference_warnings([_spec()], phases, stages) == ()
    assert cell_displacement_reference_warnings([_spec()], [PhaseSpec("a", "Cu")], []) == ()


def test_recipe_inserts_the_displacement_stage_after_the_lattice():
    from tsumugin.topas.recipe import build_topas_recipe

    labels = [s.label for s in build_topas_recipe([_spec()], [PhaseSpec("cu.cif", "Cu")])]
    assert labels.index("S2c cell_displacement") == labels.index("S2 cell+displacement") + 1
    fixed = _spec(_stack(refine_displacement=False))
    assert not any("cell_displacement" in s.flags for s in build_topas_recipe([fixed], []))
    assert not any("cell_displacement" in s.flags
                   for s in build_topas_recipe([replace(_spec(), cell_layers=None)], []))


# ---------------------------------------------------------------- 入口の検査


@pytest.mark.parametrize("phases, needle", [
    (["Cu", "N"], "存在しない相"),  # 層に Al がいるのに相が無い (綴り違い)
    (["Cu", "N", "Al", "Graphite"], "どの層にも属していません"),
])
def test_phase_assignment_is_checked_before_reading_data(phases, needle):
    with pytest.raises(TopasInputError, match=needle):
        check_cell_layer_specs([_spec()], phases)


@pytest.mark.parametrize("spec, needle", [
    (lambda: _spec(radiation=Radiation.NEUTRON_TOF), "TOF"),
    (lambda: _spec(radiation=Radiation.NEUTRON_CW), "mu_cm"),
    (lambda: _spec(_stack(terms=frozenset({"displacement", "profile"})), geometry=Geometry.BRAGG_BRENTANO),
     "profile"),
    (lambda: replace(_spec(), absorber_layers=(__import__(
        "tsumugin.autorietveld.absorption", fromlist=["AbsorberLayer"]).AbsorberLayer(0.1, 1.0),)), "併用"),
])
def test_unsupported_combinations_are_refused(spec, needle):
    with pytest.raises(TopasInputError, match=needle):
        check_cell_layer_specs([spec()], ["Cu", "N", "Al"])


def test_gsas_refuses_cell_layers_and_the_displacement_stage():
    from tsumugin.autorietveld.engine import check_gsas_supported, run_auto_rietveld

    with pytest.raises(UnsupportedHistogramSpecError, match="相ごとの試料変位"):
        check_gsas_supported([_spec()], [])
    for flags in ({"cell_displacement": True}, {"freeze_others": ["cell_displacement"], "scale": True}):
        with pytest.raises(UnsupportedHistogramSpecError, match="cell_displacement"):
            run_auto_rietveld(
                [replace(_spec(), cell_layers=None)], [PhaseSpec("x.cif", "X")],
                recipe=[RefinementStage("S", flags)],
            )


def test_cell_layer_name_helper_matches_the_flag_pattern():
    from tsumugin.topas.flags import _CELL_DISPLACEMENT

    assert _CELL_DISPLACEMENT.fullmatch(cell_displacement_name(3))
    assert not _CELL_DISPLACEMENT.fullmatch("cl_h0_sd_Cu")  # 従属の層位置は解放しない


# --- #295: 変位の箱は光学系ごと (透過 ±10 mm / 反射 ±2 mm) ----------------------------------------


def test_reflection_keeps_the_narrow_displacement_box(tmp_path):
    """反射の -2(s/R)cosθ は 1 次式で、2 次の誤差が透過より大きい — 反射の箱は ±2 mm のまま。"""
    spec = _spec(_stack(entry_displacement_mm=3.6), geometry=Geometry.BRAGG_BRENTANO)
    with pytest.raises(TopasInputError, match="反射"):
        check_cell_layer_specs([spec], ["Cu", "N", "Al"])
    check_cell_layer_specs([_spec(_stack(entry_displacement_mm=3.6))], ["Cu", "N", "Al"])
    reflection = _spec(_stack(), geometry=Geometry.BRAGG_BRENTANO)
    released = apply_stage(_apply(tmp_path, reflection)[0], RefinementStage("S", {"cell_displacement": True}))
    # 最深の層の底 (s₀ + 0.21 mm) まで ±2 mm に入れる
    assert "prm cl_h0_sd 0.0 min -2.0 max 1.79" in released.render()


def test_apply_refuses_a_start_value_outside_the_box(tmp_path):
    """入口の検査を通らずに `apply_cell_layers` を呼んでも、TOPAS の min/max の外の出発値は書かない。"""
    spec = _spec(_stack(entry_displacement_mm=3.6), geometry=Geometry.BRAGG_BRENTANO)
    with pytest.raises(TopasInputError, match="反射"):
        _apply(tmp_path, spec)


def test_a_window_upstream_refines_around_its_measured_offset(tmp_path):
    """窓が 3.6 mm 上流のセル (#295): 出発値を箱の内に置け、精密化は出発値 ±2 mm に留まる。"""
    spec = _spec(_stack(entry_displacement_mm=3.6))
    check_cell_layer_specs([spec], ["Cu", "N", "Al"])
    released = apply_stage(_apply(tmp_path, spec)[0], RefinementStage("S", {"cell_displacement": True}))
    assert "prm cl_h0_sd 3.6 min 1.6 max 5.6" in released.render()


def test_edge_value_read_back_is_written_inside_min_max(tmp_path):
    """箱の端の s₀ を ``%.8f`` で読み戻した値 (許容の分だけ外) でも、INP の出発値は min/max の内に書く。"""
    import re

    stack = _stack(incidence_deg=60.0)
    hi = stack.entry_displacement_bounds(True)[1]
    edge = float(f"{hi:.8f}")
    assert edge > hi
    text = _apply(tmp_path, _spec(stack.with_fixed(edge)))[0].render()
    start, top = map(float, re.search(r"prm !cl_h0_sd (\S+) min \S+ max (\S+)", text).groups())
    assert start <= top


def test_reported_fixed_displacement_is_the_value_written(tmp_path):
    """固定の s₀ (記録なし) は INP に書いた値 (箱の内へ寄せた値) を報告する — 書いた値と食い違わせない。"""
    from tsumugin.topas.cell_layers import cell_displacements_from_records

    stack = _stack(incidence_deg=60.0)
    edge = float(f"{stack.entry_displacement_bounds(True)[1]:.8f}")
    spec = _spec(stack.with_fixed(edge))
    values, esds = cell_displacements_from_records({}, 1, [spec])
    assert values[0] == pytest.approx(stack.entry_displacement_bounds(True)[1], abs=0) and esds == (None,)
