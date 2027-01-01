"""投入した時点で確認待ちが積まれること、その前提として背景を合わせること (Issue #125)。"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import numpy as np
import pytest

from tsumugin.backends.base import RefinementModel
from tsumugin.backends.simulated import SimulatedBackend
from tsumugin.mcp.__main__ import build_session
from tsumugin.mcp.tools import (
    SESSION_TRANSITIONS,
    accept_hypothesis,
    list_review_queue,
    submit_analysis,
)
from tsumugin.model import LatticeParams, PhaseInstance
from tsumugin.pipeline import analyze_single_pattern

GRID = np.arange(20.0, 80.0, 0.05)
T = (GRID - GRID[0]) / (GRID[-1] - GRID[0])
SLOPE = 300.0 + 900.0 * np.exp(-2.0 * T)


def _p(a: float, ref: str) -> dict:
    return {"phase_ref": ref, "lattice": {"a": a, "b": a, "c": a}}


def _inst(a: float, ref: str = "A", scale: float = 1.0) -> PhaseInstance:
    return PhaseInstance(ref, LatticeParams(a, a, a), scale=scale)


def _counts(*cells: float, background: np.ndarray = SLOPE) -> np.ndarray:
    clean = SimulatedBackend().simulate([_inst(a) for a in cells], GRID)
    return np.random.default_rng(0).poisson(clean * 3000 + background).astype(float)


def _submit(session, y, sets, **extra):
    return SESSION_TRANSITIONS["submit_analysis"](session, GRID, y, sets, **extra)


# ---------------------------------------------------------------------------
# 背景
# ---------------------------------------------------------------------------


def test_correct_phase_on_a_background_raises_nothing():
    session = build_session("simulated")
    out, after = _submit(session, _counts(4.0), [[_p(4.01, "A")], [_p(4.4, "B")]])
    assert out["background_terms"] == 6
    assert out["ranked"][0]["id"] == "hyp-0000" and out["ranked"][0]["rwp"] < 10.0
    assert out["escalations"] == [] and out["review_items"] == []
    assert list_review_queue(after)["total_count"] == 0


def test_background_can_be_left_out_and_is_then_reported():
    out, _ = _submit(
        build_session("simulated"), _counts(4.0), [[_p(4.0, "A")]], background_terms=0
    )
    assert out["background_terms"] == 0 and "all_high_r" in out["escalations"]
    assert any("背景を合わせない" in w for w in out["warnings"])


def test_high_background_says_rwp_is_diluted():
    out, _ = _submit(build_session("simulated"), _counts(4.0), [[_p(4.0, "A")]])
    assert any("背景" in w and "小さく" in w for w in out["warnings"])


def test_simulated_background_recovers_cell_and_counts_parameters():
    clean = SimulatedBackend().simulate([_inst(4.0)], GRID) * 50
    y = clean + 30.0 - 12.0 * T + 8.0 * T**2
    free = frozenset({"phase0.scale", "phase0.lattice.a"})
    model = RefinementModel((_inst(4.01),), free, GRID, y)
    plain = SimulatedBackend().refine(model)
    fitted = SimulatedBackend().refine(dataclasses.replace(model, background_terms=4))
    assert fitted.n_params == plain.n_params + 4
    # 固定軸 b/c の誤差は残るので、一致ではなく背景なしのときと同じ所へ着くことを見る
    ideal = SimulatedBackend().refine(
        dataclasses.replace(model, intensity=clean, weights=1.0 / y, background_terms=4)
    )
    assert fitted.phases[0].lattice.a == pytest.approx(ideal.phases[0].lattice.a, abs=1e-4)
    assert fitted.rwp < plain.rwp / 3
    # 何も解放しない評価でも背景は合わせ、母数に数える
    still = SimulatedBackend().refine(
        dataclasses.replace(model, phases=(_inst(4.0, scale=50.0),), free_params=frozenset(), background_terms=4)
    )
    assert still.rwp < 1e-6 and still.n_params == 4


def test_pipeline_default_does_not_fit_a_background():
    y = _counts(4.0)
    default = analyze_single_pattern(GRID, y, [[_inst(4.0)]])
    fitted = analyze_single_pattern(GRID, y, [[_inst(4.0)]], background_terms=6)
    assert default.ranked[0].hypothesis.metrics.n_params == 4
    assert fitted.ranked[0].hypothesis.metrics.n_params == 10


class _NoBackground:
    """背景の指定を受けないエンジン (TOPAS の代役)。"""

    name = "topas"

    def __init__(self) -> None:
        self._inner = SimulatedBackend()

    def refine(self, model, *, max_cycles: int = 20):
        assert model.background_terms == 0
        return self._inner.refine(model, max_cycles=max_cycles)

    def simulate(self, phases, two_theta):
        return self._inner.simulate(phases, two_theta)


def test_engine_without_background_support_is_not_asked_silently():
    session = dataclasses.replace(build_session("simulated"), backend=_NoBackground())
    y = _counts(4.0, background=np.zeros_like(GRID))
    assert submit_analysis(session, GRID, y, [[_p(4.0, "A")]])["background_terms"] == 0
    refused = submit_analysis(session, GRID, y, [[_p(4.0, "A")]], background_terms=6)
    assert refused["error_type"] == "ValueError" and "background_terms" in refused["error"]
    from tsumugin.backends.topas import TopasBackend

    assert not getattr(TopasBackend, "fits_background", False)
    with pytest.raises(ValueError, match="background_terms"):
        analyze_single_pattern(GRID, y, [[_inst(4.0)]], backend=_NoBackground(), background_terms=6)


@pytest.mark.parametrize("bad", [-1, 2.5, True, "6", 37, float("nan")])
def test_bad_background_terms_are_refused(bad):
    session = build_session("simulated")
    out = submit_analysis(session, GRID, _counts(4.0), [[_p(4.0, "A")]], background_terms=bad)
    assert out["error_type"] == "ValueError" and "background_terms" in out["error"]
    assert list_review_queue(session)["total_count"] == 0


def test_short_patterns_are_not_given_a_background_by_default():
    x, y = GRID[:40], _counts(4.0)[:40]
    out = submit_analysis(build_session("simulated"), x, y, [[_p(4.0, "A")]])
    assert out["background_terms"] == 0


def test_a_vanished_phase_does_not_win_by_having_fewer_parameters():
    # 弱い信号では、相が消えて格子を解放しない仮説が母数の差で勝っていた
    y = SimulatedBackend().simulate([_inst(4.0)], GRID)
    out, after = _submit(build_session("simulated"), y, [[_p(4.8, "B")], [_p(4.005, "A")]])
    assert out["ranked"][0]["id"] == "hyp-0001"
    assert any("スケールが 0" in w and "hyp-0000 (B)" in w for w in out["warnings"])


@pytest.mark.parametrize("background", [np.zeros_like(GRID), SLOPE])
def test_correct_phase_survives_a_cell_that_starts_a_line_width_off(background):
    # 背景を一緒に合わせると、ずれた相のスケールが 0 に落ちて格子が寄らなくなる
    y = _counts(4.0, background=background)
    out, after = _submit(build_session("simulated"), y, [[_p(4.05, "A")], [_p(4.4, "B")]])
    best = after.search_result.ranked[0].hypothesis
    assert best.phases[0].phase_ref == "A" and best.phases[0].lattice.a == pytest.approx(4.0, abs=2e-3)
    assert "all_high_r" not in out["escalations"]


def test_an_absent_phase_does_not_freeze_the_cells_of_the_others():
    y = _counts(4.0, 5.3)
    sets = [[_p(4.01, "A"), _p(5.31, "C"), _p(4.6, "B")], [_p(4.01, "A"), _p(5.31, "C")]]
    out, after = _submit(build_session("simulated"), y, sets)
    three, two = (after.search_result.hypotheses[f"hyp-000{i}"] for i in (0, 1))
    assert three.metrics.rwp == pytest.approx(two.metrics.rwp, rel=0.02)
    assert out["ranked"][0]["id"] == "hyp-0001"


class _Scripted(SimulatedBackend):
    """解放された変数を見て、実エンジンの失敗のしかたをまねる。"""

    def __init__(self, respond) -> None:
        super().__init__()
        self._respond = respond

    def refine(self, model, *, max_cycles: int = 20):
        return self._respond(model, super().refine(model, max_cycles=max_cycles))


def test_an_extra_phase_whose_cell_cannot_be_refined_is_not_cheaper():
    def fails_with_two_cells(model, result):
        if {"phase0.lattice.a", "phase1.lattice.a"} <= model.free_params:
            return dataclasses.replace(result, phases=model.phases, chi2=float("inf"), rwp=float("inf"))
        return result

    session = dataclasses.replace(
        build_session("simulated"), backend=_Scripted(fails_with_two_cells)
    )
    out, _ = _submit(session, _counts(4.0), [[_p(4.0, "A"), _p(4.6, "B")], [_p(4.0, "A")]])
    assert out["ranked"][0]["id"] == "hyp-0001"
    assert any("lattice_zero" in w and "渡した値と違う" in w for w in out["warnings"])


def test_parameters_are_counted_when_the_cell_fit_returns_nothing():
    def singular(model, result):  # GSAS-II は格子が決まらないと母数 0、Rwp 100 で返すことがある
        if "phase1.lattice.a" in model.free_params and model.background_terms:
            return dataclasses.replace(
                result, phases=model.phases, chi2=result.chi2 * 50, rwp=100.0, n_params=0
            )
        return result

    analysis = analyze_single_pattern(
        GRID, _counts(4.0), [[_inst(4.0), _inst(4.6, "B")], [_inst(4.0)]],
        backend=_Scripted(singular), background_terms=6,
    )
    pair, single = (analysis.reports[f"hyp-000{i}"].metrics for i in (0, 1))
    assert pair.n_params == 14 and single.n_params == 10
    assert analysis.ranked[0].hypothesis.id == "hyp-0001"


def test_failed_alignment_does_not_charge_for_parameters_nobody_fitted():
    def fails_only_in_the_alignment(model, result):
        if "phase0.lattice.a" in model.free_params and not model.background_terms:
            return dataclasses.replace(result, chi2=float("inf"), rwp=float("inf"))
        return result

    analysis = analyze_single_pattern(
        GRID, _counts(4.0), [[_inst(4.01)]],
        backend=_Scripted(fails_only_in_the_alignment), background_terms=6,
    )
    assert analysis.ranked[0].hypothesis.metrics.n_params == 10


def test_a_phase_submitted_at_the_scale_floor_is_still_refined():
    y = _counts(4.0)
    floor, usual = (
        analyze_single_pattern(GRID, y, [[_inst(4.01, scale=s)]], background_terms=6)
        .ranked[0].hypothesis.metrics.rwp
        for s in (1e-8, 1.0)
    )
    assert floor == pytest.approx(usual, rel=1e-3)


def test_an_absent_phase_does_not_cancel_the_alignment_of_the_others():
    freed = []

    def drops_b(model, result):
        if not model.background_terms and "phase0.lattice.a" in model.free_params:
            freed.append(model.free_params)
        if "phase1.scale" not in model.free_params:
            return result
        a, b = result.phases
        return dataclasses.replace(result, phases=(a, b.with_updates(scale=1e-8)))

    analysis = analyze_single_pattern(
        GRID, _counts(4.0), [[_inst(4.05), _inst(4.8, "B")]],
        backend=_Scripted(drops_b), background_terms=6,
    )
    assert freed and not any("phase1" in name for name in freed[0])
    report = analysis.reports["hyp-0000"]
    assert report.final_phases[0].lattice.a == pytest.approx(4.0, abs=2e-3)
    assert not any(name.startswith("phase1.lattice") for name in report.free_params)


def test_a_phase_that_vanishes_midway_does_not_stop_the_later_stages():
    def vanishes_when_its_cell_moves(model, result):
        if "phase1.lattice.a" not in model.free_params or not model.background_terms:
            return result
        runaway = model.phases[1].scale <= 1e-8
        cell = LatticeParams(9.0, 9.0, 9.0) if runaway else model.phases[1].lattice
        absent = model.phases[1].with_updates(scale=1e-8, lattice=cell)
        alone = SimulatedBackend().refine(
            dataclasses.replace(
                model,
                phases=(model.phases[0], absent),
                free_params=frozenset(n for n in model.free_params if n.startswith("phase0")),
            )
        )
        # 段が採用されるように、少しだけ良くなったことにする
        return dataclasses.replace(alone, chi2=alone.chi2 * 0.8, rwp=alone.rwp * 0.9)

    analysis = analyze_single_pattern(
        GRID, _counts(4.0), [[_inst(4.0), _inst(4.8, "B")]],
        backend=_Scripted(vanishes_when_its_cell_moves), background_terms=6,
    )
    report = analysis.reports["hyp-0000"]
    assert report.final_phases[1].scale == 1e-8
    assert not report.escalated and report.final_phases[0].scale > 1000


def test_stages_start_from_the_submitted_scale_and_the_cell_of_present_phases():
    y = _counts(4.0)
    starts = []

    def record(model, result):
        if model.background_terms and not model.free_params:
            starts.append(model.phases)
        return result

    analyze_single_pattern(
        GRID, y, [[_inst(4.05), _inst(4.8, "B")]], backend=_Scripted(record), background_terms=6
    )
    present, absent = starts[0]
    assert present.lattice.a == pytest.approx(4.0, abs=2e-3) and absent.lattice.a == 4.8
    assert present.scale == absent.scale == 1.0


def test_small_scales_are_not_called_vanished():
    from tsumugin.backends.base import vanished_phases

    engine = SimulatedBackend()
    assert vanished_phases(engine, [_inst(4.0, scale=3e-8), _inst(4.0, scale=1e-8)]) == (1,)
    assert vanished_phases(_NoBackground(), [_inst(4.0, scale=0.0)]) == ()


def test_export_says_the_background_is_not_included(monkeypatch, tmp_path):
    from tsumugin.mcp import tools

    monkeypatch.setattr(tools, "_export_gpx", lambda path, *a, **kw: str(path))
    for terms, said in ((None, True), (0, False)):
        _, after = _submit(
            build_session("simulated"), _counts(4.0), [[_p(4.0, "A")]], background_terms=terms
        )
        out = tools.export_gpx(after, str(tmp_path / "x.gpx"), "hyp-0000")
        assert any("背景" in w for w in out["warnings"]) is said


# ---------------------------------------------------------------------------
# 確認待ち
# ---------------------------------------------------------------------------


def test_escalations_are_queued_at_submission():
    session = build_session("simulated")
    out, after = _submit(session, _counts(4.0, 5.3), [[_p(4.0, "A")], [_p(4.4, "B")]])
    queue = list_review_queue(after)
    assert [it["reason"] for it in queue["items"]] == out["escalations"] == ["unknown_phase"]
    item = queue["items"][0]
    assert out["review_items"] == [item["item_id"]]
    assert item["hypothesis_id"] == "hyp-0000" and item["submission"] == 1
    assert "A" in item["detail"] and "Rwp" in item["detail"]
    assert queue["current_submission"] == 1
    json.dumps([out, queue], allow_nan=False)
    assert after.ledger.verify()


def test_accepting_the_queued_hypothesis_does_not_notify_twice():
    _, after = _submit(build_session("simulated"), _counts(4.0, 5.3), [[_p(4.0, "A")], [_p(4.4, "B")]])
    accept_hypothesis(after, "hyp-0000", by="human")
    accept_hypothesis(after, "hyp-0000", by="human")
    assert list_review_queue(after)["total_count"] == 1
    # 積んだものと違う仮説の採択は、別の確認事項になる
    accept_hypothesis(after, "hyp-0001", by="human")
    items = list_review_queue(after)["items"]
    assert [it["hypothesis_id"] for it in items] == ["hyp-0000", "hyp-0001"]
    assert "採択 hyp-0001 (B" in items[1]["detail"] and "最有力 hyp-0000 (A" in items[1]["detail"]


def test_guard_item_names_the_hypothesis_that_was_stopped():
    from tsumugin.mcp.tools import _review_details

    _, after = _submit(build_session("simulated"), _counts(4.0), [[_p(4.0, "A")]])
    result = after.search_result
    report = result.final_reports["hyp-0000"]
    stuck = dataclasses.replace(
        report,
        escalated=True,
        stage_outcomes=(dataclasses.replace(report.stage_outcomes[1], retries=2),),
    )
    result = dataclasses.replace(result, final_reports={"hyp-0000": report, "hyp-0009": stuck})
    assert "hyp-0009 (lattice_zero)" in _review_details(result, 1, [])["guard_escalated"]


def test_queue_tells_submissions_apart():
    sets = [[_p(4.0, "A")]]
    _, after = _submit(build_session("simulated"), _counts(4.0, 5.3), sets)
    out, after = _submit(after, _counts(4.0, 5.3), sets)
    queue = list_review_queue(after)
    assert [(it["submission"], it["hypothesis_id"]) for it in queue["items"]] == [
        (1, "hyp-0000"), (2, "s2-hyp-0000")
    ]
    assert queue["current_submission"] == 2 and out["review_items"] == ["rq-0001"]


def test_same_hypothesis_id_in_another_submission_is_not_a_duplicate():
    # ① を直接使うと、投入が違っても仮説 id は同じ hyp-0000 になる
    _, after = _submit(build_session("simulated"), _counts(4.0, 5.3), [[_p(4.0, "A")]])
    engine, result = after.selection, after.search_result
    assert engine.notify(result, submission=1) == ()
    assert [it.submission for it in engine.notify(result, submission=2)] == [2]


def test_all_failed_submission_is_queued_and_serializable():
    class _Failing(SimulatedBackend):
        def refine(self, model, *, max_cycles: int = 20):
            result = super().refine(model, max_cycles=max_cycles)
            return dataclasses.replace(result, chi2=float("inf"), rwp=float("inf"))

    session = dataclasses.replace(build_session("simulated"), backend=_Failing())
    out, after = _submit(session, _counts(4.0), [[_p(4.0, "A")]])
    queue = list_review_queue(after)
    assert [it["reason"] for it in queue["items"]] == out["escalations"]
    assert "失敗" in queue["items"][0]["detail"]
    json.dumps(queue, allow_nan=False)


# ---------------------------------------------------------------------------
# 実 GSAS-II と公開の実測データ
# ---------------------------------------------------------------------------

_DATA = Path(__file__).parents[2] / "docs/benchmark/testdata/m9/cateo3"


@pytest.mark.gsas
def test_real_engine_fits_the_background_of_measured_data():
    pytest.importorskip("GSASII")
    from tsumugin.autorietveld.cell_refine import _cif_cell
    from tsumugin.reference.io import load_xrdml

    def phase(name: str) -> dict:
        cif = str(_DATA / f"{name}.cif")
        cell = dict(zip("abc", (float(v) for v in _cif_cell(cif)[:3])))
        return {"phase_ref": name, "lattice": cell, "structure_ref": cif}

    x, y = load_xrdml(_DATA / "NB-LM01MO_030.XRDML")
    sets = [[phase("alpha_CaTeO3_H2O")]]
    pair = [*sets[0], phase("delta_CaTeO3")]
    fitted, after = SESSION_TRANSITIONS["submit_analysis"](
        build_session("gsasii"), x, y, [*sets, pair], kalpha2={}
    )
    plain = submit_analysis(build_session("gsasii"), x, y, sets, kalpha2={}, background_terms=0)
    # 低温側の単相フレーム。正しい相なのに、背景を合わせないと必ず all_high_r が立っていた
    assert plain["ranked"][0]["rwp"] > 50.0 and "all_high_r" in plain["escalations"]
    assert fitted["ranked"][0]["rwp"] < 25.0 and "all_high_r" not in fitted["escalations"]
    # 無い相を足すと格子の段が取り消される。そのぶん母数を少なく数えて、2 相の方を選んでいた
    one, two = (after.search_result.hypotheses[f"hyp-000{i}"].metrics for i in (0, 1))
    assert fitted["ranked"][0]["id"] == "hyp-0000" and two.n_params > one.n_params


@pytest.mark.gsas
def test_real_engine_moves_only_the_background_when_no_phase_parameter_is_free():
    pytest.importorskip("GSASII")
    from tsumugin.backends.gsasii import GSASIIBackend

    engine = GSASIIBackend()
    grid = np.arange(20.0, 80.0, 0.05)
    y = engine.simulate([_inst(4.0, scale=50.0)], grid) + 100.0 + 40.0 * T[: grid.size]
    model = RefinementModel((_inst(4.0),), frozenset(), grid, y, background_terms=6)
    # GSAS-II が既定で解放するヒストグラムのスケールが動くと、次の段の相スケールが効かなくなる
    start = engine.refine(model)
    assert start.n_params == 6
    scaled = engine.refine(dataclasses.replace(model, free_params=frozenset({"phase0.scale"})))
    assert scaled.rwp < 1.0 < start.rwp


@pytest.mark.gsas
def test_real_engine_refines_the_present_phase_next_to_an_absent_one():
    pytest.importorskip("GSASII")
    session = build_session("gsasii")
    clean = session.backend.simulate([_inst(4.0)], GRID)
    y = np.random.default_rng(0).poisson(clean / clean.max() * 3000 + 300).astype(float)
    out, after = _submit(session, y, [[_p(4.03, "A"), _p(4.6, "B")], [_p(4.03, "A")]])
    pair, single = (after.search_result.hypotheses[f"hyp-000{i}"] for i in (0, 1))
    assert pair.phases[0].lattice.a == pytest.approx(4.0, abs=1e-3)
    assert pair.metrics.rwp == pytest.approx(single.metrics.rwp, rel=0.02)
    assert out["ranked"][0]["id"] == "hyp-0001" and out["escalations"] == []


@pytest.mark.gsas
@pytest.mark.parametrize("real", [0, 1])
def test_real_engine_keeps_the_present_phase_when_both_scales_collapse(real):
    pytest.importorskip("GSASII")
    from tsumugin.backends.gsasii import GSASIIBackend

    class _BothCollapse(GSASIIBackend):
        def refine(self, model, *, max_cycles: int = 20):
            self._both = {"phase0.scale", "phase1.scale"} <= model.free_params
            return super().refine(model, max_cycles=max_cycles)

        def _read_back(self, *args):
            phases = super()._read_back(*args)
            return tuple(p.with_updates(scale=1e-12) for p in phases) if self._both else phases

    engine = _BothCollapse()
    y = engine.simulate([_inst(4.0, scale=50.0)], GRID) + 100.0
    phases = [_inst(4.6, "B"), _inst(4.6, "B")]
    phases[real] = _inst(4.0)
    free = frozenset({"phase0.scale", "phase1.scale"})
    out = engine.refine(RefinementModel(tuple(phases), free, GRID, y, background_terms=6))
    assert out.phases[real].scale > 1.0 and out.phases[1 - real].scale == 1e-12
    assert out.rwp < 1.0
