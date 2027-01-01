"""② propose_next_actions が拡張シグナルの提案を ③ へ届け、そのまま適用できること (#217)。

Uiso 発散と吸収の負値は閉ループがいちばん要る場面なのに、`RestrictUiso` / `SetAbsorption` は
JSON へ写せず、シグナル自体も復元時に捨てられていた。
"""

from __future__ import annotations

import json

import pytest

from tsumugin.autorietveld import (
    AutoRietveldResult,
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    ValidityReport,
)
from tsumugin.mcp.rietveld_tools import (
    auto_rietveld,
    propose_next_actions,
    refine_with_revisions,
)

_H = HistogramSpec(
    data_path="d.xra", instrument_path="i.prm",
    radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
).to_dict()
_REFLECTION = {**_H, "geometry": Geometry.BRAGG_BRENTANO.value}
_MAIN = PhaseSpec(structure_path="a.cif", phase_name="Main").to_dict()


class _Runner:
    """Main の O1 だけ Uiso が発散した結果を返し、受け取った入力を覚えるスタブ。"""

    def __init__(self):
        self.inputs = []

    def __call__(self, inp):
        self.inputs.append(inp)
        return AutoRietveldResult(
            stage_results=(), final_rwp=12.0, final_gof=1.0,
            refined_cells={"Main": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)},
            validity=ValidityReport(passed=True, checks=()),
            atom_uiso={"Main": {"Pb": 0.01, "O1": 3.0}},
            atom_occupancy={"Main": {"Pb": 1.0, "O1": 1.0}},
        )


def _run(phases=(_MAIN,)):
    out = auto_rietveld([_H], list(phases), runner=_Runner())
    return json.loads(json.dumps(out, allow_nan=False))


_DIVERGED = {"hist_id": 0, "diverged_uiso_atoms": [["Main", "O1"]]}


def test_diverged_uiso_reaches_the_judge_and_applies_back():
    result = _run()
    out = propose_next_actions(result, [_DIVERGED])
    assert "warnings" not in out
    (prop,) = out["proposals"]
    assert prop["action"] == {"type": "RestrictUiso", "labels": ["Pb"], "phase": "Main"}
    runner = _Runner()
    back = refine_with_revisions([_H], [_MAIN], [prop["action"]], runner=runner)
    assert "error" not in back
    assert runner.inputs[0].phases[0].free_uiso_labels == ("Pb",)


def test_a_frozen_phase_in_specs_is_respected():
    """相の指定は結果の `specs` から読む — 凍結した相の限定は何も変えないので提案しない。"""
    frozen = PhaseSpec(structure_path="a.cif", phase_name="Main", free_uiso_labels=()).to_dict()
    assert propose_next_actions(_run([frozen]), [_DIVERGED])["proposals"] == []


@pytest.mark.parametrize("specs", [None, {}, {"phases": [{"bogus": 1}]}])
def test_diverged_uiso_without_usable_specs_is_said_out_loud(specs):
    """相の指定が無いと限定は組めない。提案ゼロを「異常なし」に見せず、他の提案は返す。"""
    result = {**_run(), "specs": specs}
    out = propose_next_actions(result, [{**_DIVERGED, "low_freq_bg_residual": 0.5}])
    assert [p["action"]["type"] for p in out["proposals"]] == ["AdjustBackground"]
    assert any("specs" in w and "Uiso" in w for w in out["warnings"])


def test_an_unknown_feature_key_is_said_out_loud():
    out = propose_next_actions(_run(), [{"hist_id": 0, "absorbtion_uncertain": True}])
    assert out["proposals"] == []
    assert any("absorbtion_uncertain" in w for w in out["warnings"])


def test_uncertain_absorption_reaches_the_judge_and_applies_back():
    out = propose_next_actions(_run(), [{"hist_id": 0, "absorption_uncertain": True}])
    actions = [p["action"] for p in out["proposals"]]
    assert {"type": "SetAbsorption", "hist_id": 0, "value": 0.0, "refine": True} in actions
    assert {"type": "SetAbsorption", "hist_id": 0, "value": 0.0, "refine": False} in actions
    for action in actions:
        runner = _Runner()
        assert "error" not in refine_with_revisions([_H], [_MAIN], [action], runner=runner)
        assert runner.inputs[0].histograms[0].absorption == 0.0
        released = [s for s in runner.inputs[0].extra_stages if s.flags.get("absorption")]
        assert bool(released) is action["refine"]


@pytest.mark.parametrize("radiation", [
    {}, {"radiation_is_neutron": True}, {"radiation_is_tof": True, "radiation_is_neutron": True},
])
def test_every_safe_proposal_can_be_sent_back_as_is(radiation):
    """復元するシグナルを増やした分、出てくる安全手はどれも refine_with_revisions が受ける。"""
    feats = [{
        **_DIVERGED, **radiation, "low_freq_bg_residual": 0.5, "fwhm_ratio": 1.6,
        "asymmetry_residual": 5.0, "intensity_bias": 5.0, "bg_extrema_count": 50,
        "absorption_uncertain": True,
    }]
    out = propose_next_actions(_run(), feats)
    assert set(out) == {"proposals"}
    safe = [p["action"] for p in out["proposals"] if p["safe"]]
    assert {"RestrictUiso", "SetAbsorption", "ReleaseParams", "AdjustBackground"} == {
        a["type"] for a in safe
    }
    for action in safe:
        back = refine_with_revisions([_H], [_MAIN], [action], runner=_Runner())
        assert "error" not in back, (action, back)


def test_a_partly_answered_divergence_names_the_rest():
    feats = [{"hist_id": 0, "diverged_uiso_atoms": [["Main", "O1"], ["Typo", "Z"]]}]
    out = propose_next_actions(_run(), feats)
    assert [p["action"]["type"] for p in out["proposals"]] == ["RestrictUiso"]
    (warning,) = out["warnings"]
    assert "Typo/Z" in warning and "Main/O1" not in warning


@pytest.mark.parametrize("key", ["uiso_equiv_groups", "mixed_occupancy_groups"])
def test_atoms_sharing_one_uiso_are_frozen_together(key):
    """等値の組を割る限定は両エンジンが断る — 発散した原子の組は全員を外す。"""
    phase = PhaseSpec("a.cif", "Main", **{key: (("Pb", "O1"),)}).to_dict()
    (prop,) = propose_next_actions(_run([phase]), [_DIVERGED])["proposals"]
    assert prop["action"]["labels"] == []


@pytest.mark.parametrize("feature", [
    {"hist_id": -1, "absorption_uncertain": True},
    {"hist_id": 5, "absorption_uncertain": True},
    {"hist_id": 0.9, "absorption_uncertain": True},
    {"hist_id": "0", "asymmetry_residual": 5.0},
    {"hist_id": True},
    {"absorption_uncertain": True},
    {"hist_id": 0, "low_freq_bg_residual": float("inf")},
    {"hist_id": 0, "bg_extrema_count": float("inf")},
    {"hist_id": 0, "intensity_bias": float("nan")},
])
def test_features_that_cannot_be_used_are_an_error_not_an_empty_answer(feature):
    assert set(propose_next_actions(_run(), [feature])) == {"error", "error_type"}


def test_the_background_count_defaults_to_the_one_that_was_fitted():
    """既定の 6 で補うと、12 項の解の過剰な背景は「減らす余地なし」と黙り、増項は減項に化ける。"""
    result = {**_run()}
    result["specs"] = {**result["specs"], "background_coeffs": 12}
    (prop,) = propose_next_actions(result, [{"hist_id": 0, "bg_extrema_count": 50}])["proposals"]
    assert prop["action"] == {"type": "AdjustBackground", "n_coeffs": 9}


def test_fixing_absorption_removes_the_release_stage_carried_in_specs():
    """解放段を残したまま 0 を入れても初期値にしかならず、固定したつもりで精密化が続く。"""
    stages = [{"label": "abs", "flags": {"absorption": True}},
              {"label": "only", "flags": {"absorption": True, "freeze_others": True}},
              {"label": "both", "flags": {"absorption": True, "size_strain": True}}]
    runner = _Runner()
    action = {"type": "SetAbsorption", "hist_id": 0, "value": 0.0, "refine": False}
    refine_with_revisions([_H], [_MAIN], [action], stages=stages, runner=runner)
    assert [dict(s.flags) for s in runner.inputs[0].extra_stages] == [{"size_strain": True}]


def test_absorption_is_not_offered_or_accepted_for_reflection_geometry():
    """円筒の吸収補正は反射光学系に効かない (GSAS は黙って無視し、TOPAS は断る)。"""
    result = json.loads(json.dumps(auto_rietveld([_REFLECTION], [_MAIN], runner=_Runner())))
    out = propose_next_actions(result, [{"hist_id": 0, "absorption_uncertain": True}])
    assert out["proposals"] == [] and "反射" in out["warnings"][0]
    runner = _Runner()
    action = {"type": "SetAbsorption", "hist_id": 0, "value": 0.5, "refine": False}
    assert "error" in refine_with_revisions([_REFLECTION], [_MAIN], [action], runner=runner)
    assert not runner.inputs


def test_a_restriction_that_matches_no_released_atom_is_refused():
    """綴り違いのラベルが「相ごと凍結」に化けない。"""
    phase = PhaseSpec("a.cif", "Main", free_uiso_labels=("Pb", "O1")).to_dict()
    runner = _Runner()
    action = {"type": "RestrictUiso", "labels": ["PB"], "phase": "Main"}
    assert "error" in refine_with_revisions([_H], [phase], [action], runner=runner)
    assert not runner.inputs


def test_labels_outside_the_release_list_are_reported_when_some_match():
    phase = PhaseSpec("a.cif", "Main", free_uiso_labels=("Pb", "O1")).to_dict()
    action = {"type": "RestrictUiso", "labels": ["Pb", "Oo"], "phase": "Main"}
    out = refine_with_revisions([_H], [phase], [action], runner=_Runner())
    assert any("Oo" in w and "Pb" not in w for w in out["warnings"])


def test_a_restriction_over_all_phases_that_matches_nothing_is_refused():
    phases = [PhaseSpec("a.cif", n, free_uiso_labels=("Cu",)).to_dict() for n in ("A", "B")]
    runner = _Runner()
    action = {"type": "RestrictUiso", "labels": ["Xx"]}
    assert "error" in refine_with_revisions([_H], phases, [action], runner=runner)
    assert not runner.inputs


def test_releasing_absorption_is_refused_when_any_histogram_is_reflection():
    """解放段は全ヒストグラムに掛かる。0 での固定はそのヒストグラムだけなので残る。"""
    hists = [_H, _REFLECTION]
    result = json.loads(json.dumps(auto_rietveld(hists, [_MAIN], runner=_Runner())))
    out = propose_next_actions(result, [{"hist_id": 0, "absorption_uncertain": True}])
    assert [p["action"]["refine"] for p in out["proposals"]] == [False]
    assert any("反射" in w for w in out["warnings"])
    runner = _Runner()
    action = {"type": "SetAbsorption", "hist_id": 0, "value": 0.0, "refine": True}
    assert "error" in refine_with_revisions(hists, [_MAIN], [action], runner=runner)
    assert not runner.inputs


def test_a_declared_physical_absorption_is_offered_as_the_fixed_value():
    """利用者が入れた物理値を候補から落とすと、どちらを選んでも 0 で上書きされる。"""
    result = json.loads(json.dumps(
        auto_rietveld([{**_H, "absorption": 0.7}], [_MAIN], runner=_Runner())))
    out = propose_next_actions(result, [{"hist_id": 0, "absorption_uncertain": True}])
    assert {"type": "SetAbsorption", "hist_id": 0, "value": 0.7, "refine": False} in [
        p["action"] for p in out["proposals"]
    ]


def test_releasing_and_fixing_absorption_in_one_call_is_refused():
    """段は全ヒストグラム共通 — 混ぜると後の手が前の手を黙って打ち消す。"""
    runner = _Runner()
    actions = [{"type": "SetAbsorption", "hist_id": 0, "value": 0.0, "refine": True},
               {"type": "SetAbsorption", "hist_id": 1, "value": 0.7, "refine": False}]
    assert "error" in refine_with_revisions([_H, _H], [_MAIN], actions, runner=runner)
    assert not runner.inputs


def test_fixing_one_histogram_says_the_shared_release_is_gone():
    stages = [{"label": "abs", "flags": {"absorption": True}}]
    action = {"type": "SetAbsorption", "hist_id": 0, "value": 0.0, "refine": False}
    out = refine_with_revisions([_H, _H], [_MAIN], [action], stages=stages, runner=_Runner())
    assert any("全ヒストグラム共通" in w for w in out["warnings"])


def test_absorption_already_released_is_not_offered_again():
    stages = [{"label": "abs", "flags": {"absorption": True}}]
    result = json.loads(json.dumps(
        auto_rietveld([_H], [_MAIN], stages=stages, runner=_Runner())))
    out = propose_next_actions(result, [{"hist_id": 0, "absorption_uncertain": True}])
    assert [p["action"]["refine"] for p in out["proposals"]] == [False]
    assert any("既に" in w for w in out["warnings"])
    runner = _Runner()
    action = {"type": "SetAbsorption", "hist_id": 0, "value": 0.1, "refine": True}
    refine_with_revisions([_H], [_MAIN], [action], stages=stages, runner=runner)
    assert len(runner.inputs[0].extra_stages) == 1  # 同じ段を重ねない


@pytest.mark.parametrize("free", [None, ("Pb", "O1")])
def test_keeping_only_frozen_atoms_is_refused(free):
    """frozen_uiso_labels は解放指定に勝つ — 残すと言った原子が凍結済みなら 1 つも動かない。"""
    phase = PhaseSpec("a.cif", "Main", free_uiso_labels=free, frozen_uiso_labels=("O1",)).to_dict()
    runner = _Runner()
    action = {"type": "RestrictUiso", "labels": ["O1"], "phase": "Main"}
    assert "error" in refine_with_revisions([_H], [phase], [action], runner=runner)
    assert not runner.inputs


def test_the_radiation_defaults_to_the_one_in_specs():
    """線種を省くと X 線扱いになり、CW 中性子では効かない段が安全手として返っていた。"""
    neutron = {**_H, "radiation": Radiation.NEUTRON_CW.value}
    result = json.loads(json.dumps(auto_rietveld([neutron], [_MAIN], runner=_Runner())))
    assert propose_next_actions(result, [{"hist_id": 0, "asymmetry_residual": 5.0}]) == {
        "proposals": []
    }


@pytest.mark.parametrize("fix_first", [True, False])
def test_releasing_absorption_by_release_params_counts_as_a_release(fix_first):
    fix = {"type": "SetAbsorption", "hist_id": 0, "value": 0.1, "refine": False}
    free = {"type": "ReleaseParams", "label": "abs", "flags": {"absorption": True}}
    runner = _Runner()
    actions = [fix, free] if fix_first else [free, fix]
    assert "error" in refine_with_revisions([_H], [_MAIN], actions, runner=runner)
    assert not runner.inputs


def test_a_broken_stage_in_specs_does_not_raise():
    result = {**_run()}
    result["specs"] = {**result["specs"], "stages": [{"label": "a", "flags": 5}]}
    assert propose_next_actions(result, [{"hist_id": 0}]) == {"proposals": []}


def test_releasing_absorption_starts_from_the_declared_value():
    """0 から始めると specs の物理値が消え、次の周で「その値で固定」も出せなくなる。"""
    result = json.loads(json.dumps(
        auto_rietveld([{**_H, "absorption": 0.7}], [_MAIN], runner=_Runner())))
    out = propose_next_actions(result, [{"hist_id": 0, "absorption_uncertain": True}])
    (free,) = [p["action"] for p in out["proposals"] if p["action"]["refine"]]
    assert free["value"] == 0.7


def test_a_fractional_histogram_index_is_refused():
    runner = _Runner()
    action = {"type": "SetAbsorption", "hist_id": 0.9, "value": 0.5, "refine": False}
    assert "error" in refine_with_revisions([_H, _H], [_MAIN], [action], runner=runner)
    assert not runner.inputs
