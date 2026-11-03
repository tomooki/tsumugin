"""段フラグの ``false`` を GSAS と TOPAS で同じ意味にする (GSAS モック・決定論)。

以前の GSAS `_apply_stage` は

- 多くのフラグを ``"x" in flags`` で読み、``false`` でも**解放**していた (TOPAS は拒否)
- ``{"cell": False, …}`` で ``return`` し、同じ段の他のフラグを**黙って捨てて**いた (TOPAS は適用)
- ``hydrostatic_strain: false`` でも HStrain を解放していた (TOPAS は凍結)
"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.engine import _apply_stage
from tsumugin.autorietveld.model import Radiation, RefinementStage
from tsumugin.autorietveld.recipe import (
    BOOL_ONLY_FLAGS,
    FALSE_HAS_NO_MEANING_FLAGS,
    check_flag_false_values,
)
from tsumugin.errors import InvalidPhaseSpecError
from tsumugin.mcp._recipe_spec import stage_from_dict
from tsumugin.topas.flags import UnsupportedStageFlagError, check_stage_flags


class _RecHist:
    def __init__(self):
        self.calls: list[dict] = []

    def set_refinements(self, spec):
        self.calls.append(spec)


class _RecPhase:
    def __init__(self, name="P"):
        self.name = name
        self.calls: list[dict] = []
        self.hap_calls: list[dict] = []

    def set_refinements(self, spec):
        self.calls.append(spec)

    def set_HAP_refinements(self, spec, **_kwargs):
        self.hap_calls.append(spec)


def _info():
    return {"labels": [], "coord_atoms": [], "mixed": set(), "free_occ": set(),
            "equiv_occ": set(), "uiso_labels": []}


def _apply(flags):
    hist, phase = _RecHist(), _RecPhase()
    _apply_stage(None, [hist], [phase], [_info()], [{}], [Radiation.XRAY_LAB],
                 RefinementStage("s", flags))
    return hist, phase


def test_cell_false_still_applies_the_other_flags_of_the_stage():
    hist, phase = _apply({"cell": False, "displacement": {0: ["Shift"]}})
    assert {"Cell": False} in phase.calls
    assert {"Sample Parameters": ["Shift"]} in hist.calls, "変位が黙って解放されなかった"


def test_hydrostatic_strain_false_freezes_instead_of_releasing():
    _, phase = _apply({"hydrostatic_strain": False})
    assert phase.hap_calls == [{"HStrain": False}]
    _, phase = _apply({"hydrostatic_strain": True})
    assert phase.hap_calls == [{"HStrain": True}]


@pytest.mark.parametrize("name", sorted(FALSE_HAS_NO_MEANING_FLAGS))
def test_false_on_a_release_only_flag_is_refused_before_refinement(name):
    with pytest.raises(InvalidPhaseSpecError, match=name):
        check_flag_false_values([RefinementStage("s", {name: False})])


@pytest.mark.parametrize("name", sorted(BOOL_ONLY_FLAGS))
@pytest.mark.parametrize("value", [0, 1, "true", None])
def test_freeze_flags_accept_only_bool(name, value):
    with pytest.raises(InvalidPhaseSpecError, match=name):
        check_flag_false_values([RefinementStage("s", {name: value})])


@pytest.mark.parametrize(
    "flags",
    [
        {"cell": False}, {"cell": True}, {"hydrostatic_strain": False},
        {"coords": True}, {"coords": 0}, {"uiso": 2},  # int は元素ランク (False ではない)
        {"profile_lorentzian": False}, {"zero_offset": False},  # 真偽で読むフラグ
    ],
)
def test_meaningful_values_pass(flags):
    check_flag_false_values([RefinementStage("s", flags)])


@pytest.mark.parametrize("name", sorted(FALSE_HAS_NO_MEANING_FLAGS))
def test_topas_refuses_the_same_false_values(name):
    """両エンジンで同じ値が止まる (片側だけ通ると別の手順に化ける)。"""
    with pytest.raises(UnsupportedStageFlagError, match=name):
        check_stage_flags(RefinementStage("s", {name: False}), n_histograms=2)


@pytest.mark.parametrize("flags", [{"scale": 1}, {"profile_lorentzian": 0}])
def test_values_gsas_reads_by_truth_but_topas_refuses_are_refused(flags):
    with pytest.raises(InvalidPhaseSpecError, match=next(iter(flags))):
        check_flag_false_values([RefinementStage("s", flags)])


def test_every_membership_read_flag_is_classified():
    """engine が ``"x" in flags`` で読む (値を見ない) フラグは、すべて false の扱いが決まっている。

    新しい ``in flags`` フラグを足して本表を忘れると、``false`` が GSAS で解放・TOPAS で拒否の
    食い違いが無言で戻る (AST で拾う — KNOWN_STAGE_FLAGS の drift テストと同じ考え方)。
    """
    import ast
    import inspect

    from tsumugin.autorietveld import engine

    names: set[str] = set()
    for fn in (engine._apply_stage, engine._update_atom_flags):
        for node in ast.walk(ast.parse(inspect.getsource(fn).lstrip())):
            if (
                isinstance(node, ast.Compare)
                and isinstance(node.left, ast.Constant)
                and isinstance(node.left.value, str)
                and any(isinstance(op, ast.In) for op in node.ops)
                and any(isinstance(c, ast.Name) and c.id in ("flags", "stage_flags")
                        for c in node.comparators)
            ):
                names.add(node.left.value)
    assert names, "AST から何も拾えていない (検査が空振り)"
    assert names <= FALSE_HAS_NO_MEANING_FLAGS | BOOL_ONLY_FLAGS, (
        names - FALSE_HAS_NO_MEANING_FLAGS - BOOL_ONLY_FLAGS
    )


def test_layer2_spec_reports_the_false_value_when_the_input_is_sent():
    with pytest.raises(ValueError, match="coords"):
        stage_from_dict({"label": "s", "flags": {"coords": False}})
