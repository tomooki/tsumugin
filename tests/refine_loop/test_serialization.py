"""TASK-0807 支援: AnalysisAction / ActionProposal / ResidualFeatures の JSON 往復。

MCP が ③ (Claude) と Action を JSON でやり取りするための素の型シリアライズ。往復同型を保証する。
"""

from __future__ import annotations

import dataclasses
import inspect
import json

import pytest

from tsumugin.autorietveld import PhaseSpec
from tsumugin.refine_loop import action as action_module
from tsumugin.refine_loop.action import (
    AddPhase,
    AdjustBackground,
    AnalysisAction,
    ModelAction,
    ReleaseParams,
    RemovePhase,
    RestrictUiso,
    ReviseStructure,
    SafeAction,
    SetAbsorption,
    SetLimits,
    SetMixedOccupancy,
    Stop,
)
from tsumugin.refine_loop.diagnostics import ActionProposal, ResidualFeatures
from tsumugin.refine_loop.serialization import (
    action_from_dict,
    action_to_dict,
    features_from_dicts,
    proposal_to_dict,
    proposals_payload,
)

_ACTIONS = [
    AdjustBackground(9),
    ReleaseParams("size_strain", {"size_strain": True}),
    Stop("done"),
    SetLimits(0, 2.5, 32.0),
    SetLimits(0, None, None),  # H1: 切り位置未定プレースホルダの None 往復
    AddPhase(spec=PhaseSpec(structure_path="c.cif", phase_name="extra")),
    AddPhase(element_hint=("Ca", "F")),
    RemovePhase("caf2"),
    ReviseStructure("nac", {"structure_path": "nac_edited.cif"}),
    SetMixedOccupancy("nac", (("Fe1", "Al1"),)),
    RestrictUiso(("Pb", "S"), phase="PbSO4"),
    RestrictUiso(("Cu",)),  # phase=None (全相) の往復
    RestrictUiso((), phase="Minor"),  # () = 相ごと凍結 (#189)。欠落と区別する
    SetAbsorption(1, 0.031, refine=False),
    SetAbsorption(0, 0.0, refine=True),
]


def _declared_action_types() -> set[type]:
    """action.py が宣言する具象 Action。テストの手書き一覧ではなく実装から列挙する。"""
    return {
        cls
        for _, cls in inspect.getmembers(action_module, inspect.isclass)
        if issubclass(cls, AnalysisAction)
        and cls not in (AnalysisAction, SafeAction, ModelAction)
    }


def test_every_declared_action_type_has_a_roundtrip_sample():
    """Action を足したら必ずここが落ちる (#217: 手書き一覧だけの網は型を足しても増えない)。"""
    missing = _declared_action_types() - {type(a) for a in _ACTIONS}
    assert not missing, f"往復テストの標本が無い Action: {sorted(c.__name__ for c in missing)}"


@pytest.mark.parametrize("action", _ACTIONS)
def test_action_roundtrip(action):
    d = action_to_dict(action)
    assert d["type"] == type(action).__name__
    json.dumps(d, allow_nan=False)  # JSON 安全
    assert action_from_dict(d) == action


def test_action_from_dict_unknown_type_raises():
    with pytest.raises(ValueError):
        action_from_dict({"type": "Bogus"})


def test_proposal_to_dict_carries_metadata():
    p = ActionProposal(
        action=AdjustBackground(9), rationale="bg", priority=0.5, evidence={"k": 1}, safe=True
    )
    d = proposal_to_dict(p)
    assert d["action"]["type"] == "AdjustBackground"
    assert d["safe"] is True and d["priority"] == 0.5 and d["rationale"] == "bg"
    json.dumps(d, allow_nan=False)


def test_features_from_dicts():
    feats = features_from_dicts(
        [{"hist_id": 0, "low_freq_bg_residual": 0.5, "n_background_coeffs": 6}]
    )
    assert feats[0].hist_id == 0 and feats[0].low_freq_bg_residual == 0.5
    assert isinstance(feats[0], ResidualFeatures)


# ---------------- RestrictUiso / SetAbsorption の復元 (#217) ----------------


@pytest.mark.parametrize("broken", [
    {},  # 欠落を () に倒すと「全相の ADP 凍結」に化ける
    {"labels": None},
    {"labels": "Cu"},  # tuple("Cu") = ("C", "u")
    {"labels": ["Cu", 1]},
    {"labels": ["Cu"], "phase_name": "P1"},  # 綴り違いのまま全相に掛けない
])
def test_restrict_uiso_without_a_label_list_is_refused(broken):
    with pytest.raises((KeyError, ValueError)):
        action_from_dict({"type": "RestrictUiso", "phase": "P1", **broken})


@pytest.mark.parametrize("broken", [
    {"value": 0.1, "refine": False},  # hist_id 欠落
    {"hist_id": 0, "refine": False},  # value 欠落を 0 に倒すと「吸収なしに固定」に化ける
    {"hist_id": 0, "value": None, "refine": False},
    {"hist_id": 0, "value": float("nan"), "refine": False},
    {"hist_id": 0, "value": 0.1},  # refine 欠落を「固定」に倒さない
    {"hist_id": 0, "value": 0.1, "refined": True, "refine": False},  # 綴り違い
    {"hist_id": 0, "value": 0.1, "refine": "false"},  # bool("false") は True
])
def test_set_absorption_with_a_broken_field_is_refused(broken):
    with pytest.raises((KeyError, ValueError, TypeError)):
        action_from_dict({"type": "SetAbsorption", **broken})


def test_one_unserializable_proposal_does_not_take_the_others_down():
    """1 件の未対応型が全提案を道連れにしない。落ちた提案は黙って消さず別キーで見せる。"""

    @dataclasses.dataclass(frozen=True)
    class FutureAction(SafeAction):
        pass

    def prop(action):
        return ActionProposal(action=action, rationale="r", priority=0.5, safe=True)

    out = proposals_payload([prop(FutureAction()), prop(AdjustBackground(9))])
    json.dumps(out, allow_nan=False)
    assert [p["action"]["type"] for p in out["proposals"]] == ["AdjustBackground"]
    (failed,) = out["failed_proposals"]
    assert failed["action_type"] == "FutureAction"
    assert failed["error_type"] == "ValueError" and "FutureAction" in failed["error"]
    assert failed["rationale"] == "r"
    # 全件写せたときはキーを足さない
    assert set(proposals_payload([prop(Stop("x"))])) == {"proposals"}


# ---------------- ResidualFeatures の復元 (#217) ----------------


def test_features_from_dicts_restores_every_field():
    """一部のフィールドだけ読むと、残りの診断シグナルが ③ から届かないまま黙って消える。"""
    want = ResidualFeatures(
        hist_id=1, low_freq_bg_residual=0.5, fwhm_ratio=1.4, unindexed_peak_frac=0.2,
        edge_low_snr=True, n_background_coeffs=9, asymmetry_residual=0.3, intensity_bias=0.4,
        bg_extrema_count=8, diverged_uiso_labels=("O1",), absorption_uncertain=True,
        radiation_is_tof=True, radiation_is_neutron=True, diverged_uiso_atoms=(("P", "O1"),),
    )
    defaults = ResidualFeatures(hist_id=0)
    for f in dataclasses.fields(ResidualFeatures):
        assert getattr(want, f.name) != getattr(defaults, f.name), f"{f.name} が既定値のまま"
    wire = json.loads(json.dumps(dataclasses.asdict(want)))
    assert features_from_dicts([wire]) == (want,)


@pytest.mark.parametrize("broken", [
    {"diverged_uiso_labels": "O1"},
    {"diverged_uiso_atoms": ["O1"]},
    {"diverged_uiso_atoms": [["P", "O1", "x"]]},
    {"absorption_uncertain": "false"},
])
def test_features_with_a_misread_shape_are_refused(broken):
    with pytest.raises(ValueError):
        features_from_dicts([{"hist_id": 0, **broken}])
