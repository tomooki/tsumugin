"""M10 相ごとの admissibility (#290) — パス比較の前に物理的にありえない相を含むフレームを外す。

実系列 (放射光 operando 180 フレーム) で crossover 選択が BIC で採っていた 3 種の「相」を決定論スタブで
再現する: 結晶子 1–3 nm で 20–60 wt% を取る相・格子が出発値から ~10% 暴走した相・有意でない少数相。
既定は OFF (旧挙動とビット同一) — ON は ``AnchorConfig(admissibility=True)``。
"""

from __future__ import annotations

import dataclasses

import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec
from tsumugin.autorietveld.validity import ValidityReport
from tsumugin.insitu.anchor.admissibility import crystallite_sizes_nm, frame_inadmissibility
from tsumugin.insitu.anchor.engine import run_anchored_sequential
from tsumugin.insitu.anchor.model import Anchor, AnchorConfig, Segment, SegmentPass
from tsumugin.insitu.anchor.select import assemble_path, select_crossover
from tsumugin.insitu.model import FrameRietveldResult, FrameSpec, SequentialRietveldResult
from tsumugin.store.ledger import Ledger

ALPHA = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
GHOST = PhaseSpec(structure_path="ghost.cif", phase_name="ghost")
CELL_A = (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)
CELL_G = (8.0, 8.0, 8.0, 90.0, 90.0, 90.0)
CFG = AnchorConfig(admissibility=True)


def _fr(j, gof, names, *, wt=None, wt_esd=None, size=None, cells=None, validity=True, failed=False):
    names = tuple(names)
    return FrameRietveldResult(
        frame_index=j, axis_value=float(j), data_path=f"f{j}.xye",
        rwp=float("inf") if failed else 10.0 * gof, gof=float("inf") if failed else gof,
        refined_cells=dict(cells) if cells is not None else {n: (CELL_A if n == "alpha" else CELL_G) for n in names},
        phase_fractions={n: 1.0 / len(names) for n in names}, phase_names=names, n_obs=2000,
        phase_weight_fractions=dict(wt or {}), phase_weight_fraction_esd=dict(wt_esd or {}),
        crystallite_size_nm=dict(size or {}), validity_passed=validity, refine_failed=failed,
    )


def _anchor(frame, specs, cells):
    return Anchor(frame_index=frame, axis_value=float(frame), phase_specs=tuple(specs),
                  refined_cells=dict(cells), rwp=9.0, gof=1.0)


def _seg(inner):
    left = _anchor(min(inner) - 1, (ALPHA,), {"alpha": CELL_A})
    right = _anchor(max(inner) + 1, (ALPHA, GHOST), {"alpha": CELL_A, "ghost": CELL_G})
    return Segment(left=left, right=right, frame_indices=tuple(inner))


def _good_two(j, gof=1.0):
    return _fr(j, gof, ("alpha", "ghost"), wt={"alpha": 0.7, "ghost": 0.3},
               wt_esd={"alpha": 0.01, "ghost": 0.01}, size={"alpha": 80.0, "ghost": 60.0})


def _ghost_two(j, gof=1.0):
    return _fr(j, gof, ("alpha", "ghost"), wt={"alpha": 0.6, "ghost": 0.4},
               wt_esd={"alpha": 0.01, "ghost": 0.01}, size={"alpha": 80.0, "ghost": 2.0})


def _one(j, gof):
    return _fr(j, gof, ("alpha",), wt={"alpha": 1.0}, wt_esd={"alpha": 0.0}, size={"alpha": 80.0})


# --- 既定と設定 ---------------------------------------------------------------------------------

def test_admissibility_is_off_by_default_with_the_issue_thresholds():
    cfg = AnchorConfig()
    assert cfg.admissibility is False
    assert (cfg.min_crystallite_size_nm, cfg.max_cell_drift, cfg.min_weight_fraction,
            cfg.significance_sigma, cfg.require_frame_validity) == (5.0, 0.05, 0.01, 3.0, False)


def test_off_judges_nothing():
    fr = _fr(1, 1.0, ("alpha", "ghost"), size={"alpha": 80.0, "ghost": 1.0})
    assert frame_inadmissibility(fr, {}, AnchorConfig()) == ()


@pytest.mark.parametrize("field,value", [
    ("min_crystallite_size_nm", -1.0), ("max_cell_drift", -0.1), ("min_weight_fraction", -0.5),
    ("significance_sigma", float("nan")),
])
def test_thresholds_are_validated(field, value):
    with pytest.raises(ValueError):
        AnchorConfig(**{field: value})


def test_thresholds_reachable_from_json():
    cfg = AnchorConfig.from_dict({"admissibility": True, "min_crystallite_size_nm": 3.0,
                                  "max_cell_drift": 0.1, "min_weight_fraction": 0.02,
                                  "significance_sigma": 2.0, "require_frame_validity": True})
    assert cfg.admissibility is True and cfg.min_crystallite_size_nm == 3.0
    assert cfg.require_frame_validity is True


# --- フレーム単位の判定 -------------------------------------------------------------------------

def test_nanometre_crystallite_is_inadmissible():
    (reason,) = frame_inadmissibility(_ghost_two(1), {"alpha": CELL_A, "ghost": CELL_G}, CFG)
    assert reason.startswith("size:ghost")


def test_size_at_threshold_and_fixed_size_are_admissible():
    assert frame_inadmissibility(_fr(1, 1.0, ("alpha",), size={"alpha": 5.0}), {}, CFG) == ()
    nano = dataclasses.replace(ALPHA, fixed_crystallite_size_nm=2.0)
    fr = _fr(1, 1.0, ("alpha",), size={"alpha": 2.0})
    assert frame_inadmissibility(fr, {}, CFG, specs={"alpha": nano}) == ()


def test_runaway_lattice_is_inadmissible():
    start = {"alpha": (10.1, 7.0, 6.0, 90.0, 95.0, 90.0)}
    fr = _fr(1, 1.0, ("alpha",), cells={"alpha": (11.1, 7.0, 6.0, 90.0, 95.0, 90.0)})
    (reason,) = frame_inadmissibility(fr, start, CFG)
    assert reason.startswith("cell_drift:alpha.a")
    ok = _fr(1, 1.0, ("alpha",), cells={"alpha": (10.4, 7.1, 6.0, 90.0, 95.0, 90.0)})
    assert frame_inadmissibility(ok, start, CFG) == ()


def test_lattice_is_judged_per_axis_against_both_anchors():
    """a が伸び b が縮む転移の途中: 各軸が両アンカーの値の範囲にあれば許容。"""
    left = {"alpha": (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)}
    right = {"alpha": (10.8, 9.2, 10.0, 90.0, 90.0, 90.0)}
    mid = _fr(1, 1.0, ("alpha",), cells={"alpha": (10.0, 9.2, 10.0, 90.0, 90.0, 90.0)})
    assert frame_inadmissibility(mid, left, CFG) != ()  # 出発アンカーだけなら外れる
    assert frame_inadmissibility(mid, left, CFG, other_cells=right) == ()
    beyond = _fr(1, 1.0, ("alpha",), cells={"alpha": (11.5, 9.2, 10.0, 90.0, 90.0, 90.0)})
    (reason,) = frame_inadmissibility(beyond, left, CFG, other_cells=right)
    assert reason.startswith("cell_drift:alpha.a") and "[10.0000, 10.8000]" in reason


def test_non_finite_lattice_is_a_drift_violation():
    fr = _fr(1, 1.0, ("alpha",), cells={"alpha": (float("nan"), 10.0, 10.0, 90.0, 90.0, 90.0)})
    (reason,) = frame_inadmissibility(fr, {"alpha": CELL_A}, CFG)
    assert reason.startswith("cell_drift:alpha.a")


def test_significance_by_esd_and_floor():
    by_esd = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.98, "ghost": 0.02},
                 wt_esd={"alpha": 0.009, "ghost": 0.009})
    (reason,) = frame_inadmissibility(by_esd, {}, CFG)
    assert reason.startswith("insignificant:ghost")
    by_floor = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.995, "ghost": 0.005},
                   wt_esd={"alpha": 0.0001, "ghost": 0.0001})
    (reason,) = frame_inadmissibility(by_floor, {}, CFG)
    assert reason.startswith("insignificant:ghost")
    ok = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.95, "ghost": 0.05},
             wt_esd={"alpha": 0.005, "ghost": 0.005})
    assert frame_inadmissibility(ok, {}, CFG) == ()
    no_esd = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.97, "ghost": 0.03},
                 wt_esd={"alpha": None, "ghost": None})
    assert frame_inadmissibility(no_esd, {}, CFG) == ()  # esd 未決定は下限だけ
    single = _fr(1, 1.0, ("alpha",), wt={"alpha": 1.0}, wt_esd={"alpha": 0.0})
    assert frame_inadmissibility(single, {}, CFG) == ()


def test_significance_is_only_for_the_named_phases():
    fr = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.995, "ghost": 0.005},
             wt_esd={"alpha": 0.001, "ghost": 0.001})
    assert frame_inadmissibility(fr, {}, CFG, significance_phases=frozenset()) == ()


def test_missing_observables_and_failed_fits_are_not_judged():
    assert frame_inadmissibility(_fr(1, 1.0, ("alpha", "ghost"), cells={}), {}, CFG) == ()
    failed = _fr(1, 1.0, ("alpha",), failed=True, size={"alpha": 1.0})
    assert frame_inadmissibility(failed, {}, CFG) == ()


def test_validity_is_opt_in():
    fr = _fr(1, 1.0, ("alpha",), validity=False)
    assert frame_inadmissibility(fr, {}, CFG) == ()
    on = dataclasses.replace(CFG, require_frame_validity=True)
    assert frame_inadmissibility(fr, {}, on) == ("validity_failed",)


def test_anchor_mode_checks_size_only():
    fr = _fr(0, 1.0, ("alpha", "ghost"), wt={"alpha": 0.995, "ghost": 0.005},
             wt_esd={"alpha": 0.001, "ghost": 0.001}, size={"alpha": 80.0, "ghost": 2.0},
             cells={"alpha": (99.0, 99.0, 99.0, 90.0, 90.0, 90.0), "ghost": CELL_G})
    (reason,) = frame_inadmissibility(fr, {"alpha": CELL_A}, CFG, anchor_frame=True)
    assert reason.startswith("size:ghost")


def test_crystallite_sizes_take_the_best_resolved_histogram():
    class Gsas:
        hap_size = {"P": {"hist0": 0.06, "hist1": 0.001}, "Q": {"hist0": float("nan")}}

    class Flat:
        crystallite_size_nm = {"X": 2.0, "Y": "bad"}

    assert crystallite_sizes_nm(Gsas()) == {"P": 60.0}
    assert crystallite_sizes_nm(Flat()) == {"X": 2.0}
    assert crystallite_sizes_nm(Flat(), ["Y"]) == {}


# --- 経路選定 -----------------------------------------------------------------------------------

def test_crossover_rejects_the_ghost_path_that_bic_prefers():
    inner = [2, 3, 4]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {j: _one(j, 2.0) for j in inner})
    bwd = SegmentPass("backward", {j: _ghost_two(j) for j in inner})
    off = select_crossover(seg, fwd, bwd, AnchorConfig())
    assert off.crossover_frame is None and off.admissibility == "" and off.rejected == ()
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.crossover_frame == 4 and choice.onset_frame is None
    assert choice.admissibility == "kept" and choice.unconverged == {}
    assert {(r["frame"], r["direction"]) for r in choice.rejected} == {(2, "backward"), (3, "backward"), (4, "backward")}
    path = assemble_path(seg, fwd, bwd, choice)
    assert all(path[j].phase_names == ("alpha",) and path[j].inadmissible == () for j in inner)


def test_crossover_keeps_a_genuine_transition():
    inner = [2, 3, 4, 5]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {2: _one(2, 1.0), 3: _one(3, 1.0), 4: _one(4, 3.0), 5: _one(5, 3.5)})
    bwd = SegmentPass("backward", {j: _good_two(j, 0.99) for j in inner})
    for cfg in (CFG, AnchorConfig()):
        choice = select_crossover(seg, fwd, bwd, cfg)
        assert choice.crossover_frame == 3 and choice.onset_frame == 4
    assert select_crossover(seg, fwd, bwd, CFG).rejected == ()


def test_frame_with_no_admissible_fit_is_marked_not_silently_taken():
    inner = [2, 3]
    seg = _seg(inner)
    runaway = {"alpha": (11.2, 11.2, 11.2, 90.0, 90.0, 90.0)}
    fwd = SegmentPass("forward", {2: _one(2, 1.0), 3: _fr(3, 2.0, ("alpha",), cells=runaway)})
    bwd = SegmentPass("backward", {2: _good_two(2, 1.5), 3: _ghost_two(3)})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.admissibility == "unconverged" and set(choice.unconverged) == {3}
    path = assemble_path(seg, fwd, bwd, choice)
    assert path[3].inadmissible and path[2].inadmissible == ()


def test_failed_fit_ranks_below_a_converged_inadmissible_fit():
    """前方 frame 1 が失敗・後方 frame 1,2 は収束したが有意でない: 失敗した fit を採らない。"""
    inner = [1, 2, 3]
    seg = _seg(inner)
    weak = dict(wt={"alpha": 0.995, "ghost": 0.005}, wt_esd={"alpha": 0.001, "ghost": 0.001})
    fwd = SegmentPass("forward", {1: _fr(1, 1.0, ("alpha",), failed=True), 2: _one(2, 2.0), 3: _one(3, 2.0)})
    bwd = SegmentPass("backward", {1: _fr(1, 1.0, ("alpha", "ghost"), **weak),
                                   2: _fr(2, 1.0, ("alpha", "ghost"), **weak), 3: _good_two(3)})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.crossover_frame is None and set(choice.unconverged) == {1, 2}


def test_rwp_per_frame_prefers_the_admissible_direction():
    seg = Segment(left=_anchor(1, (ALPHA,), {"alpha": CELL_A}), right=_anchor(3, (ALPHA,), {"alpha": CELL_A}),
                  frame_indices=(2,))
    fwd = SegmentPass("forward", {2: _fr(2, 2.0, ("alpha",), size={"alpha": 80.0})})
    bwd = SegmentPass("backward", {2: _fr(2, 1.0, ("alpha",), size={"alpha": 1.0})})
    assert assemble_path(seg, fwd, bwd, select_crossover(seg, fwd, bwd, AnchorConfig()))[2].gof == 1.0
    choice = select_crossover(seg, fwd, bwd, CFG)
    path = assemble_path(seg, fwd, bwd, choice)
    assert path[2].gof == 2.0 and path[2].inadmissible == () and choice.admissibility == "kept"


def test_single_direction_marks_inadmissible_frames():
    seg = Segment(left=_anchor(0, (ALPHA,), {"alpha": CELL_A}), right=None, frame_indices=(1, 2), one_sided=True)
    fwd = SegmentPass("forward", {1: _one(1, 1.0), 2: _fr(2, 1.0, ("alpha",), size={"alpha": 1.0})})
    choice = select_crossover(seg, fwd, SegmentPass("backward", {}), CFG)
    assert choice.admissibility == "unconverged" and set(choice.unconverged) == {2}
    path = assemble_path(seg, fwd, SegmentPass("backward", {}), choice)
    assert path[2].inadmissible and path[1].inadmissible == ()


def test_persistent_minor_phase_in_both_anchors_is_not_judged_for_significance():
    left = _anchor(1, (ALPHA, GHOST), {"alpha": CELL_A, "ghost": CELL_G})
    right = _anchor(4, (ALPHA, GHOST), {"alpha": CELL_A, "ghost": CELL_G})
    seg = Segment(left=left, right=right, frame_indices=(2, 3))
    minor = {j: _fr(j, 1.0, ("alpha", "ghost"), wt={"alpha": 0.994, "ghost": 0.006},
                    wt_esd={"alpha": 0.003, "ghost": 0.003}) for j in (2, 3)}
    choice = select_crossover(seg, SegmentPass("forward", minor), SegmentPass("backward", minor), CFG)
    assert choice.rejected == () and choice.unconverged == {}


def test_pass_uses_its_own_anchor_phase_specs():
    """右アンカーだけがサイズを固定している相: 後方パスは右アンカーの仕様で判定する。"""
    nano = dataclasses.replace(GHOST, fixed_crystallite_size_nm=2.0)
    seg = Segment(left=_anchor(1, (ALPHA, GHOST), {"alpha": CELL_A, "ghost": CELL_G}),
                  right=_anchor(3, (ALPHA, nano), {"alpha": CELL_A, "ghost": CELL_G}), frame_indices=(2,))
    fr = _ghost_two(2)
    choice = select_crossover(seg, SegmentPass("forward", {2: fr}), SegmentPass("backward", {2: fr}), CFG)
    assert {r["direction"] for r in choice.rejected} == {"forward"}


# --- エンジン・下流 -----------------------------------------------------------------------------

def _series_runner(ghost_at_anchor=False):
    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        two = len(names) == 2
        j = int(frame.axis_value)
        ghost = two and (ghost_at_anchor or j != 4)
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0 if two else 20.0, final_gof=1.0 if two else 2.0,
            refined_cells={n: (CELL_A if n == "alpha" else CELL_G) for n in names},
            validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fraction_esd={n: 0.01 for n in names},
            crystallite_size_nm={n: {"h0": 2.0 if (n == "ghost" and ghost) else 80.0} for n in names},
        )
    return runner


def _identifier(frame):
    j = int(frame.axis_value)
    return (0.9, (ALPHA,)) if j == 0 else ((0.9, (ALPHA, GHOST)) if j == 4 else (0.1, (ALPHA,)))


def _run(cfg, ghost_at_anchor=False):
    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    ledger = Ledger()
    res = run_anchored_sequential(frames, [ALPHA], runner=_series_runner(ghost_at_anchor),
                                  identifier=_identifier, cfg=cfg, ledger=ledger, save_gpx=False)
    return res, ledger


def test_engine_surfaces_rejections_and_off_leaves_the_ledger_unchanged():
    res, ledger = _run(CFG)
    assert all(res.frames[j].phase_names == ("alpha",) for j in (1, 2, 3))
    (row,) = [e.payload for e in ledger.entries if e.kind == "m10_segment_choice"]
    assert row["admissibility"] == "kept" and {r["frame"] for r in row["rejected"]} == {1, 2, 3}
    off, off_ledger = _run(AnchorConfig())
    (off_row,) = [e.payload for e in off_ledger.entries if e.kind == "m10_segment_choice"]
    assert "admissibility" not in off_row and "rejected" not in off_row
    assert all(off.frames[j].phase_names == ("alpha", "ghost") for j in (1, 2, 3))  # 旧挙動: ゴーストを採る


def test_engine_marks_an_anchor_whose_fit_is_inadmissible():
    res, ledger = _run(CFG, ghost_at_anchor=True)
    assert res.frames[4].inadmissible and res.frames[4].inadmissible[0].startswith("size:ghost")
    assert any(e.kind == "m10_anchor_inadmissible" for e in ledger.entries)
    assert any(w.startswith("anchor@4") for w in res.warnings)


def test_series_skip_unconverged_frames_and_round_trip_keeps_the_mark():
    from tsumugin.mcp.insitu_tools import _result_from_dict, seq_result_to_dict

    flagged = dataclasses.replace(_good_two(1), inadmissible=("size:ghost=2nm<5nm",))
    seq = SequentialRietveldResult(frames=(_good_two(0), flagged, _good_two(2)))
    for s in (seq, _result_from_dict(seq_result_to_dict(seq))):
        assert s.frames[1].inadmissible == ("size:ghost=2nm<5nm",)
        assert s.frames[1].crystallite_size_nm == {"alpha": 80.0, "ghost": 60.0}
        assert s.fraction_series("ghost", basis="weight")[0] == (0.0, 2.0)
        assert s.cell_series("ghost")[0] == (0.0, 2.0)


def test_engine_warns_about_unconverged_frames():
    base = _series_runner()

    def runner(frame, phases, initial_cells):
        res = base(frame, phases, initial_cells)
        if int(frame.axis_value) == 2 and len(phases) == 1:  # frame 2 は前方も非許容
            res = dataclasses.replace(res, crystallite_size_nm={"alpha": {"h0": 1.0}})
        return res

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    res = run_anchored_sequential(frames, [ALPHA], runner=runner, identifier=_identifier, cfg=CFG,
                                  save_gpx=False)
    assert res.frames[2].inadmissible
    assert any("収束せず" in w and "[2]" in w for w in res.warnings)


def test_rwp_per_frame_does_not_prefer_a_failed_fit_over_a_converged_inadmissible_one():
    seg = Segment(left=_anchor(1, (ALPHA,), {"alpha": CELL_A}), right=_anchor(3, (ALPHA,), {"alpha": CELL_A}),
                  frame_indices=(2,))
    fwd = SegmentPass("forward", {2: _fr(2, 1.0, ("alpha",), failed=True)})
    bwd = SegmentPass("backward", {2: _fr(2, 1.0, ("alpha",), size={"alpha": 1.0})})
    choice = select_crossover(seg, fwd, bwd, CFG)
    path = assemble_path(seg, fwd, bwd, choice)
    assert not path[2].refine_failed and path[2].inadmissible  # 収束した fit を採り、印を付ける
    assert choice.total_bic < float("inf")


def test_size_falls_back_to_the_width_bound_when_size_was_not_refined():
    """TOPAS の既定の段列はサイズを解かない — 代わりが無いと下限の検査が常に素通りする。"""
    from types import SimpleNamespace

    res = SimpleNamespace(
        crystallite_size_nm={"A": {"h0": 80.0}},
        width_size_bound_nm={"A": {"h0": 12.0}, "ghost": {"h0": 2.0}},
    )
    assert crystallite_sizes_nm(res) == {"A": 80.0, "ghost": 2.0}
