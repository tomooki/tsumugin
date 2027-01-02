"""相集合の候補ごとの妥当性を、選定の記録に残すこと (#210)。

BIC は候補が物理的な所にいるかを見ない。Uiso が 10⁸ Å² まで発散した少数相を含む側が、ΔBIC で桁違いに勝つ。
選定の既定は変えず、落ちた検査を前方・後方それぞれ残し、発散した側が勝っていたら警告する。
``admissibility: true`` では発散した側は勝てない。
"""

from __future__ import annotations

import json
import math

import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec, StageResult, ValidityReport
from tsumugin.insitu import FrameSpec
from tsumugin.insitu.anchor import AnchorConfig, run_anchored_sequential
from tsumugin.insitu.anchor.admissibility import diverged_uiso
from tsumugin.insitu.model import FrameRietveldResult

A, B = PhaseSpec("a.cif", "A"), PhaseSpec("b.cif", "B")
_CELL = (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)
_BAD = ("uiso_B_0", False, "Uiso=1813926466.10909 (要 -0.0001<=U<=0.1)")


def _runner(uiso_b, *, checks=(), gof_one=3.0):
    """B の居ないフレーム (1, 2) で、A だけなら GOF が悪く、A+B なら良い runner。"""
    def run(frame, phases, cells=None, **_kw):
        names = [p.phase_name for p in phases]
        inner = frame.axis_value in (1.0, 2.0)
        two = len(names) > 1
        gof = gof_one if inner and not two else 1.0
        sick = inner and two
        failed = tuple(checks) if sick else ()
        return AutoRietveldResult(
            stage_results=(StageResult("s", 10 * gof, gof, 20 if two else 12, True),),
            final_rwp=10 * gof, final_gof=gof, refined_cells={n: _CELL for n in names}, n_obs=2000,
            validity=ValidityReport(not failed, (("lattice_A_a", True, "ok"), *failed)),
            phase_fractions={n: 1 / len(names) for n in names},
            phase_weight_fractions={n: 1 / len(names) for n in names},
            phase_n_params={n: 6 for n in names},
            atom_uiso={n: {f"{n}1": (uiso_b if sick and n == "B" else 0.01)} for n in names},
        )
    return run


def _run(runner, **cfg):
    frames = [FrameSpec(f"f{i}.xye", axis_value=float(i)) for i in range(4)]
    table = {0: (A,), 3: (A, B)}
    return run_anchored_sequential(
        frames, [A, B], runner=runner, identifier=lambda f: (1.0, table[int(f.axis_value)]) if int(f.axis_value) in table else None,
        cfg=AnchorConfig(equalize_starts=False, **cfg),
    )


def _choice(res):
    return next(e.payload for e in res.ledger.entries if e.kind == "m10_segment_choice")


def test_the_record_names_the_failed_checks_of_both_candidates_and_who_won():
    res = _run(_runner(1813926466.1, checks=(_BAD,)))
    rows = _choice(res)["validity_failures"]
    assert [(r["frame"], r["direction"], r["adopted"]) for r in rows] == [
        (1, "backward", True), (2, "backward", True)
    ]
    assert all("uiso_B_0" in r["failed"][0] and "1813926466" in r["failed"][0] for r in rows)
    assert all("uiso_B_0" in res.frames[i].validity_failures[0] for i in (1, 2))
    assert res.frames[0].validity_failures == ()
    json.dumps(rows, allow_nan=False)


def test_a_diverged_winner_is_warned_about_although_the_default_choice_is_unchanged():
    res = _run(_runner(1813926466.1, checks=(_BAD,)))
    assert [f.phase_names for f in res.frames] == [("A",), ("A", "B"), ("A", "B"), ("A", "B")]
    (text,) = [w for w in res.warnings if "#210" in w]
    assert "[1, 2]" in text and "B.B1" in text and "admissibility" in text


def test_a_mildly_unphysical_uiso_is_recorded_but_neither_warned_nor_excluded():
    """実データの正しい二相解でも軽元素の Uiso は −0.35 Å² まで外れる。発散と同じ扱いにしない。"""
    mild = ("uiso_B_0", False, "Uiso=-0.35000 (要 -0.0001<=U<=0.1)")
    res = _run(_runner(-0.35, checks=(mild,)), admissibility=True)
    assert res.frames[1].phase_names == ("A", "B") and res.frames[1].inadmissible == ()
    assert len(_choice(res)["validity_failures"]) == 2
    assert not [w for w in res.warnings if "#210" in w]


def test_with_admissibility_a_diverged_candidate_cannot_beat_a_sound_one():
    res = _run(_runner(1813926466.1, checks=(_BAD,)), admissibility=True)
    assert [f.phase_names for f in res.frames] == [("A",), ("A",), ("A",), ("A", "B")]
    rejected = _choice(res)["rejected"]
    assert {(r["frame"], r["direction"]) for r in rejected} == {(1, "backward"), (2, "backward")}
    assert rejected[0]["reasons"] == ["uiso_diverged:B.B1=1.81e+09Å²"]
    assert not [w for w in res.warnings if "#210" in w]


def _frame(**uiso):
    return FrameRietveldResult(0, 0.0, "", 1.0, 1.0, {}, {}, ("A",), atom_uiso={"A": uiso})


@pytest.mark.parametrize(
    ("value", "bad"),
    [(3.0, False), (-0.35, False), (10.0, False), (10.1, True), (-10.1, True), (math.nan, True), (math.inf, True)],
)
def test_divergence_is_far_outside_what_a_disordered_site_can_reach(value, bad):
    assert bool(diverged_uiso(_frame(O1=value), 10.0)) is bad
    assert diverged_uiso(_frame(O1=value), 0.0) == ()


def test_only_the_worst_atom_of_a_phase_is_named():
    (reason,) = diverged_uiso(_frame(O1=50.0, O2=-900.0, O3=20.0), 10.0)
    assert reason.startswith("uiso_diverged:A.O2=-900") and "3" in reason


@pytest.mark.parametrize("bad", [-1.0, math.nan, "10", True])
def test_the_limit_is_validated(bad):
    with pytest.raises(ValueError, match="max_abs_uiso"):
        AnchorConfig(max_abs_uiso=bad)
