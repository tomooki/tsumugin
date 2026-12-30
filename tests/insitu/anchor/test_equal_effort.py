"""#262: 相集合の比較を、実際の変数の数と、そろえた追い込みで行う (stub runner, numpy)。"""

from __future__ import annotations

import dataclasses
import math

import pytest

from tsumugin.autorietveld.model import (
    AutoRietveldResult, PhaseSpec, StageResult, ValidityReport,
)
from tsumugin.insitu.anchor import run_anchored_sequential
from tsumugin.insitu.anchor.model import AnchorConfig
from tsumugin.insitu.anchor.select import bic_basis, charged_params, frame_bic
from tsumugin.insitu.model import FrameRietveldResult, FrameSpec
from tsumugin.mcp.anchor_tools import anchored_sequential

ALPHA = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
DELTA = PhaseSpec(structure_path="delta.cif", phase_name="delta")
N_OBS = 2392


def _res(chi2, n_params, cells, *, reverted_tail=False):
    """χ² と母数から GSAS と同じ GOF = sqrt(χ²/(Nobs−Nvar)) を組む。n_params=None は段の記録なし。"""
    p = n_params or 0
    stages = () if n_params is None else (StageResult("S", 5.0, 1.0, p, True),)
    if reverted_tail:
        stages += (StageResult("S2", 5.0, 1.0, p + 50, True, reverted=True),)
    names = list(cells)
    return AutoRietveldResult(
        stage_results=stages, final_rwp=math.sqrt(chi2), final_gof=math.sqrt(chi2 / (N_OBS - p)),
        refined_cells={k: (a, a, a, 90.0, 90.0, 90.0) for k, a in cells.items()},
        validity=ValidityReport(passed=True), n_obs=N_OBS,
        phase_fractions={k: 1.0 / len(names) for k in names}, phase_n_params={k: 1 for k in names},
    )


def _frames(n=4):
    return [FrameSpec(data_path=f"f{i}.xye", axis_value=float(i)) for i in range(n)]


def _identifier(frame):
    i = int(frame.axis_value)
    return (0.9 if i in (0, 3) else 0.1), ((ALPHA,) if i < 2 else (ALPHA, DELTA))


def _run(runner, **cfg):
    return run_anchored_sequential(
        _frames(), [ALPHA], runner=runner, identifier=_identifier, cfg=AnchorConfig(**cfg))


def _choice(res):
    (e,) = [e for e in res.ledger.entries if e.kind == "m10_segment_choice"]
    return e.payload


def _weak_minority(n1=9, n2=11):
    """delta を足すと χ² が 200→170 に下がる (母数 +2)。"""
    def runner(frame, phases, cells):
        names = [p.phase_name for p in phases]
        return _res(200.0, n1, {"alpha": 5.0}) if len(names) == 1 else _res(
            170.0, n2, {"alpha": 5.0, "delta": 7.0})
    return runner


def test_refined_count_accepts_a_minority_phase_the_fixed_count_rejects():
    res = _run(_weak_minority())
    assert all("delta" in f.phase_names for f in res.frames[1:3])
    p = _choice(res)
    assert p["bic_basis"] == "refined"
    for d in p["delta_bic"]:
        # 後方 − 前方。負 = 後方 (delta あり) が良い
        assert d["refined"] == pytest.approx(-30.0 + 2 * math.log(N_OBS))
        assert d["fixed"] > 0
        assert (d["n_params_forward"], d["n_params_backward"]) == (9, 11)

    old = _run(_weak_minority(), bic_params="fixed")
    assert all("delta" not in f.phase_names for f in old.frames[1:3])
    assert _choice(old)["bic_basis"] == "fixed"
    assert [d["refined"] for d in _choice(old)["delta_bic"]] == [
        d["refined"] for d in p["delta_bic"]]


def test_refined_bic_recovers_chi2_and_uses_the_accepted_stage():
    seen = []

    def runner(frame, phases, cells):
        r = _res(200.0, 9, {p.phase_name: 5.0 for p in phases}, reverted_tail=True)
        seen.append(r)
        return r

    fr = _run(runner).frames[1]
    assert fr.n_params == 9  # revert された段の母数 (59) ではない
    assert frame_bic(fr, AnchorConfig()) == pytest.approx(200.0 + 9 * math.log(N_OBS))


def test_reverted_shared_stages_do_not_make_the_extra_phase_free():
    """相を足した側で共通の段が revert され母数が減っても、足した相の罰が消えない。

    実 GSAS (合成データ) で 1 相 15 変数・2 相 13 変数が出た。素の数で比べると、χ² が全く下がらない
    2 相解が「変数が少ない」だけで勝つ。
    """
    def runner(frame, phases, cells):
        if len(phases) == 1:
            return _res(200.0, 15, {"alpha": 5.0})
        r = _res(200.0, 13, {"alpha": 5.0, "delta": 7.0})
        return dataclasses.replace(r, phase_n_params={"alpha": 3, "delta": 2})
    res = _run(runner)
    assert all(f.phase_names == ("alpha",) for f in res.frames[1:3])
    d = _choice(res)["delta_bic"][0]
    assert (d["n_params_backward"], d["n_charged_backward"]) == (13, 15 + 1 + 2)
    assert d["refined"] == pytest.approx(3 * math.log(N_OBS))


@pytest.mark.parametrize("flip", [False, True])
def test_reverted_shared_stage_on_the_fewer_phase_side_is_not_charged_to_the_extra_phase(flip):
    """1 相側だけ共通の段が revert された (13 対 24 変数) とき、罰の差は足した相の 3 だけ。"""
    def fr(names, n, own):
        return FrameRietveldResult(0, 0.0, "f", 1.0, 1.0, {}, {}, names, n_obs=N_OBS,
                                   n_params=n, phase_n_params=own)
    one, two = fr(("A",), 13, {"A": 3}), fr(("A", "B"), 24, {"A": 6, "B": 2})
    assert charged_params(*((two, one) if flip else (one, two))) == ((24, 21) if flip else (21, 24))


@pytest.mark.parametrize("n_one", [15, 9])
def test_a_variable_of_the_extra_phase_stopped_at_its_bound_is_still_charged(n_one):
    """#263: 止まった変数は精密化の変数から外れる。余分な相の罰がその分だけ軽くなってはいけない。"""
    def fr(names, n, own, stopped=None):
        return FrameRietveldResult(0, 0.0, "f", 1.0, 1.0, {}, {}, names, n_obs=N_OBS, n_params=n,
                                   phase_n_params=own, phase_n_clamped=stopped or {})
    one = fr(("A",), n_one, {"A": 4})
    free = fr(("A", "B"), 20, {"A": 4, "B": 4})
    stopped = fr(("A", "B"), 19, {"A": 4, "B": 3}, {"A": 0, "B": 1})
    assert charged_params(one, stopped) == charged_params(one, free)
    assert charged_params(stopped, one) == charged_params(free, one)


def test_charged_params_for_swapped_phase_sets():
    """{A}→{B,C}: 共通の段の revert で多い側の総数が減っても、違う相の変数の差だけで比べる。"""
    def fr(names, n, own):
        return FrameRietveldResult(0, 0.0, "f", 1.0, 1.0, {}, {}, names, n_obs=N_OBS,
                                   n_params=n, phase_n_params=own)
    one, two = fr(("A",), 15, {"A": 4}), fr(("B", "C"), 13, {"B": 3, "C": 2})
    # 相に属さない変数: 15−4=11 / 13−5−1=7 → 両側 11
    assert charged_params(one, two) == (15, 11 + 5 + 1)
    assert charged_params(two, one) == (17, 15)
    # 相ごとの数が分からなければ決めない (呼び出し側が固定母数へ落とす)
    assert charged_params(fr(("A",), 15, {}), fr(("B", "C"), 13, {})) is None
    assert charged_params(fr(("A",), 15, {}), fr(("A", "B"), 13, {"A": 3})) is None
    # 同じ相集合は実際の数のまま
    assert charged_params(fr(("A",), 9, {}), fr(("A",), 12, {})) == (9, 12)


def test_missing_count_falls_back_to_fixed_for_the_whole_segment_and_warns():
    """片側だけ母数が無いとき、片側だけ推定値にすると罰が不公平になる → 区間ごと固定に落とし警告。"""
    res = _run(_weak_minority(n2=None))
    assert _choice(res)["bic_basis"] == "fixed"
    assert all(d["refined"] is None for d in _choice(res)["delta_bic"])
    assert any("bic_params" in w for w in res.warnings)
    a = FrameRietveldResult(0, 0.0, "f", 1.0, 1.0, {}, {}, ("alpha",), n_obs=10, n_params=3)
    b = FrameRietveldResult(0, 0.0, "f", 1.0, 1.0, {}, {}, ("alpha",), n_obs=10)
    assert bic_basis([a, a], AnchorConfig()) == "refined"
    assert bic_basis([a, b], AnchorConfig()) == "fixed"


def test_missing_per_phase_count_also_falls_back_and_warns():
    """総数だけあって足した相の数が無いとき、罰の下限を黙って小さくしない。"""
    base = _weak_minority()

    def runner(frame, phases, cells):
        return dataclasses.replace(base(frame, phases, cells), phase_n_params={})
    res = _run(runner)
    assert _choice(res)["bic_basis"] == "fixed"
    assert all(d["refined"] is None for d in _choice(res)["delta_bic"])
    assert any("bic_params" in w for w in res.warnings)


def test_locked_fraction_is_not_charged():
    """lock_fractions の 2 相は相分率が完全に決まる → 足した相の変数だけを罰する。"""
    def fr(names, n, own, applied=""):
        return FrameRietveldResult(0, 0.0, "f", 1.0, 1.0, {}, {}, names, n_obs=N_OBS, n_params=n,
                                   phase_n_params=own, alkali_constraint_applied=applied)
    one = fr(("A",), 15, {"A": 4})
    assert charged_params(one, fr(("A", "B"), 17, {"A": 4, "B": 2}, "lock_fractions")) == (15, 17)
    assert charged_params(one, fr(("A", "B"), 17, {"A": 4, "B": 2})) == (15, 18)


@pytest.mark.parametrize("gate", ["validity", "bond"])
def test_repolish_that_loses_validity_is_not_adopted(gate, monkeypatch):
    """χ² が少し良くても、妥当性や結合距離の合格を失う解で健全な fit を上書きしない。"""
    def check(path, cell, **_):
        return ValidityReport(passed=cell[0] != 5.1)
    monkeypatch.setattr("tsumugin.autorietveld.validity.check_bond_validity", check)
    base = _under_refined([])

    def runner(frame, phases, cells):
        r = base(frame, phases, cells)
        if gate == "validity" and len(phases) == 1 and r.refined_cells["alpha"][0] == 5.1:
            r = dataclasses.replace(r, validity=ValidityReport(passed=False))
        return r
    p = _choice(_run(runner, require_bond_validity=gate == "bond"))
    assert [e["adopted"] for e in p["equalized"]] == [False, False]


def test_repolish_with_fewer_variables_but_worse_chi2_is_not_adopted():
    """段の revert で変数が減っただけの解は、選択で共通の数にそろえると χ² の悪さだけが残る。"""
    def runner(frame, phases, cells):
        if len(phases) == 2:
            return _res(180.0, 18, {"alpha": 5.1, "delta": 7.0})
        if cells and cells["alpha"][0] == 5.1:
            return _res(205.0, 13, {"alpha": 5.1})
        return _res(200.0, 15, {"alpha": 5.0})
    assert [e["adopted"] for e in _choice(_run(runner))["equalized"]] == [False, False]


@pytest.mark.parametrize("chi2_two, warned", [(160.0, True), (100.0, False)])
def test_choice_that_hinges_on_the_shared_stage_difference_is_warned(chi2_two, warned):
    """1 相側だけ共通の段が revert されたとき、χ² の差が無関係な段の効果かもしれない → 断定させない。"""
    def runner(frame, phases, cells):
        return _res(200.0, 13, {"alpha": 5.0}) if len(phases) == 1 else _res(
            chi2_two, 24, {"alpha": 5.0, "delta": 7.0})
    res = _run(runner)
    d = _choice(res)["delta_bic"][0]
    assert d["refined"] == pytest.approx(chi2_two - 200.0 + 2 * math.log(N_OBS))
    assert d["refined_uncorrected"] == pytest.approx(chi2_two - 200.0 + 11 * math.log(N_OBS))
    assert any("refined_uncorrected" in w for w in res.warnings) is warned


def _under_refined(calls):
    """alpha 単相は出発格子が悪い (5.0) と χ²=200、多相解の格子 (5.1) から出ると 165 に届く。"""
    def runner(frame, phases, cells):
        names = tuple(p.phase_name for p in phases)
        calls.append((int(frame.axis_value), names, dict(cells or {})))
        if len(names) == 2:
            return _res(160.0, 11, {"alpha": 5.1, "delta": 7.0})
        if cells and cells["alpha"][0] == 5.1:
            return _res(165.0, 9, {"alpha": 5.1})
        return _res(200.0, 9, {"alpha": 5.0})
    return runner


def test_fewer_phase_side_is_repolished_from_the_multiphase_solution():
    calls = []
    res = _run(_under_refined(calls))
    # そろえると Δχ² は 40 でなく 5。罰 (15.6) に届かず delta は採用されない
    assert all(f.phase_names == ("alpha",) for f in res.frames[1:3])
    assert [f.refined_cells["alpha"][0] for f in res.frames[1:3]] == [5.1, 5.1]
    p = _choice(res)
    assert [(e["frame"], e["adopted"]) for e in p["equalized"]] == [(1, True), (2, True)]
    assert all(e["chi2_drop"] == pytest.approx(35.0) for e in p["equalized"])
    extra = [c for c in calls if c[1] == ("alpha",) and set(c[2]) == {"alpha"} and c[2]["alpha"][0] == 5.1]
    assert [c[0] for c in extra] == [1, 2], "外した相 (delta) の格子を渡さず、争点のフレームだけ磨く"

    off_calls = []
    off = _run(_under_refined(off_calls), equalize_starts=False)
    assert all("delta" in f.phase_names for f in off.frames[1:3])
    assert len(calls) == len(off_calls) + 2
    assert _choice(off)["equalized"] == []


def test_repolish_that_is_worse_or_failed_is_not_adopted():
    for bad in (250.0, float("inf")):
        def runner(frame, phases, cells, bad=bad):
            if len(phases) == 2:
                return _res(195.0, 11, {"alpha": 5.1, "delta": 7.0})
            if cells and cells["alpha"][0] == 5.1:
                return _res(bad, 9, {"alpha": 5.1})
            return _res(200.0, 9, {"alpha": 5.0})
        res = _run(runner)
        assert [f.refined_cells["alpha"][0] for f in res.frames[1:3]] == [5.0, 5.0]
        assert [e["adopted"] for e in _choice(res)["equalized"]] == [False, False]


def test_repolish_does_not_replace_an_admissible_fit_with_an_inadmissible_one():
    """多相解の格子が暴走していたら、そこから磨いた単相解が χ² で勝っても採らない (#290 と併用)。"""
    def runner(frame, phases, cells):
        if len(phases) == 2:
            a = 5.0 if int(frame.axis_value) == 3 else 6.0
            return _res(195.0, 11, {"alpha": a, "delta": 7.0})
        if cells and cells["alpha"][0] == 6.0:
            return _res(100.0, 9, {"alpha": 6.0})
        return _res(200.0, 9, {"alpha": 5.0})
    res = _run(runner, admissibility=True)
    assert all(f.refined_cells["alpha"][0] == 5.0 for f in res.frames[1:3])
    assert not any(f.inadmissible for f in res.frames)


def test_disappearing_phase_repolishes_the_backward_side():
    def identifier(frame):
        i = int(frame.axis_value)
        return (0.9 if i in (0, 3) else 0.1), ((ALPHA, DELTA) if i < 2 else (ALPHA,))
    res = run_anchored_sequential(_frames(), [ALPHA], runner=_under_refined([]),
                                  identifier=identifier, cfg=AnchorConfig())
    assert [(e["direction"], e["adopted"]) for e in _choice(res)["equalized"]] == [
        ("backward", True)] * 2


def test_non_nested_phase_sets_are_not_repolished():
    """A→B の入れ替わりには「少ない側」が無い → 追加の精密化をしない。"""
    calls = []

    def runner(frame, phases, cells):
        calls.append(1)
        return _res(200.0, 9, {p.phase_name: 5.0 for p in phases})
    res = run_anchored_sequential(
        _frames(), [ALPHA], runner=runner, cfg=AnchorConfig(),
        identifier=lambda f: (0.9 if f.axis_value in (0, 3) else 0.1,
                              (ALPHA,) if f.axis_value < 2 else (DELTA,)))
    assert len(calls) == 6 and _choice(res)["equalized"] == []


@pytest.mark.parametrize("bad", [{"bic_params": "actual"}, {"equalize_starts": "yes"}])
def test_config_rejects_unknown_values(bad):
    with pytest.raises(ValueError):
        AnchorConfig.from_dict(bad)


def test_tool_returns_both_delta_bics_and_the_repolish_record():
    out = anchored_sequential(
        [f.to_dict() for f in _frames()], [ALPHA.to_dict(), DELTA.to_dict()],
        anchor_table={"0": ["alpha"], "3": ["alpha", "delta"]}, runner=_weak_minority(),
        save_gpx=False)
    (c,) = out["crossovers"]
    assert c["bic_basis"] == "refined"
    assert {"frame", "refined", "fixed", "refined_uncorrected", "n_params_forward", "n_params_backward",
            "n_charged_forward", "n_charged_backward"} == set(c["delta_bic"][0])
    assert [e["frame"] for e in c["equalized"]] == [1, 2]
    assert out["frames"][1]["n_params"] == 11
    bad = anchored_sequential(
        [f.to_dict() for f in _frames()], [ALPHA.to_dict()], anchor_config={"bic_params": "x"},
        runner=_weak_minority())
    assert bad["error_type"] == "ValueError"
