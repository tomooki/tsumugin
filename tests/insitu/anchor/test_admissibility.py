"""M10 相ごとの admissibility (#290) — パス比較の前に物理的にありえない相を含むフレームを外す。

実系列 (放射光 operando 180 フレーム) で crossover 選択が BIC で採っていた 3 種の「相」を
決定論スタブで再現する:

- 結晶子 1–3 nm で 20–60 wt% を取る相 (背景の合わせ残しを幅の広い山が吸う)
- 格子が出発値 (パスを始めたアンカー) から ~10% 暴走した相
- 2 wt% で有意でない相 (k·esd 以下)

どれも Rwp/BIC は良くなるので、admissibility が無いと BIC は必ずそちらを採る。
"""

from __future__ import annotations

import dataclasses

import pytest

from tsumugin.autorietveld.model import PhaseSpec
from tsumugin.insitu.anchor.admissibility import frame_inadmissibility
from tsumugin.insitu.anchor.engine import run_anchored_sequential
from tsumugin.insitu.anchor.model import Anchor, AnchorConfig, Segment, SegmentPass
from tsumugin.insitu.anchor.select import assemble_path, select_crossover
from tsumugin.insitu.model import FrameRietveldResult
from tsumugin.store.ledger import Ledger

ALPHA = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
GHOST = PhaseSpec(structure_path="ghost.cif", phase_name="ghost")
CELL_A = (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)
CELL_G = (8.0, 8.0, 8.0, 90.0, 90.0, 90.0)


def _fr(j, gof, names, *, wt=None, wt_esd=None, size=None, cells=None, validity=True,
        failed=False):
    names = tuple(names)
    return FrameRietveldResult(
        frame_index=j, axis_value=float(j), data_path=f"f{j}.xye",
        rwp=float("inf") if failed else 10.0 * gof, gof=float("inf") if failed else gof,
        refined_cells=dict(cells) if cells is not None else {n: (CELL_A if n == "alpha" else CELL_G) for n in names},
        phase_fractions={n: 1.0 / len(names) for n in names},
        phase_names=names, n_obs=2000,
        phase_weight_fractions=dict(wt or {}), phase_weight_fraction_esd=dict(wt_esd or {}),
        crystallite_size_nm=dict(size or {}),
        validity_passed=validity, refine_failed=failed,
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


def _one(j, gof):
    return _fr(j, gof, ("alpha",), wt={"alpha": 1.0}, wt_esd={"alpha": 0.0}, size={"alpha": 80.0})


# --- frame_inadmissibility: 3 種の病理を個別に ------------------------------------------------

CFG = AnchorConfig()


def test_default_thresholds_are_the_issue_criteria():
    """既定 = Issue #290 の後処理条件 (≥5 nm / >3 esd かつ >1 wt%) + 格子 5%。"""
    assert CFG.admissibility is True
    assert CFG.min_crystallite_size_nm == 5.0
    assert CFG.significance_sigma == 3.0
    assert CFG.min_weight_fraction == 0.01
    assert CFG.max_cell_drift == 0.05
    assert CFG.require_frame_validity is False


def test_nanometre_crystallite_is_inadmissible():
    fr = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.6, "ghost": 0.4},
             wt_esd={"alpha": 0.01, "ghost": 0.01}, size={"alpha": 80.0, "ghost": 2.0})
    reasons = frame_inadmissibility(fr, {"alpha": CELL_A, "ghost": CELL_G}, CFG)
    assert len(reasons) == 1 and reasons[0].startswith("size:ghost")


def test_size_at_threshold_is_admissible():
    fr = _fr(1, 1.0, ("alpha",), size={"alpha": 5.0})
    assert frame_inadmissibility(fr, {"alpha": CELL_A}, CFG) == ()


def test_fixed_crystallite_size_is_not_judged():
    """利用者が固定したサイズ (ナノ相を意図して固定) は相の採否の根拠にしない。"""
    fr = _fr(1, 1.0, ("alpha",), size={"alpha": 2.0})
    nano = dataclasses.replace(ALPHA, fixed_crystallite_size_nm=2.0)
    assert frame_inadmissibility(fr, {"alpha": CELL_A}, CFG, specs={"alpha": nano}) == ()


def test_runaway_lattice_is_inadmissible():
    """a=11.1 vs 出発値 10.1 (≈ +10%) の単斜晶 (実系列の 2 種目)。"""
    start = (10.1, 7.0, 6.0, 90.0, 95.0, 90.0)
    run = (11.1, 7.0, 6.0, 90.0, 95.0, 90.0)
    fr = _fr(1, 1.0, ("alpha",), cells={"alpha": run}, size={"alpha": 80.0})
    reasons = frame_inadmissibility(fr, {"alpha": start}, CFG)
    assert len(reasons) == 1 and reasons[0].startswith("cell_drift:alpha.a")


def test_lattice_drift_within_tolerance_is_admissible():
    start = (10.1, 7.0, 6.0, 90.0, 95.0, 90.0)
    fr = _fr(1, 1.0, ("alpha",), cells={"alpha": (10.4, 7.1, 6.0, 90.0, 95.0, 90.0)})
    assert frame_inadmissibility(fr, {"alpha": start}, CFG) == ()


def test_insignificant_minor_phase_is_inadmissible_by_esd():
    """2 wt% だが esd 0.9 wt% (< 3σ) — 実系列の 3 種目。"""
    fr = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.98, "ghost": 0.02},
             wt_esd={"alpha": 0.009, "ghost": 0.009})
    reasons = frame_inadmissibility(fr, {}, CFG)
    assert len(reasons) == 1 and reasons[0].startswith("insignificant:ghost")


def test_minor_phase_below_floor_is_inadmissible_even_with_tiny_esd():
    fr = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.995, "ghost": 0.005},
             wt_esd={"alpha": 0.0001, "ghost": 0.0001})
    reasons = frame_inadmissibility(fr, {}, CFG)
    assert len(reasons) == 1 and reasons[0].startswith("insignificant:ghost")


def test_significant_minor_phase_is_admissible():
    fr = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.95, "ghost": 0.05},
             wt_esd={"alpha": 0.005, "ghost": 0.005})
    assert frame_inadmissibility(fr, {}, CFG) == ()


def test_undetermined_esd_falls_back_to_the_floor_only():
    """esd None (多相で未決定) は k·esd を検定できない → 下限 wt% だけで判定する。"""
    fr = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.97, "ghost": 0.03},
             wt_esd={"alpha": None, "ghost": None})
    assert frame_inadmissibility(fr, {}, CFG) == ()


def test_single_phase_is_never_insignificant():
    fr = _fr(1, 1.0, ("alpha",), wt={"alpha": 1.0}, wt_esd={"alpha": 0.0})
    assert frame_inadmissibility(fr, {}, CFG) == ()


def test_missing_observables_are_not_judged():
    """サイズ・重量分率・出発格子を持たない結果は判定しない (偽陰性で経路を落とさない)。"""
    fr = _fr(1, 1.0, ("alpha", "ghost"), cells={})
    assert frame_inadmissibility(fr, {}, CFG) == ()


def test_validity_is_opt_in():
    fr = _fr(1, 1.0, ("alpha",), validity=False)
    assert frame_inadmissibility(fr, {}, CFG) == ()
    reasons = frame_inadmissibility(fr, {}, AnchorConfig(require_frame_validity=True))
    assert reasons == ("validity_failed",)


def test_switch_off_restores_old_behaviour():
    fr = _fr(1, 1.0, ("alpha", "ghost"), size={"alpha": 80.0, "ghost": 1.0})
    assert frame_inadmissibility(fr, {}, AnchorConfig(admissibility=False)) == ()


@pytest.mark.parametrize("field,value", [
    ("min_crystallite_size_nm", -1.0), ("max_cell_drift", -0.1),
    ("min_weight_fraction", -0.5), ("significance_sigma", -2.0),
    ("min_crystallite_size_nm", float("nan")),
])
def test_thresholds_are_validated(field, value):
    with pytest.raises(ValueError):
        AnchorConfig(**{field: value})


def test_thresholds_reachable_from_json():
    cfg = AnchorConfig.from_dict({"min_crystallite_size_nm": 3.0, "admissibility": False,
                                  "max_cell_drift": 0.1, "min_weight_fraction": 0.02,
                                  "significance_sigma": 2.0, "require_frame_validity": True})
    assert cfg.min_crystallite_size_nm == 3.0 and cfg.admissibility is False
    assert cfg.require_frame_validity is True


# --- select_crossover: BIC 最良のゴースト経路を棄却する ---------------------------------------

def test_crossover_rejects_ghost_path_that_bic_prefers():
    """後方 (ghost 相あり) は全フレームで BIC が大きく良いが、ghost が 2 nm → 前方を採る。"""
    inner = [2, 3, 4]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {j: _one(j, 2.0) for j in inner})
    ghosty = {j: _fr(j, 1.0, ("alpha", "ghost"), wt={"alpha": 0.6, "ghost": 0.4},
                     wt_esd={"alpha": 0.01, "ghost": 0.01}, size={"alpha": 80.0, "ghost": 2.0})
              for j in inner}
    bwd = SegmentPass("backward", ghosty)

    old = select_crossover(seg, fwd, bwd, AnchorConfig(admissibility=False))
    assert old.crossover_frame is None  # 旧挙動: 全フレーム後方 (ghost) を採る

    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.crossover_frame == 4  # 全フレーム前方
    assert choice.onset_frame is None
    assert choice.admissibility == "moved"
    assert choice.unconverged == {}
    rejected = {(r["frame"], r["direction"]) for r in choice.rejected}
    assert rejected == {(2, "backward"), (3, "backward"), (4, "backward")}
    assert all(any(x.startswith("size:ghost") for x in r["reasons"]) for r in choice.rejected)
    path = assemble_path(seg, fwd, bwd, choice)
    assert all(path[j].phase_names == ("alpha",) and path[j].inadmissible == () for j in inner)


def test_crossover_keeps_genuine_transition():
    """真の新相 (大きな結晶子・有意) は従来通り BIC で onset が決まる。"""
    inner = [2, 3, 4, 5]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {2: _one(2, 1.0), 3: _one(3, 1.0), 4: _one(4, 3.0), 5: _one(5, 3.5)})
    bwd = SegmentPass("backward", {j: _good_two(j, 0.99) for j in inner})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.crossover_frame == 3 and choice.onset_frame == 4
    assert choice.admissibility == "kept"
    assert choice.rejected == ()
    off = select_crossover(seg, fwd, bwd, AnchorConfig(admissibility=False))
    assert off.crossover_frame == 3 and off.moved_frames == () and off.admissibility == ""


def test_frame_with_no_admissible_path_is_unconverged_not_silently_best():
    """両方向とも非許容のフレームは「収束せず」として明示する (黙って BIC 最良を採らない)。"""
    inner = [2, 3]
    seg = _seg(inner)
    runaway = {"alpha": (11.2, 11.2, 11.2, 90.0, 90.0, 90.0)}
    fwd = SegmentPass("forward", {2: _one(2, 1.0), 3: _fr(3, 2.0, ("alpha",), cells=runaway)})
    bwd = SegmentPass("backward", {
        2: _good_two(2, 1.5),
        3: _fr(3, 1.0, ("alpha", "ghost"), wt={"alpha": 0.6, "ghost": 0.4},
               wt_esd={"alpha": 0.01, "ghost": 0.01}, size={"alpha": 80.0, "ghost": 1.5}),
    })
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.admissibility == "unconverged"
    assert set(choice.unconverged) == {3}
    assert choice.forced_frames == ()  # 反対側も非許容 = 許容な fit が無い
    path = assemble_path(seg, fwd, bwd, choice)
    assert path[3].inadmissible and path[2].inadmissible == ()


def test_rwp_per_frame_prefers_admissible_direction():
    """同一相集合区間でも、Rwp の良い方が非許容なら許容な方を採る。"""
    inner = [2]
    left = _anchor(1, (ALPHA,), {"alpha": CELL_A})
    right = _anchor(3, (ALPHA,), {"alpha": CELL_A})
    seg = Segment(left=left, right=right, frame_indices=(2,))
    fwd = SegmentPass("forward", {2: _fr(2, 2.0, ("alpha",), size={"alpha": 80.0})})
    bwd = SegmentPass("backward", {2: _fr(2, 1.0, ("alpha",), size={"alpha": 1.0})})
    choice = select_crossover(seg, fwd, bwd, CFG)
    path = assemble_path(seg, fwd, bwd, choice)
    assert path[2].gof == 2.0 and path[2].inadmissible == ()
    assert choice.admissibility == "moved"
    assert inner == [2]


def test_single_direction_flags_inadmissible_frames():
    left = _anchor(0, (ALPHA,), {"alpha": CELL_A})
    seg = Segment(left=left, right=None, frame_indices=(1, 2), one_sided=True)
    fwd = SegmentPass("forward", {1: _one(1, 1.0), 2: _fr(2, 1.0, ("alpha",), size={"alpha": 1.0})})
    choice = select_crossover(seg, fwd, SegmentPass("backward", {}), CFG)
    assert choice.admissibility == "unconverged" and set(choice.unconverged) == {2}
    path = assemble_path(seg, fwd, SegmentPass("backward", {}), choice)
    assert path[2].inadmissible and path[1].inadmissible == ()


def test_lattice_drift_is_measured_from_the_segment_anchors():
    """後方パスの格子は右アンカー、前方は左アンカーから測る (出発値)。"""
    inner = [2]
    seg = _seg(inner)
    # 後方パスの ghost 相: 右アンカーの 8.0 → 8.9 (+11%)
    drifted = _fr(2, 1.0, ("alpha", "ghost"), wt={"alpha": 0.7, "ghost": 0.3},
                  wt_esd={"alpha": 0.01, "ghost": 0.01},
                  cells={"alpha": CELL_A, "ghost": (8.9, 8.9, 8.9, 90.0, 90.0, 90.0)})
    fwd = SegmentPass("forward", {2: _one(2, 3.0)})
    choice = select_crossover(seg, fwd, SegmentPass("backward", {2: drifted}), CFG)
    assert choice.onset_frame is None
    assert any(x.startswith("cell_drift:ghost.a") for r in choice.rejected for x in r["reasons"])


# --- engine: ledger / warnings / appearances --------------------------------------------------

def test_engine_surfaces_rejections_in_ledger_and_warnings():
    """不採用理由は ledger (m10_segment_choice) と系列 warnings に残り、ghost は appearance にならない。"""
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        two = len(names) == 2
        j = int(frame.axis_value)
        ghost_frame = two and j != 4
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0 if two else 20.0, final_gof=1.0 if two else 2.0,
            refined_cells={n: (CELL_A if n == "alpha" else CELL_G) for n in names},
            validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fraction_esd={n: 0.01 for n in names},
            crystallite_size_nm={n: {"h0": 2.0 if (n == "ghost" and ghost_frame) else 80.0}
                                 for n in names},
        )

    from tsumugin.insitu.model import FrameSpec

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]

    def identifier(frame):
        j = int(frame.axis_value)
        if j == 0:
            return (0.9, (ALPHA,))
        if j == 4:
            return (0.9, (ALPHA, GHOST))
        return (0.1, (ALPHA,))

    ledger = Ledger()
    res = run_anchored_sequential(frames, [ALPHA], runner=runner, identifier=identifier,
                                  cfg=AnchorConfig(), ledger=ledger, save_gpx=False)
    for j in (1, 2, 3):
        assert res.frames[j].phase_names == ("alpha",)
    choices = [e.payload for e in ledger.entries if e.kind == "m10_segment_choice"]
    assert choices and choices[0]["admissibility"] == "moved"
    assert {r["frame"] for r in choices[0]["rejected"]} == {1, 2, 3}
    assert any("admissibility" in w and "#290" in w for w in res.warnings)


def test_unconverged_frames_are_not_evidence_of_a_new_phase():
    """「収束せず」のフレームを新相の出現 (appearance) の根拠にしない。"""
    from tsumugin.insitu.anchor.engine import _collect_appearances

    flagged = dataclasses.replace(_good_two(1), inadmissible=("size:ghost=2nm<5nm",))
    frames = (_one(0, 1.0), flagged, _good_two(2))
    apps = _collect_appearances(frames, (), frozenset({"alpha"}), {})
    assert [(a.phase_name, a.frame_index) for a in apps] == [("ghost", 2)]


# --- /code-review 第 1 巡 ----------------------------------------------------------------------

@pytest.mark.parametrize("field", ["min_weight_fraction", "max_cell_drift"])
def test_percent_instead_of_fraction_is_rejected(field):
    """1 wt% のつもりで 1 を渡すと全多相フレームが無効になる — 黙って受けない。"""
    with pytest.raises(ValueError, match="分率"):
        AnchorConfig(**{field: 1.0})


def test_lattice_within_tolerance_of_the_other_anchor_is_admissible():
    """区間内で正当に伸びた格子は出発アンカーから 5% 超でも、反対側のアンカーに近ければ許容。"""
    fr = _fr(1, 1.0, ("alpha",), cells={"alpha": (10.9, 10.0, 10.0, 90.0, 90.0, 90.0)})
    far_end = {"alpha": (11.0, 10.0, 10.0, 90.0, 90.0, 90.0)}
    assert frame_inadmissibility(fr, {"alpha": CELL_A}, CFG) != ()
    assert frame_inadmissibility(fr, {"alpha": CELL_A}, CFG, other_cells=far_end) == ()


def test_forced_unconverged_frame_is_not_called_both_bad():
    """crossover 1 回の制約で許容な側を採れなかったフレームは「両方とも非許容」と言わない。"""
    inner = [1, 2, 3]
    seg = _seg(inner)
    ghost = dict(wt={"alpha": 0.6, "ghost": 0.4}, wt_esd={"alpha": 0.01, "ghost": 0.01},
                 size={"alpha": 80.0, "ghost": 1.5})
    fwd = SegmentPass("forward", {1: _fr(1, 1.0, ("alpha",), size={"alpha": 1.0}),
                                  2: _one(2, 1.0), 3: _one(3, 1.0)})
    bwd = SegmentPass("backward", {1: _good_two(1, 1.0), 2: _good_two(2, 1.0),
                                   3: _fr(3, 1.0, ("alpha", "ghost"), **ghost)})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.admissibility == "unconverged" and len(choice.unconverged) == 1
    (j,) = choice.unconverged
    assert choice.nofit_frames == () and choice.forced_frames == (j,)  # 反対側は許容だった


def test_rwp_per_frame_reports_moved_frames_even_when_unconverged():
    """「収束せず」があっても、admissibility が動かしたフレームは moved_frames に残る。"""
    left = _anchor(1, (ALPHA,), {"alpha": CELL_A})
    right = _anchor(4, (ALPHA,), {"alpha": CELL_A})
    seg = Segment(left=left, right=right, frame_indices=(2, 3))
    fwd = SegmentPass("forward", {2: _fr(2, 2.0, ("alpha",), size={"alpha": 80.0}),
                                  3: _fr(3, 1.0, ("alpha",), size={"alpha": 1.0})})
    bwd = SegmentPass("backward", {2: _fr(2, 1.0, ("alpha",), size={"alpha": 1.0}),
                                   3: _fr(3, 2.0, ("alpha",), size={"alpha": 1.0})})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.admissibility == "unconverged" and set(choice.unconverged) == {3}
    assert choice.moved_frames == (2,)
    assert choice.directions == {2: "forward", 3: "forward"}


def test_bic_moved_frames_are_those_between_raw_and_admissible_crossover():
    inner = [2, 3, 4]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {j: _one(j, 2.0) for j in inner})
    bwd = SegmentPass("backward", {j: _fr(j, 1.0, ("alpha", "ghost"), wt={"alpha": 0.6, "ghost": 0.4},
                                          wt_esd={"alpha": 0.01, "ghost": 0.01},
                                          size={"alpha": 80.0, "ghost": 2.0}) for j in inner})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.moved_frames == (2, 3, 4)


def _series_runner(ghost_at_anchor=False, ghost_inner=True):
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        two = len(names) == 2
        j = int(frame.axis_value)
        ghost_frame = two and (ghost_at_anchor if j == 4 else ghost_inner)
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0 if two else 20.0, final_gof=1.0 if two else 2.0,
            refined_cells={n: (CELL_A if n == "alpha" else CELL_G) for n in names},
            validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fraction_esd={n: 0.01 for n in names},
            crystallite_size_nm={n: {"h0": 2.0 if (n == "ghost" and ghost_frame) else 80.0}
                                 for n in names},
        )
    return runner


def _identifier(frame):
    j = int(frame.axis_value)
    if j == 0:
        return (0.9, (ALPHA,))
    if j == 4:
        return (0.9, (ALPHA, GHOST))
    return (0.1, (ALPHA,))


def test_anchor_frame_with_a_ghost_is_flagged():
    """アンカーの相集合に入ったゴーストは区間側では見えない → アンカーフレーム自身に印を付ける。"""
    from tsumugin.insitu.model import FrameSpec

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    ledger = Ledger()
    res = run_anchored_sequential(frames, [ALPHA], runner=_series_runner(ghost_at_anchor=True),
                                  identifier=_identifier, ledger=ledger, save_gpx=False)
    assert res.frames[4].inadmissible and res.frames[4].inadmissible[0].startswith("size:ghost")
    assert res.frames[0].inadmissible == ()
    assert any(e.kind == "m10_anchor_inadmissible" for e in ledger.entries)
    ghost = [a for a in res.appearances if a.phase_name == "ghost"]
    assert all(a.evidence.get("unconverged") is True for a in ghost)  # 出現は「収束せず」の印付きでだけ
    assert any(w.startswith("anchor@4") and "#290" in w for w in res.warnings)


def test_series_consumers_skip_unconverged_frames():
    """「収束せず」のフレームは格子/分率の系列 (転移推定の入力) に入らない。往復でも落ちない。"""
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.parametric import pseudo_variable_series
    from tsumugin.mcp.insitu_tools import _result_from_dict, seq_result_to_dict

    flagged = dataclasses.replace(_good_two(1), inadmissible=("size:ghost=2nm<5nm",))
    seq = SequentialRietveldResult(frames=(_good_two(0), flagged, _good_two(2)))
    for s in (seq, _result_from_dict(seq_result_to_dict(seq))):
        assert s.frames[1].inadmissible == ("size:ghost=2nm<5nm",)
        assert s.fraction_series("ghost", basis="weight")[0] == (0.0, 2.0)
        assert s.cell_series("ghost")[0] == (0.0, 2.0)
        assert pseudo_variable_series(s, "ghost", lambda c: c[0])[0] == (0.0, 2.0)


def test_unconverged_onset_frame_is_not_reported_as_the_appearance():
    """crossover の onset が「収束せず」のフレームなら、appearance はそこを onset にしない。"""
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport
    from tsumugin.insitu.model import FrameSpec

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        two = len(names) == 2
        j = int(frame.axis_value)
        # frame 1 は前方 (alpha のみ) も後方 (alpha+ghost) も 1 nm の相を含む = 両方とも非許容
        size = {n: (1.0 if j == 1 and (n == "ghost" or not two) else 80.0) for n in names}
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0 if two else 20.0, final_gof=1.0 if two else 2.0,
            refined_cells={n: (CELL_A if n == "alpha" else CELL_G) for n in names},
            validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fraction_esd={n: 0.01 for n in names},
            crystallite_size_nm={n: {"h0": v} for n, v in size.items()},
        )

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    res = run_anchored_sequential(frames, [ALPHA], runner=runner, identifier=_identifier,
                                  save_gpx=False)
    assert res.frames[1].inadmissible and "ghost" in res.frames[1].phase_names
    ghost = [a for a in res.appearances if a.phase_name == "ghost"]
    assert ghost and ghost[0].frame_index == 2
    assert ghost[0].evidence["onset_from_crossover"] is False  # bic の onset (1) から送った


# --- /code-review 第 2 巡 ----------------------------------------------------------------------

def test_anisotropic_mid_transition_frame_is_admissible():
    """a が伸び b が縮む転移の途中: 各軸は両アンカーの間にある → 許容 (片方のアンカーとは全軸で遠い)。"""
    left = {"alpha": (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)}
    right = {"alpha": (10.8, 9.2, 10.0, 90.0, 90.0, 90.0)}
    fr = _fr(1, 1.0, ("alpha",), cells={"alpha": (10.0, 9.2, 10.0, 90.0, 90.0, 90.0)})
    assert frame_inadmissibility(fr, left, CFG, other_cells=right) == ()
    beyond = _fr(1, 1.0, ("alpha",), cells={"alpha": (11.5, 9.2, 10.0, 90.0, 90.0, 90.0)})
    (reason,) = frame_inadmissibility(beyond, left, CFG, other_cells=right)
    assert reason.startswith("cell_drift:alpha.a") and "[10.0000, 10.8000]" in reason


def test_missing_weight_fraction_is_not_judged_but_a_diverged_one_is():
    """欄が無い (算出していない) なら判定しない。欄があって非有限 (発散) なら有意でないとみなす。"""
    missing = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.9}, wt_esd={"alpha": 0.01})
    assert frame_inadmissibility(missing, {}, CFG) == ()
    diverged = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.9, "ghost": float("nan")},
                   wt_esd={"alpha": 0.01, "ghost": None})
    (reason,) = frame_inadmissibility(diverged, {}, CFG)
    assert reason.startswith("insignificant:ghost")


def test_single_direction_unconverged_is_not_called_forced():
    """片方向区間には反対側の fit が無い → 「許容な側を採れなかった」と言わない。"""

    left = _anchor(0, (ALPHA,), {"alpha": CELL_A})
    seg = Segment(left=left, right=None, frame_indices=(1,), one_sided=True)
    fwd = SegmentPass("forward", {1: _fr(1, 1.0, ("alpha",), size={"alpha": 1.0})})
    choice = select_crossover(seg, fwd, SegmentPass("backward", {}), CFG)
    assert choice.forced_frames == ()
    assert choice.nofit_frames == (1,)


def test_assemble_path_follows_recorded_directions_or_the_legacy_rule():
    """方向の記録があればそれに従い (欠けは KeyError)、記録が無い (手で組んだ/旧版) なら旧規則。"""
    from tsumugin.insitu.anchor.model import CrossoverChoice

    seg = Segment(left=_anchor(1, (ALPHA,), {}), right=_anchor(3, (ALPHA,), {}), frame_indices=(2, 4))
    fwd = SegmentPass("forward", {2: _one(2, 2.0), 4: _one(4, 2.0)})
    bwd = SegmentPass("backward", {2: _one(2, 1.0), 4: _one(4, 1.0)})
    legacy = assemble_path(seg, fwd, bwd, CrossoverChoice(None, 0.0, reason="rwp_per_frame"))
    assert legacy[2].gof == 1.0 and legacy[4].gof == 1.0
    with pytest.raises(KeyError):
        assemble_path(seg, fwd, bwd, CrossoverChoice(None, 0.0, reason="rwp_per_frame",
                                                     directions={2: "forward"}))
    assert hash(CrossoverChoice(None, 0.0, directions={2: "forward"})) is not None


def test_other_phase_violation_keeps_this_phase_lattice():
    """少数相が有意でないだけなら主相の格子は決まっている — 格子系列から落とさない。分率は落とす。"""
    from tsumugin.insitu.model import SequentialRietveldResult

    flagged = dataclasses.replace(_good_two(1), inadmissible=("insignificant:ghost=0.80%wt<=floor 1.00%wt",))
    seq = SequentialRietveldResult(frames=(_good_two(0), flagged, _good_two(2)))
    assert seq.cell_series("alpha")[0] == (0.0, 1.0, 2.0)
    assert seq.cell_series("ghost")[0] == (0.0, 2.0)
    assert seq.fraction_series("alpha", basis="weight")[0] == (0.0, 2.0)
    whole = dataclasses.replace(_good_two(1), inadmissible=("validity_failed",))
    assert not whole.phase_usable("alpha") and not whole.usable


def test_phaseset_and_repair_ignore_unconverged_frames():
    """「収束せず」のゴースト相を相集合の和に入れない・修復の種にしない。"""
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import suggest_phase_set_completion
    from tsumugin.insitu.repair import _nearest_good

    ghost = dataclasses.replace(_good_two(1), inadmissible=("size:ghost=2nm<5nm",))
    seq = SequentialRietveldResult(frames=(_one(0, 1.0), ghost, _one(2, 1.0)))
    report = suggest_phase_set_completion(seq)
    assert report.is_complete
    assert _nearest_good(seq.frames, 2, -1, set()).frame_index == 0


def test_phaseset_detectors_skip_unconverged_frames():
    """張り付き・凍結の検出器は「収束せず」のフレームも見る —
    admissibility は fit を変えないので、「収束せず」のフレームも次のフレームの実際の種である。"""
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import (
        flag_frozen_fraction_frames,
        flag_nonmonotonic_fraction,
        flag_seed_pinned_frames,
    )

    def two(j, g):
        fr = _good_two(j)
        return dataclasses.replace(fr, phase_fractions={"alpha": 1.0 - g, "ghost": g})

    bad = ("size:ghost=2nm<5nm",)
    pinned = dataclasses.replace(two(1, 0.5), inadmissible=bad)
    seq = SequentialRietveldResult(frames=(two(0, 0.3), pinned, two(2, 0.35)))
    assert flag_seed_pinned_frames(seq).flagged  # 「収束せず」でも張り付きは報告する (修復の手掛かり)
    frozen = dataclasses.replace(two(1, 0.3), inadmissible=bad)
    seq = SequentialRietveldResult(frames=(two(0, 0.3), frozen, two(2, 0.35)))
    assert flag_frozen_fraction_frames(seq).flagged  # frame 1 は frame 0 の値のまま = 凍結
    zig = [two(0, 0.1), dataclasses.replace(two(1, 0.6), inadmissible=bad), two(2, 0.12),
           dataclasses.replace(two(3, 0.7), inadmissible=bad), two(4, 0.14)]
    report = flag_nonmonotonic_fraction(SequentialRietveldResult(frames=tuple(zig)), "ghost")
    # 振動の検出器は fractions をフレームと 1:1 に返す契約なので「収束せず」も落とさない
    # (③ が値をフレームへ対応付ける)。そのフレームは inadmissible で既に可視。
    assert len(report.fractions) == len(zig)


# --- /code-review 第 3 巡 ----------------------------------------------------------------------

def test_persistent_minor_phase_in_both_anchors_is_not_judged_for_significance():
    """両アンカーが確定した 0.6 wt% の不純物は有意性で落とさない (落とすと全フレームが収束せず)。"""
    left = _anchor(1, (ALPHA, GHOST), {"alpha": CELL_A, "ghost": CELL_G})
    right = _anchor(4, (ALPHA, GHOST), {"alpha": CELL_A, "ghost": CELL_G})
    seg = Segment(left=left, right=right, frame_indices=(2, 3))
    minor = {j: _fr(j, 1.0, ("alpha", "ghost"), wt={"alpha": 0.994, "ghost": 0.006},
                    wt_esd={"alpha": 0.003, "ghost": 0.003}) for j in (2, 3)}
    choice = select_crossover(seg, SegmentPass("forward", minor), SegmentPass("backward", minor), CFG)
    assert choice.rejected == () and choice.unconverged == {}


def test_contested_phase_is_still_judged_for_significance():
    """区間の争点の相 (片方のアンカーにしか無い) は有意性で検める。"""
    inner = [2]
    seg = _seg(inner)
    weak = _fr(2, 1.0, ("alpha", "ghost"), wt={"alpha": 0.995, "ghost": 0.005},
               wt_esd={"alpha": 0.001, "ghost": 0.001})
    choice = select_crossover(seg, SegmentPass("forward", {2: _one(2, 2.0)}),
                              SegmentPass("backward", {2: weak}), CFG)
    assert any(x.startswith("insignificant:ghost") for r in choice.rejected for x in r["reasons"])


def test_anchor_is_not_judged_for_significance():
    from tsumugin.insitu.anchor.engine import _anchor_frame_result, _anchor_inadmissibility

    a = Anchor(frame_index=0, axis_value=0.0, phase_specs=(ALPHA, GHOST),
               refined_cells={"alpha": CELL_A, "ghost": CELL_G}, rwp=9.0, gof=1.0,
               phase_weight_fractions={"alpha": 0.995, "ghost": 0.005},
               phase_weight_fraction_esd={"alpha": 0.001, "ghost": 0.001},
               crystallite_size_nm={"alpha": 80.0, "ghost": 80.0})
    assert _anchor_inadmissibility(a, _anchor_frame_result(a), CFG) == ()
    small = dataclasses.replace(a, crystallite_size_nm={"alpha": 80.0, "ghost": 2.0})
    assert _anchor_inadmissibility(small, _anchor_frame_result(small), CFG)[0].startswith("size:ghost")


def test_failed_refinement_is_not_an_admissibility_violation():
    failed = _fr(1, 1.0, ("alpha",), failed=True, size={"alpha": 1.0})
    assert frame_inadmissibility(failed, {}, CFG) == ()


def test_non_finite_lattice_is_a_drift_violation():
    fr = _fr(1, 1.0, ("alpha",), cells={"alpha": (float("nan"), 10.0, 10.0, 90.0, 90.0, 90.0)})
    (reason,) = frame_inadmissibility(fr, {"alpha": CELL_A}, CFG)
    assert reason.startswith("cell_drift:alpha.a")


def test_phase_usable_matches_phase_names_exactly():
    fr = dataclasses.replace(
        _fr(1, 1.0, ("Fe", "Fe.bcc")), inadmissible=("cell_drift:Fe.bcc.a=3.1 vs anchors 2.87 (tol 5%)",)
    )
    assert fr.phase_usable("Fe") and not fr.phase_usable("Fe.bcc")
    # 相名の一方が他方の接頭辞 + "=" でも最長一致で帰属させる
    amb = dataclasses.replace(_fr(1, 1.0, ("A=B", "A")), inadmissible=("size:A=B=2nm<5nm",))
    assert amb.phase_usable("A") and not amb.phase_usable("A=B")


def test_moved_frames_exclude_bond_gate_moves():
    from tsumugin.insitu.anchor.select import _moved_frames

    inner = [10, 11, 12, 13, 14]
    # raw=5 (全前方)、admissibility が 3 へ、結合ゲートが 4 へ戻した → 方向が変わったのは inner[4] だけ
    assert _moved_frames(inner, 5, 3, 4) == (14,)
    assert _moved_frames(inner, 0, 2, 2) == (10, 11)
    assert _moved_frames(inner, 2, 2, 4) == ()



def test_rwp_per_frame_prefers_converged_over_failed():
    left = _anchor(1, (ALPHA,), {"alpha": CELL_A})
    right = _anchor(3, (ALPHA,), {"alpha": CELL_A})
    seg = Segment(left=left, right=right, frame_indices=(2,))
    fwd = SegmentPass("forward", {2: _fr(2, 1.0, ("alpha",), size={"alpha": 1.0})})
    bwd = SegmentPass("backward", {2: _fr(2, 1.0, ("alpha",), failed=True)})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.directions == {2: "forward"} and choice.forced_frames == ()



def test_pass_uses_its_own_anchor_phase_specs():
    """右アンカーだけがサイズを固定している相: 後方パスの判定は右アンカーの仕様で (左の仕様で落とさない)。"""
    nano = dataclasses.replace(GHOST, fixed_crystallite_size_nm=2.0)
    left = _anchor(1, (ALPHA, GHOST), {"alpha": CELL_A, "ghost": CELL_G})
    right = _anchor(3, (ALPHA, nano), {"alpha": CELL_A, "ghost": CELL_G})
    seg = Segment(left=left, right=right, frame_indices=(2,))
    fr = _fr(2, 1.0, ("alpha", "ghost"), wt={"alpha": 0.7, "ghost": 0.3},
             wt_esd={"alpha": 0.01, "ghost": 0.01}, size={"alpha": 80.0, "ghost": 2.0})
    choice = select_crossover(seg, SegmentPass("forward", {2: fr}), SegmentPass("backward", {2: fr}), CFG)
    assert {r["direction"] for r in choice.rejected} == {"forward"}


def test_oscillation_and_discontinuity_ignore_unconverged_fractions():
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import flag_nonmonotonic_fraction
    from tsumugin.insitu.repair import detect_discontinuities

    def two(j, g, bad=False):
        fr = dataclasses.replace(_good_two(j), phase_fractions={"alpha": 1.0 - g, "ghost": g})
        return dataclasses.replace(fr, inadmissible=("size:ghost=2nm<5nm",)) if bad else fr

    zig = (two(0, 0.1), two(1, 0.6, True), two(2, 0.12), two(3, 0.7, True), two(4, 0.14))
    seq = SequentialRietveldResult(frames=zig)
    report = flag_nonmonotonic_fraction(seq, "ghost", min_amplitude=0.05, max_turning_points=0)
    assert len(report.fractions) == 5 and report.turning_points == 0
    assert not any("fraction_deviation" in d.reasons for d in detect_discontinuities(seq))


# --- /code-review 第 5 巡 ----------------------------------------------------------------------

def test_admissibility_does_not_change_the_fits():
    """admissibility は経路の選択と印だけを変え、パスの fit (warm-start の連鎖) は変えない。"""
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport
    from tsumugin.insitu.model import FrameSpec

    def run(cfg):
        calls = []

        def runner(frame, phases, initial_cells):
            j = int(frame.axis_value)
            names = tuple(p.phase_name for p in phases)
            calls.append((j, names, tuple(sorted((k, tuple(v)) for k, v in (initial_cells or {}).items()))))
            cell = (11.5, 11.5, 11.5, 90.0, 90.0, 90.0) if j == 2 else CELL_A
            return AutoRietveldResult(
                stage_results=(), final_rwp=10.0, final_gof=1.0,
                refined_cells={n: (cell if n == "alpha" else CELL_G) for n in names},
                validity=ValidityReport(passed=True), n_obs=2000,
                phase_fractions={n: 1.0 / len(names) for n in names},
                crystallite_size_nm={n: {"h0": 1.0 if j == 3 else 80.0} for n in names},
            )

        frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
        run_anchored_sequential(frames, [ALPHA], runner=runner, identifier=_identifier, cfg=cfg,
                                save_gpx=False)
        return calls

    assert run(CFG) == run(AnchorConfig(admissibility=False))


def test_phase_onset_is_recorded_where_the_appearance_is():
    """crossover の onset が「収束せず」で送られたとき、送った先を ledger/② に残す (appearances と一致)。"""
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport
    from tsumugin.insitu.model import FrameSpec

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        two = len(names) == 2
        j = int(frame.axis_value)
        size = {n: (1.0 if j == 1 and (n == "ghost" or not two) else 80.0) for n in names}
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0 if two else 20.0, final_gof=1.0 if two else 2.0,
            refined_cells={n: (CELL_A if n == "alpha" else CELL_G) for n in names},
            validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fraction_esd={n: 0.01 for n in names},
            crystallite_size_nm={n: {"h0": v} for n, v in size.items()},
        )

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    ledger = Ledger()
    res = run_anchored_sequential(frames, [ALPHA], runner=runner, identifier=_identifier,
                                  ledger=ledger, save_gpx=False)
    (row,) = [e.payload for e in ledger.entries if e.kind == "m10_segment_choice"]
    assert row["onset_frame"] == 1 and row["phase_onset_frame"] == 2
    assert [a.frame_index for a in res.appearances if a.phase_name == "ghost"] == [2]


def test_appearance_is_judged_per_frame():
    """出現の根拠は相分率 (相間で正規化) なので、別の相の違反でも「収束せず」のフレームは使わない。"""
    from tsumugin.insitu.anchor.engine import _collect_appearances

    other = dataclasses.replace(_good_two(1), inadmissible=("size:alpha=2nm<5nm",))
    failed = dataclasses.replace(_good_two(1), refine_failed=True)
    assert [a.frame_index for a in _collect_appearances((_one(0, 1.0), failed, _good_two(2)), (),
                                                        frozenset({"alpha"}), {})] == [2]
    assert [a.frame_index for a in _collect_appearances((_one(0, 1.0), failed, _good_two(2)), (),
                                                        frozenset({"alpha"}), {},
                                                        skip_unusable=False)] == [1]  # 旧挙動 (off)
    own = dataclasses.replace(_good_two(1), inadmissible=("size:ghost=2nm<5nm",))
    assert [a.frame_index for a in _collect_appearances((_one(0, 1.0), other, _good_two(2)), (),
                                                        frozenset({"alpha"}), {})] == [2]
    assert [a.frame_index for a in _collect_appearances((_one(0, 1.0), own, _good_two(2)), (),
                                                        frozenset({"alpha"}), {})] == [2]


def test_discontinuity_skips_triples_with_unconverged_frames():
    """「収束せず」が絡む三つ組は分率の逸脱を見ない — 遠くの収束フレームまで近傍を広げると、長い
    「収束せず」の区間をまたいで転移の前後を平均してしまう。収束した三つ組は従来どおり。"""
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.repair import detect_discontinuities

    def two(j, g, bad=False):
        fr = dataclasses.replace(_good_two(j), phase_fractions={"alpha": 1.0 - g, "ghost": g})
        return dataclasses.replace(fr, inadmissible=("size:ghost=2nm<5nm",)) if bad else fr

    seq = SequentialRietveldResult(frames=(two(0, 0.1), two(1, 0.1, True), two(2, 0.6), two(3, 0.1),
                                           two(4, 0.6), two(5, 0.1)))
    flagged = {d.frame_index for d in detect_discontinuities(seq) if "fraction_deviation" in d.reasons}
    assert flagged == {3, 4}  # 2 は左隣が「収束せず」で見ない



# --- /code-review 第 6 巡 ----------------------------------------------------------------------

def test_failed_side_is_not_counted_as_an_admissibility_move():
    """同一相集合で後方が失敗: 前方を採るのは失敗の回避であって admissibility の「動き」ではない。"""
    left = _anchor(1, (ALPHA,), {"alpha": CELL_A})
    right = _anchor(3, (ALPHA,), {"alpha": CELL_A})
    seg = Segment(left=left, right=right, frame_indices=(2,))
    fwd = SegmentPass("forward", {2: _one(2, 2.0)})
    nan_fail = dataclasses.replace(_fr(2, 1.0, ("alpha",), failed=True), rwp=float("nan"))
    bwd = SegmentPass("backward", {2: nan_fail})
    on = select_crossover(seg, fwd, bwd, CFG)
    assert on.directions == {2: "forward"} and on.moved_frames == () and on.admissibility == "kept"
    off = select_crossover(seg, fwd, bwd, AnchorConfig(admissibility=False))
    assert off.moved_frames == () and off.admissibility == ""


def test_onset_is_not_moved_onto_a_failed_frame():
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport
    from tsumugin.insitu.model import FrameSpec

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        two = len(names) == 2
        j = int(frame.axis_value)
        size = {n: (1.0 if j == 1 and (n == "ghost" or not two) else 80.0) for n in names}
        failed = j == 2 and two
        return AutoRietveldResult(
            stage_results=(), final_rwp=float("inf") if failed else (10.0 if two else 20.0),
            final_gof=float("inf") if failed else (1.0 if two else 2.0),
            refined_cells={n: (CELL_A if n == "alpha" else CELL_G) for n in names},
            validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fraction_esd={n: 0.01 for n in names},
            crystallite_size_nm={n: {"h0": v} for n, v in size.items()},
        )

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(6)]

    def identifier(frame):
        j = int(frame.axis_value)
        return (0.9, (ALPHA,)) if j == 0 else ((0.9, (ALPHA, GHOST)) if j == 5 else (0.1, (ALPHA,)))

    ledger = Ledger()
    res = run_anchored_sequential(frames, [ALPHA], runner=runner, identifier=identifier,
                                  ledger=ledger, save_gpx=False)
    (row,) = [e.payload for e in ledger.entries if e.kind == "m10_segment_choice"]
    # 失敗した fit (frame 2) は経路選定で「使えない」と数えられ、onset はその先の使えるフレームになる
    assert row["phase_onset_frame"] == 3 and not res.frames[3].inadmissible
    assert [a.frame_index for a in res.appearances if a.phase_name == "ghost"] == [3]
    assert res.frames[2].phase_names == ("alpha",)  # 失敗した後方の fit を採っていない


def test_reason_phase_is_the_single_parser_for_the_reason_format():
    """書く側 (frame_inadmissibility) の全種の理由を読む側 (reason_phase) が相へ帰属できる。"""
    from tsumugin.insitu.model import reason_phase

    fr = _fr(1, 1.0, ("alpha", "ghost"), wt={"alpha": 0.995, "ghost": 0.005},
             wt_esd={"alpha": 0.001, "ghost": 0.001}, size={"alpha": 80.0, "ghost": 1.0},
             cells={"alpha": (11.5, 10.0, 10.0, 90.0, 90.0, 90.0), "ghost": CELL_G})
    reasons = frame_inadmissibility(fr, {"alpha": CELL_A}, AnchorConfig(require_frame_validity=True))
    owners = {reason_phase(r, fr.phase_names) for r in reasons}
    assert owners == {"alpha", "ghost"}
    assert reason_phase("validity_failed", fr.phase_names) is None


def test_oscillation_keeps_the_m9_handling_of_failed_frames():
    """精密化の失敗の扱いは M9 と同じ (この PR は #290 の印だけで振る舞いを変える)。"""
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import flag_nonmonotonic_fraction

    def two(j, g):
        return dataclasses.replace(_good_two(j), phase_fractions={"alpha": 1.0 - g, "ghost": g})

    failed = dataclasses.replace(_fr(2, 1.0, ("alpha", "ghost"), failed=True), phase_fractions={})
    seq = SequentialRietveldResult(frames=(two(0, 0.2), two(1, 0.3), failed, two(3, 0.4), two(4, 0.5)))
    report = flag_nonmonotonic_fraction(seq, "ghost", min_amplitude=0.05, max_turning_points=0)
    assert len(report.fractions) == 5 and report.turning_points == 2  # 旧来どおり 0.0 として数える



# --- /code-review 第 7 巡 ----------------------------------------------------------------------

def test_nanophase_is_not_exempted_by_anchor_count():
    """両アンカーが 3 nm と見ていても size を課す (系統的なゴーストもどのアンカーにも現れうるので、
    アンカーの数では真のナノ相と区別できない)。真のナノ相は固定サイズか下限の変更で扱う。"""
    from tsumugin.insitu.anchor.admissibility import nano_at_every_anchor

    def anc(frame, size):
        a = _anchor(frame, (ALPHA, GHOST), {"alpha": CELL_A, "ghost": CELL_G})
        return dataclasses.replace(a, crystallite_size_nm={"alpha": 80.0, "ghost": size})

    nano = {j: _fr(j, 1.0, ("alpha", "ghost"), wt={"alpha": 0.7, "ghost": 0.3},
                   wt_esd={"alpha": 0.01, "ghost": 0.01}, size={"alpha": 80.0, "ghost": 3.0})
            for j in (2, 3)}
    seg = Segment(left=anc(1, 3.0), right=anc(4, 3.2), frame_indices=(2, 3))
    assert nano_at_every_anchor((seg.left, seg.right), CFG) == frozenset({"ghost"})
    assert nano_at_every_anchor((anc(1, 60.0), seg.right), CFG) == frozenset()
    choice = select_crossover(seg, SegmentPass("forward", nano), SegmentPass("backward", nano), CFG)
    assert {r["direction"] for r in choice.rejected} == {"forward", "backward"}
    relaxed = AnchorConfig(min_crystallite_size_nm=2.0)
    assert select_crossover(seg, SegmentPass("forward", nano), SegmentPass("backward", nano),
                            relaxed).rejected == ()


def test_admissibility_off_reproduces_the_old_choice_with_failed_frames():
    inner = [1, 2, 3]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {1: _fr(1, 1.0, ("alpha",), failed=True), 2: _one(2, 2.0), 3: _one(3, 2.0)})
    # 全候補が失敗を含む (bic = inf) — 失敗の少ない経路へ動くのは失敗の回避であって admissibility ではない
    bwd = SegmentPass("backward", {1: _good_two(1), 2: _fr(2, 1.0, ("alpha", "ghost"), failed=True),
                                   3: _fr(3, 1.0, ("alpha", "ghost"), failed=True)})
    off = select_crossover(seg, fwd, bwd, AnchorConfig(admissibility=False))
    assert off.moved_frames == () and off.admissibility == "" and off.unconverged == {}
    on = select_crossover(seg, fwd, bwd, CFG)
    assert on.moved_frames == ()  # 失敗の回避は admissibility の「動き」ではない


def test_reason_format_lives_in_the_core_model():
    """書式は insitu.model に (M9 の消費者が M10 の実装を import しない)。全種の理由を相へ帰属できる。"""
    from tsumugin.insitu.model import phase_reason, reason_phase

    assert reason_phase(phase_reason("cell_drift", "Fe.bcc", "x", axis="a"), ("Fe", "Fe.bcc")) == "Fe.bcc"
    assert reason_phase(phase_reason("size", "A=B", "x"), ("A=B", "A")) == "A=B"
    with pytest.raises(ValueError):
        phase_reason("bogus", "A", "x")



# --- /code-review 第 8 巡 ----------------------------------------------------------------------

def test_ghost_in_a_single_anchor_is_flagged_everywhere():
    """1 つのアンカーにだけ nm 級で入った相 (ゴースト) は、そのアンカーにも区間にも size を課す。"""
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport
    from tsumugin.insitu.model import FrameSpec

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        two = len(names) == 2
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0 if two else 20.0, final_gof=1.0 if two else 2.0,
            refined_cells={n: (CELL_A if n == "alpha" else CELL_G) for n in names},
            validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fraction_esd={n: 0.01 for n in names},
            crystallite_size_nm={n: {"h0": 2.0 if n == "ghost" else 80.0} for n in names},
        )

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    res = run_anchored_sequential(frames, [ALPHA], runner=runner, identifier=_identifier, save_gpx=False)
    assert res.frames[4].inadmissible  # ゴーストを入れたアンカー
    assert all(res.frames[j].phase_names == ("alpha",) for j in (1, 2, 3))  # 区間はゴーストを採らない


def test_nanophase_in_every_anchor_is_flagged_with_guidance():
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport
    from tsumugin.insitu.model import FrameSpec

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0, final_gof=1.0, refined_cells={n: CELL_A for n in names},
            validity=ValidityReport(passed=True), n_obs=2000, phase_fractions={n: 1.0 for n in names},
            crystallite_size_nm={n: {"h0": 3.0} for n in names},
        )

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    res = run_anchored_sequential(frames, [ALPHA], runner=runner,
                                  identifier=lambda f: (0.9 if int(f.axis_value) in (0, 4) else 0.1, (ALPHA,)),
                                  save_gpx=False)
    assert all(fr.inadmissible for fr in res.frames)  # 黙って通さない
    assert any("全アンカーで結晶子サイズ" in w and "fixed_crystallite_size_nm" in w for w in res.warnings)


def test_inadmissible_round_trip_accepts_a_single_string():
    from tsumugin.mcp.insitu_tools import _inadmissible_from

    assert _inadmissible_from("size:C=2nm<5nm") == ("size:C=2nm<5nm",)  # 1 文字ずつにしない
    assert _inadmissible_from(["validity_failed"]) == ("validity_failed",)
    assert _inadmissible_from(None) == ()


def test_phase_set_completion_says_which_frames_it_did_not_look_at():
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import suggest_phase_set_completion

    ghost = dataclasses.replace(_good_two(1), inadmissible=("size:ghost=2nm<5nm",))
    report = suggest_phase_set_completion(SequentialRietveldResult(frames=(_one(0, 1.0), ghost, _one(2, 1.0))))
    assert report.is_complete and "[1]" in report.recommendation and "検査していません" in report.recommendation


# --- /code-review 第 9 巡 ----------------------------------------------------------------------

def test_later_segment_onset_does_not_override_an_earlier_appearance():
    from tsumugin.insitu.anchor.engine import _collect_appearances

    frames = (_one(0, 1.0), _good_two(1), _good_two(2))
    apps = _collect_appearances(frames, (), frozenset({"alpha"}), {"ghost": 2})
    assert [a.frame_index for a in apps] == [1]


def test_discontinuity_keeps_the_m9_handling_of_failed_frames():
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.repair import detect_discontinuities

    def two(j, g):
        return dataclasses.replace(_good_two(j), phase_fractions={"alpha": 1.0 - g, "ghost": g})

    failed = dataclasses.replace(_fr(1, 1.0, ("alpha", "ghost"), failed=True), phase_fractions={})
    seq = SequentialRietveldResult(frames=(two(0, 0.4), failed, two(2, 0.4), two(3, 0.4)))
    flagged = {d.frame_index for d in detect_discontinuities(seq) if "fraction_deviation" in d.reasons}
    assert flagged == {1, 2}  # 精密化の失敗の扱いは M9 と同じ (この PR は変えない)


def test_oscillation_reason_says_frames_were_excluded():
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import flag_nonmonotonic_fraction

    bad = dataclasses.replace(_good_two(1), inadmissible=("size:ghost=2nm<5nm",))
    seq = SequentialRietveldResult(frames=(_good_two(0), bad, dataclasses.replace(bad, frame_index=2),
                                           _good_two(3)))
    report = flag_nonmonotonic_fraction(seq, "ghost")
    assert len(report.fractions) == 4 and "2 枚を除く" in report.reason


def test_csv_row_joins_the_reasons():
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.mcp.insitu_tools import _seq_csv_header, _seq_csv_row, seq_result_to_dict

    bad = dataclasses.replace(_good_two(0), inadmissible=("size:ghost=2nm<5nm", "validity_failed"))
    fd = seq_result_to_dict(SequentialRietveldResult(frames=(bad,)))["frames"][0]
    header, row = _seq_csv_header(["alpha"]), _seq_csv_row(fd, ["alpha"])
    assert row[header.index("inadmissible")] == "size:ghost=2nm<5nm|validity_failed"


# --- /code-review 第 10 巡 ---------------------------------------------------------------------

def test_oscillation_does_not_join_frames_across_an_unconverged_block():
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import flag_nonmonotonic_fraction

    def two(j, g, bad=False):
        fr = dataclasses.replace(_good_two(j), phase_fractions={"alpha": 1.0 - g, "ghost": g})
        return dataclasses.replace(fr, inadmissible=("size:ghost=2nm<5nm",)) if bad else fr

    # 0.1→0.6 (上昇) | 収束せず | 0.1→0.2 (上昇): つなぐと 0.6→0.1 の偽の下降が turning point を作る
    frames = (two(0, 0.1), two(1, 0.6), two(2, 0.5, True), two(3, 0.5, True), two(4, 0.1), two(5, 0.2))
    report = flag_nonmonotonic_fraction(SequentialRietveldResult(frames=frames), "ghost",
                                        min_amplitude=0.05, max_turning_points=0)
    assert report.turning_points == 0 and len(report.fractions) == 6


def test_phase_set_completion_is_not_complete_when_nothing_was_checked():
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import suggest_phase_set_completion

    bad = dataclasses.replace(_good_two(0), inadmissible=("size:ghost=2nm<5nm",))
    report = suggest_phase_set_completion(SequentialRietveldResult(frames=(bad,)))
    assert not report.is_complete and "検査できるフレームがありません" in report.recommendation


def test_nano_warning_skips_phases_the_user_fixed():
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport
    from tsumugin.insitu.model import FrameSpec

    fixed = dataclasses.replace(ALPHA, fixed_crystallite_size_nm=3.0)

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0, final_gof=1.0, refined_cells={n: CELL_A for n in names},
            validity=ValidityReport(passed=True), n_obs=2000, phase_fractions={n: 1.0 for n in names},
            crystallite_size_nm={n: {"h0": 3.0} for n in names},
        )

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    res = run_anchored_sequential(frames, [fixed], runner=runner,
                                  identifier=lambda f: (0.9 if int(f.axis_value) in (0, 4) else 0.1, (fixed,)),
                                  save_gpx=False)
    assert all(fr.inadmissible == () for fr in res.frames)
    assert not any("全アンカーで結晶子サイズ" in w for w in res.warnings)


def test_flat_size_mapping_is_read_not_crashed():
    from tsumugin.insitu.anchor.admissibility import crystallite_sizes_nm

    class R:
        crystallite_size_nm = {"X": 2.0, "Y": "bad"}

    assert crystallite_sizes_nm(R()) == {"X": 2.0}


def test_phase_onset_skips_unconverged_and_absent_frames():
    """記録する onset は、使える (「収束せず」でない) かつ新相の分率 > 0 の最初の後方フレーム。"""
    from tsumugin.insitu.anchor.select import _phase_onset

    inner = [1, 2, 3, 4]
    absent = dataclasses.replace(_good_two(2), phase_fractions={"alpha": 1.0, "ghost": 0.0})
    br = {1: _good_two(1), 2: absent, 3: _good_two(3), 4: _good_two(4)}
    assert _phase_onset(inner, 0, br, {1: ("size:ghost=1nm<5nm",)}, frozenset({"ghost"})) == 3
    assert _phase_onset(inner, 0, br, {}, frozenset({"ghost"})) == 1
    failed = {**br, 3: dataclasses.replace(_good_two(3), refine_failed=True)}
    assert _phase_onset(inner, 1, failed, {}, frozenset({"ghost"})) == 4


def test_appearance_clamp_is_off_with_admissibility_off():
    from tsumugin.insitu.anchor.engine import _collect_appearances

    frames = (_one(0, 1.0), _good_two(1), _good_two(2))
    apps = _collect_appearances(frames, (), frozenset({"alpha"}), {"ghost": 2}, skip_unusable=False)
    assert [a.frame_index for a in apps] == [2]  # 旧挙動



# --- /code-review 第 11 巡 ---------------------------------------------------------------------

def test_phase_onsets_are_per_phase():
    """2 つの新相が同じ区間で違うフレームから現れる: 相ごとの onset を記録する (片方の onset を
    もう片方に流用しない)。"""
    B = PhaseSpec(structure_path="b.cif", phase_name="beta")
    left = _anchor(0, (ALPHA,), {"alpha": CELL_A})
    right = _anchor(4, (ALPHA, GHOST, B), {"alpha": CELL_A, "ghost": CELL_G, "beta": CELL_G})
    seg = Segment(left=left, right=right, frame_indices=(1, 2, 3))
    fwd = SegmentPass("forward", {j: _one(j, 3.0) for j in (1, 2, 3)})

    def three(j, g, b):
        return _fr(j, 1.0, ("alpha", "ghost", "beta"),
                   wt={"alpha": 1 - g - b, "ghost": g, "beta": b},
                   wt_esd={"alpha": 0.01, "ghost": 0.001, "beta": 0.001},
                   size={"alpha": 80.0, "ghost": 80.0, "beta": 80.0}, cells={"alpha": CELL_A, "ghost": CELL_G, "beta": CELL_G})

    bwd = SegmentPass("backward", {
        1: dataclasses.replace(three(1, 0.3, 0.0), phase_fractions={"alpha": 0.7, "ghost": 0.3, "beta": 0.0}),
        2: three(2, 0.3, 0.2), 3: three(3, 0.3, 0.3),
    })
    choice = select_crossover(seg, fwd, bwd, AnchorConfig(min_weight_fraction=0.0, significance_sigma=0.0))
    assert choice.onset_frame == 1
    assert choice.phase_onset_frames == {"beta": 2, "ghost": 1} and choice.phase_onset_frame == 1


def test_nano_helper_skips_fixed_size_phases():
    from tsumugin.insitu.anchor.admissibility import nano_at_every_anchor

    fixed = dataclasses.replace(GHOST, fixed_crystallite_size_nm=3.0)
    a = dataclasses.replace(_anchor(0, (ALPHA, fixed), {}), crystallite_size_nm={"alpha": 80.0, "ghost": 3.0})
    assert nano_at_every_anchor((a,), CFG) == frozenset()


def _two_new_phases_runner():
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        j = int(frame.axis_value)
        if len(names) == 1:
            fr = {"alpha": 1.0}
        else:  # beta は frame 2 から
            b = 0.0 if j <= 1 else 0.2
            fr = {"alpha": 0.7 - b, "ghost": 0.3, "beta": b}
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0 if len(names) > 1 else 15.0,
            final_gof=1.0 if len(names) > 1 else 3.0,
            refined_cells={n: CELL_A for n in names}, validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions=fr, phase_weight_fractions=fr,
            phase_weight_fraction_esd={n: 0.001 for n in names},
            crystallite_size_nm={n: {"h0": 80.0} for n in names},
        )
    return runner


def test_engine_records_onsets_per_phase():
    from tsumugin.insitu.model import FrameSpec

    B = PhaseSpec(structure_path="b.cif", phase_name="beta")
    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]

    def identifier(frame):
        j = int(frame.axis_value)
        return (0.9, (ALPHA,)) if j == 0 else ((0.9, (ALPHA, GHOST, B)) if j == 4 else (0.1, (ALPHA,)))

    ledger = Ledger()
    res = run_anchored_sequential(frames, [ALPHA], runner=_two_new_phases_runner(), identifier=identifier,
                                  cfg=AnchorConfig(min_weight_fraction=0.0, significance_sigma=0.0),
                                  ledger=ledger, save_gpx=False)
    (row,) = [e.payload for e in ledger.entries if e.kind == "m10_segment_choice"]
    assert row["phase_onset_frames"] == {"beta": 2, "ghost": 1}
    assert {a.phase_name: a.frame_index for a in res.appearances} == {"ghost": 1, "beta": 2}
    ev = {a.phase_name: a.evidence["onset_from_crossover"] for a in res.appearances}
    assert ev == {"ghost": True, "beta": False}  # beta は bic の onset (1) より後に現れた



# --- /code-review 第 12 巡 ---------------------------------------------------------------------



def test_oscillation_reason_says_the_series_was_split():
    from tsumugin.insitu.model import SequentialRietveldResult
    from tsumugin.insitu.phaseset import flag_nonmonotonic_fraction

    def two(j, g, bad=False):
        fr = dataclasses.replace(_good_two(j), phase_fractions={"alpha": 1.0 - g, "ghost": g})
        return dataclasses.replace(fr, inadmissible=("size:ghost=2nm<5nm",)) if bad else fr

    frames = (two(0, 0.1), two(1, 0.6), two(2, 0.3, True), two(3, 0.1), two(4, 0.6), two(5, 0.3, True),
              two(6, 0.1), two(7, 0.6))
    report = flag_nonmonotonic_fraction(SequentialRietveldResult(frames=frames), "ghost")
    assert "2 枚を除き 3 区間に切って" in report.reason and "またぐ振動は数えていません" in report.reason


def test_size_judged_is_the_single_fixed_size_rule():
    from tsumugin.insitu.anchor.admissibility import size_judged

    assert size_judged(None) and size_judged(ALPHA)
    assert not size_judged(dataclasses.replace(ALPHA, fixed_crystallite_size_nm=3.0))



# --- /code-review 第 13 巡 ---------------------------------------------------------------------

def test_phase_only_in_unconverged_frames_still_appears():
    """使えるフレームに一度も現れない新相も appearances から黙って落とさない (unconverged の印付き)。"""
    from tsumugin.insitu.anchor.engine import _collect_appearances

    bad = ("size:ghost=2nm<5nm",)
    frames = (_one(0, 1.0), dataclasses.replace(_good_two(1), inadmissible=bad),
              dataclasses.replace(_good_two(2), inadmissible=bad))
    (app,) = _collect_appearances(frames, (), frozenset({"alpha"}), {})
    assert app.phase_name == "ghost" and app.frame_index == 1 and app.evidence["unconverged"] is True


def test_validity_reason_is_frame_wide_even_for_a_phase_named_like_it():
    """相に掛かる理由は ``<種類>:<相>=`` の頭を持つので、頭の無い validity_failed は相名と一致しても帰属しない。"""
    from tsumugin.insitu.model import REASON_VALIDITY_FAILED, reason_phase

    assert reason_phase(REASON_VALIDITY_FAILED, ("validity_failed", "alpha")) is None


def test_nano_warning_needs_a_measurement_at_every_anchor():
    from tsumugin.insitu.anchor.admissibility import nano_at_every_anchor

    a = dataclasses.replace(_anchor(0, (ALPHA, GHOST), {}), crystallite_size_nm={"alpha": 80.0, "ghost": 2.0})
    b = dataclasses.replace(_anchor(9, (ALPHA, GHOST), {}), crystallite_size_nm={"alpha": 80.0})
    assert nano_at_every_anchor((a, b), CFG) == frozenset()
    assert nano_at_every_anchor((a,), CFG) == frozenset({"ghost"})


@pytest.mark.parametrize("field", ["admissibility", "require_frame_validity"])
def test_switches_must_be_bool(field):
    with pytest.raises(ValueError, match="真偽値"):
        AnchorConfig(**{field: "false"})


def test_anchor_mode_checks_size_but_not_drift_or_significance():
    fr = _fr(0, 1.0, ("alpha", "ghost"), wt={"alpha": 0.995, "ghost": 0.005},
             wt_esd={"alpha": 0.001, "ghost": 0.001}, size={"alpha": 80.0, "ghost": 2.0},
             cells={"alpha": (99.0, 99.0, 99.0, 90.0, 90.0, 90.0), "ghost": CELL_G})
    reasons = frame_inadmissibility(fr, {"alpha": CELL_A}, CFG, anchor_frame=True)
    assert len(reasons) == 1 and reasons[0].startswith("size:ghost")



# --- /code-review 第 14 巡 ---------------------------------------------------------------------

def test_monotonic_tie_break_ignores_rejected_fractions():
    from tsumugin.insitu.anchor.select import _is_monotonic

    inner = [1, 2, 3]
    fwd = {j: _one(j, 1.0) for j in inner}
    spike = dataclasses.replace(_good_two(2), phase_fractions={"alpha": 0.1, "ghost": 0.9})
    bwd = {1: dataclasses.replace(_good_two(1), phase_fractions={"alpha": 0.8, "ghost": 0.2}),
           2: spike, 3: dataclasses.replace(_good_two(3), phase_fractions={"alpha": 0.6, "ghost": 0.4})}
    assert not _is_monotonic(inner, 0, fwd, bwd, frozenset({"ghost"}))
    assert _is_monotonic(inner, 0, fwd, bwd, frozenset({"ghost"}), {}, {2: ("size:ghost=1nm<5nm",)})


def test_appearances_are_in_frame_order():
    from tsumugin.insitu.anchor.engine import _collect_appearances

    B = PhaseSpec(structure_path="b.cif", phase_name="beta")
    bad = ("size:ghost=2nm<5nm",)

    def three(j, g, b, bad_=False):
        fr = _fr(j, 1.0, ("alpha", "ghost", "beta"))
        fr = dataclasses.replace(fr, phase_fractions={"alpha": 1 - g - b, "ghost": g, "beta": b})
        return dataclasses.replace(fr, inadmissible=bad) if bad_ else fr

    frames = (_one(0, 1.0), three(1, 0.3, 0.0, True), three(2, 0.0, 0.2))
    apps = _collect_appearances(frames, (), frozenset({"alpha"}), {})
    assert [(a.phase_name, a.frame_index) for a in apps] == [("ghost", 1), ("beta", 2)]
    assert B.phase_name == "beta"


def test_reason_heads_follow_the_kinds():
    from tsumugin.insitu.model import PHASE_REASON_KINDS, phase_reason, reason_phase

    for kind in PHASE_REASON_KINDS:
        r = phase_reason(kind, "P", "x", axis="b" if kind == "cell_drift" else None)
        assert reason_phase(r, ("P",)) == "P"



# --- /code-review 第 15 巡 ---------------------------------------------------------------------

def test_failed_fit_is_ranked_below_converged_inadmissible_fits():
    """前方 frame 1 が失敗・後方 frame 1,2 は収束したが有意でない: 失敗を含む経路 (bic=inf) を採らない。"""
    inner = [1, 2, 3]
    seg = _seg(inner)
    weak = dict(wt={"alpha": 0.995, "ghost": 0.005}, wt_esd={"alpha": 0.001, "ghost": 0.001})
    fwd = SegmentPass("forward", {1: _fr(1, 1.0, ("alpha",), failed=True), 2: _one(2, 2.0), 3: _one(3, 2.0)})
    bwd = SegmentPass("backward", {1: _fr(1, 1.0, ("alpha", "ghost"), **weak),
                                   2: _fr(2, 1.0, ("alpha", "ghost"), **weak), 3: _good_two(3)})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.crossover_frame is None  # 全フレーム後方 (失敗した前方 frame 1 を採らない)
    assert choice.total_bic < float("inf") and set(choice.unconverged) == {1, 2}


def test_raw_baseline_ignores_admissibility_in_the_monotonic_tie_break():
    """後方は bic が良いが frame 1 のゴーストの分率 (0.9) で非単調。admissibility なしでも単調性の
    tie-break で s=1 を採る — admissibility の「動き」ではないので moved に出さない。"""
    inner = [1, 2]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {1: _one(1, 3.0), 2: _one(2, 3.0)})
    spike = dataclasses.replace(_fr(1, 0.5, ("alpha", "ghost"), size={"alpha": 80.0, "ghost": 1.0}),
                                phase_fractions={"alpha": 0.1, "ghost": 0.9})
    later = dataclasses.replace(_fr(2, 0.5, ("alpha", "ghost"), size={"alpha": 80.0, "ghost": 80.0}),
                                phase_fractions={"alpha": 0.7, "ghost": 0.3})
    bwd = SegmentPass("backward", {1: spike, 2: later})
    off = select_crossover(seg, fwd, bwd, AnchorConfig(bic_tie=1e9, admissibility=False))
    on = select_crossover(seg, fwd, bwd, AnchorConfig(bic_tie=1e9))
    assert off.crossover_frame == 1 and on.crossover_frame == 1
    assert on.moved_frames == ()


def test_phase_onset_frame_is_the_minimum_of_the_per_phase_onsets():
    from tsumugin.insitu.anchor.model import CrossoverChoice

    c = CrossoverChoice(None, 0.0, phase_onset_frames={"a": 5, "b": 3, "c": None})
    assert c.phase_onset_frame == 3
    assert CrossoverChoice(None, 0.0).phase_onset_frame is None



# --- /code-review 第 16 巡 ---------------------------------------------------------------------

def test_size_takes_the_best_resolved_histogram():
    """joint の低分解能バンクでサイズが下限に張り付いても、分解できるヒストグラムが健全なら落とさない。"""
    from tsumugin.insitu.anchor.admissibility import crystallite_sizes_nm

    class R:
        hap_size = {"P": {"hist0": 0.06, "hist1": 0.001}}  # µm: SXRD 60 nm / ND 1 nm (クランプ)

    assert crystallite_sizes_nm(R()) == {"P": 60.0}


def test_onset_evidence_compares_with_the_bic_crossover_onset():
    """crossover の onset (frame 1) が「収束せず」で送られたら、出現 (frame 2) は onset_from_crossover=False。"""
    from tsumugin.autorietveld.model import AutoRietveldResult
    from tsumugin.autorietveld.validity import ValidityReport
    from tsumugin.insitu.model import FrameSpec

    def runner(frame, phases, initial_cells):
        names = tuple(p.phase_name for p in phases)
        two = len(names) == 2
        j = int(frame.axis_value)
        size = {n: (1.0 if j == 1 and (n == "ghost" or not two) else 80.0) for n in names}
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0 if two else 20.0, final_gof=1.0 if two else 2.0,
            refined_cells={n: (CELL_A if n == "alpha" else CELL_G) for n in names},
            validity=ValidityReport(passed=True), n_obs=2000,
            phase_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fractions={n: 1.0 / len(names) for n in names},
            phase_weight_fraction_esd={n: 0.01 for n in names},
            crystallite_size_nm={n: {"h0": v} for n, v in size.items()},
        )

    frames = [FrameSpec(f"f{j}.xye", axis_value=float(j)) for j in range(5)]
    res = run_anchored_sequential(frames, [ALPHA], runner=runner, identifier=_identifier, save_gpx=False)
    (ghost,) = [a for a in res.appearances if a.phase_name == "ghost"]
    assert ghost.frame_index == 2 and ghost.evidence["onset_from_crossover"] is False


def test_assemble_path_follows_directions_for_every_reason():
    from tsumugin.insitu.anchor.model import CrossoverChoice

    inner = [1, 2]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {1: _one(1, 1.0), 2: _one(2, 1.0)})
    bwd = SegmentPass("backward", {1: _good_two(1), 2: _good_two(2)})
    choice = CrossoverChoice(1, 0.0, reason="bic_crossover", directions={1: "backward", 2: "forward"})
    path = assemble_path(seg, fwd, bwd, choice)
    assert path[1].phase_names == ("alpha", "ghost") and path[2].phase_names == ("alpha",)



# --- /code-review 第 17 巡 ---------------------------------------------------------------------

def test_diverged_size_is_a_violation_not_a_missing_value():
    from tsumugin.insitu.anchor.admissibility import crystallite_sizes_nm

    class R:
        crystallite_size_nm = {"G": {"h0": float("inf")}, "H": {"h0": -3.0}}

    sizes = crystallite_sizes_nm(R())
    assert set(sizes) == {"G", "H"}
    fr = _fr(1, 1.0, ("alpha", "G"), size={"alpha": 80.0, "G": sizes["G"]})
    (reason,) = frame_inadmissibility(fr, {}, CFG)
    assert reason.startswith("size:G")


def test_frame_failed_in_both_passes_does_not_blind_the_bic():
    """frame 1 が前方/後方とも失敗: 残りのフレームの bic で crossover を決める (全候補 inf にしない)。"""
    inner = [1, 2, 3]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {1: _fr(1, 1.0, ("alpha",), failed=True), 2: _one(2, 1.0), 3: _one(3, 3.0)})
    bwd = SegmentPass("backward", {1: _fr(1, 1.0, ("alpha", "ghost"), failed=True),
                                   2: _good_two(2, 1.5), 3: _good_two(3, 1.0)})
    choice = select_crossover(seg, fwd, bwd, CFG)
    assert choice.crossover_frame == 2  # frame 2 は前方 (bic 良)、frame 3 は後方 (bic 良)
    assert choice.total_bic == float("inf")  # 報告は旧来どおり (失敗を含む経路の和)



# --- /code-review 第 18 巡 ---------------------------------------------------------------------

def test_unavoidable_single_direction_failures_do_not_blind_the_bic():
    """前方が frame 1・後方が frame 3 で失敗 (どの crossover でも 1 つは失敗を含む): 残りの bic で選ぶ。
    報告する total_bic は旧来どおり (失敗を含む経路は inf)。"""
    inner = [1, 2, 3]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {1: _fr(1, 1.0, ("alpha",), failed=True), 2: _one(2, 1.0), 3: _one(3, 1.0)})
    bwd = SegmentPass("backward", {1: _good_two(1, 1.0), 2: _good_two(2, 3.0),
                                   3: _fr(3, 1.0, ("alpha", "ghost"), failed=True)})
    choice = select_crossover(seg, fwd, bwd, CFG)
    # 失敗 1 つの候補は s=0 (全後方: bwd2 が悪い) と s=3 (全前方) — 残りの bic で s=3 を採る
    #   (失敗を和から外さないと両方 inf で、順番どおり s=0 になる)
    assert choice.crossover_frame == 3
    assert choice.total_bic == float("inf")


def test_reported_monotonic_is_of_the_adopted_path():
    """frame 1 は両方向とも非許容。採用経路 (全後方) はゴーストの分率 0.9→0.3 で非単調 — 報告する
    monotonic は採用経路そのもの (選択に使った「非許容を除いた」判定ではない)。"""
    inner = [1, 2]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {1: _fr(1, 3.0, ("alpha",), size={"alpha": 1.0}), 2: _one(2, 3.0)})
    spike = dataclasses.replace(_fr(1, 0.5, ("alpha", "ghost"), size={"alpha": 80.0, "ghost": 1.0}),
                                phase_fractions={"alpha": 0.1, "ghost": 0.9})
    later = dataclasses.replace(_fr(2, 0.5, ("alpha", "ghost"), size={"alpha": 80.0, "ghost": 80.0}),
                                phase_fractions={"alpha": 0.7, "ghost": 0.3})
    choice = select_crossover(seg, fwd, SegmentPass("backward", {1: spike, 2: later}), CFG)
    assert choice.crossover_frame is None and set(choice.unconverged) == {1}
    assert choice.monotonic is False


def test_nano_warning_counts_diverged_sizes():
    from tsumugin.insitu.anchor.admissibility import nano_at_every_anchor

    a = dataclasses.replace(_anchor(0, (ALPHA, GHOST), {}), crystallite_size_nm={"alpha": 80.0, "ghost": float("nan")})
    assert nano_at_every_anchor((a,), CFG) == frozenset({"ghost"})



# --- /code-review 第 19 巡 ---------------------------------------------------------------------

def test_failed_frames_are_left_out_of_both_bic_sums():
    """前方が frame 1・後方が frame 2 で失敗。frame 1 の後方の bic を大きく変えても選択は変わらない —
    失敗したフレームは両方の和から外し、候補を同じフレーム (3) の上で比べる (片方だけ外すと、
    外したフレームの差が選択を決めてしまう)。"""
    inner = [1, 2, 3]
    seg = _seg(inner)
    fwd = SegmentPass("forward", {1: _fr(1, 1.0, ("alpha",), failed=True), 2: _one(2, 1.0), 3: _one(3, 5.0)})

    def pick(b1_gof):
        bwd = SegmentPass("backward", {1: _good_two(1, b1_gof), 2: _fr(2, 1.0, ("alpha", "ghost"), failed=True),
                                       3: _good_two(3, 1.0)})
        return select_crossover(seg, fwd, bwd, CFG).crossover_frame

    assert pick(0.2) == pick(10.0)


def test_nano_warning_is_off_without_a_floor():
    from tsumugin.insitu.anchor.admissibility import nano_at_every_anchor

    a = dataclasses.replace(_anchor(0, (ALPHA, GHOST), {}), crystallite_size_nm={"alpha": 80.0, "ghost": float("nan")})
    assert nano_at_every_anchor((a,), AnchorConfig(min_crystallite_size_nm=0.0)) == frozenset()
