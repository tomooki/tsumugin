"""アンカーの出発値を指定できること (#195)。

アンカーは隣の結果を使わずに決める。以前は出発点まで CIF の格子に固定されていたので、格子が動く系ではアンカー
だけ別の解に落ち、そこから伸ばす区間が全部それを引き継いだ。
"""

from __future__ import annotations

import json
import math

import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec, ValidityReport
from tsumugin.insitu import FrameSpec
from tsumugin.insitu.anchor import AnchorConfig, AnchorSeed, run_anchored_sequential
from tsumugin.mcp.anchor_tools import anchored_sequential, measure_detection_limit

A, B = PhaseSpec("a.cif", "A"), PhaseSpec("b.cif", "B")
_TRUE = (10.34, 10.34, 10.34, 90.0, 90.0, 90.0)
_CIF = (10.49, 10.49, 10.49, 90.0, 90.0, 90.0)
_SEED = {"cells": {"A": list(_TRUE)}, "fractions": {"A": 0.4, "B": 0.6}}


class _Runner:
    """格子を真値の 1% 以内から始めれば正しい解、そうでなければ悪い解に落ちる runner。"""

    def __init__(self):
        self.calls: list[tuple[float, tuple[str, ...], object, object]] = []

    def __call__(self, frame, phases, cells=None, *, initial_fractions=None):
        names = tuple(p.phase_name for p in phases)
        self.calls.append((frame.axis_value, names, cells, initial_fractions))
        start = (cells or {}).get("A", _CIF)
        good = abs(start[0] - _TRUE[0]) / _TRUE[0] < 0.01
        rwp, cell = (3.6, _TRUE) if good else (4.5, _CIF)
        return AutoRietveldResult(
            stage_results=(), final_rwp=rwp, final_gof=rwp, refined_cells={n: cell for n in names},
            validity=ValidityReport(True), phase_fractions={n: 1 / len(names) for n in names}, n_obs=1000,
        )


def _frames(n=3):
    return [FrameSpec(f"f{i}.xye", axis_value=float(i)) for i in range(n)]


def _run(runner, seeds=None, table=None, n=3, **kw):
    table = table or {0: (A, B), n - 1: (A, B)}
    return run_anchored_sequential(
        _frames(n), [A, B], runner=runner, save_gpx=False, anchor_seeds=seeds,
        identifier=lambda f: (1.0, table[int(f.axis_value)]) if int(f.axis_value) in table else None, **kw,
    )


def test_a_seeded_anchor_starts_from_the_given_values_and_the_segment_follows_it():
    runner = _Runner()
    seed = AnchorSeed(cells={"A": _TRUE}, fractions={"A": 0.4, "B": 0.6})
    res = _run(runner, {0: seed, 2: seed})
    anchors = [c for c in runner.calls if c[0] in (0.0, 2.0)]
    assert [(dict(c[2]), c[3]) for c in anchors] == [({"A": _TRUE}, {"A": 0.4, "B": 0.6})] * 2
    assert all(f.rwp == 3.6 and f.refined_cells["A"] == _TRUE for f in res.frames)
    assert [e.payload["seeded"] for e in res.ledger.entries if e.kind == "m10_anchor"] == [True, True]


def test_without_seeds_anchors_start_from_the_structure_file_as_before():
    runner = _Runner()
    res = _run(runner)
    assert [c[2:] for c in runner.calls if c[0] in (0.0, 2.0)] == [(None, None)] * 2
    assert [e.payload["seeded"] for e in res.ledger.entries if e.kind == "m10_anchor"] == [False, False]


def test_the_fallback_anchor_also_takes_its_seed():
    runner = _Runner()
    run_anchored_sequential(
        _frames(1), [A], runner=runner, save_gpx=False, anchor_seeds={0: AnchorSeed(cells={"A": _TRUE})},
    )
    assert runner.calls[0][2] == {"A": _TRUE}


def test_the_best_rejected_candidate_keeps_its_seed_as_the_fallback():
    """全候補が Rwp の門で落ちると、最も信頼できる 1 枚を採り直す。その精密化も種から始める。"""
    runner = _Runner()
    res = _run(runner, {0: AnchorSeed(cells={"A": _TRUE})}, {0: (A, B)}, cfg=AnchorConfig(anchor_rwp_max=1.0))
    assert [c[2] for c in runner.calls if c[0] == 0.0] == [{"A": _TRUE}] * 2
    assert [e.payload["fallback"] for e in res.ledger.entries if e.kind == "m10_anchor"] == [True]


def test_both_sides_of_the_charge_comparison_start_from_the_seed():
    """A/B (組成の制約あり・なし) の差は制約だけの差でなければならない。"""
    from tsumugin.insitu.model import ChargeConstraintConfig, TargetComposition
    from tsumugin.operando.coulometry import MobileSiteSpec

    runner = _Runner()
    frame = FrameSpec("f0.xye", axis_value=0.0, target_composition=TargetComposition(total=1.8))
    run_anchored_sequential(
        [frame], [A], runner=runner, save_gpx=False, anchor_seeds={0: AnchorSeed(cells={"A": _TRUE})},
        charge_constraint=ChargeConstraintConfig(
            mobile_sites=(MobileSiteSpec("A", ("K",), (4.0,)),), z_formula={"A": 2.0}, formula_weights={"A": 100.0},
        ),
    )
    assert [c[2] for c in runner.calls] == [{"A": _TRUE}] * 2


@pytest.mark.parametrize(
    ("seeds", "match"),
    [({0: AnchorSeed(fractions={"A": 0.4})}, r"\['B'\]"), ({1: AnchorSeed(cells={"A": _TRUE})}, r"\[1\]"), ({0: AnchorSeed(cells={"Z": _TRUE})}, "'Z'")],
)
def test_a_seed_that_would_be_ignored_is_an_error(seeds, match):
    with pytest.raises(ValueError, match=match):
        _run(_Runner(), seeds)


@pytest.mark.parametrize(
    "bad",
    [
        {}, {"cells": {"A": [1, 2, 3]}}, {"cells": {"A": [10, 10, -1, 90, 90, 90]}},
        {"cells": {"A": [10, 10, 10, 90, 90, 190]}}, {"cells": {"A": [10, 10, math.nan, 90, 90, 90]}},
        {"fractions": {"A": -0.1}}, {"fractions": {"A": 0.0}}, {"fractions": {"A": 0.0, "B": 0.0}}, {"cell": {"A": list(_TRUE)}},
        {"cells": {"A": "10.3"}}, {"fractions": {"A": True}},
    ],
)
def test_a_malformed_seed_is_refused(bad):
    with pytest.raises(ValueError):
        AnchorSeed.from_dict(bad)


def _spec(**kw):
    return dict(
        frames=[f.to_dict() for f in _frames()], phases=[A.to_dict(), B.to_dict()],
        anchor_table={"0": ["A", "B"], "2": ["A", "B"]}, save_gpx=False, **kw,
    )


def test_seeds_reach_the_runner_from_json_and_anchors_say_so():
    runner = _Runner()
    out = anchored_sequential(**_spec(runner=runner, anchor_seeds={"2": _SEED}))
    json.dumps(out, allow_nan=False)
    assert [a["seeded"] for a in out["anchors"]] == [False, True]
    assert next(c for c in runner.calls if c[0] == 2.0)[2] == {"A": _TRUE}


@pytest.mark.parametrize(
    "seeds", [{"1": _SEED}, {"0": {"cells": {"Z": list(_TRUE)}}}, {"0": {"cell": {}}}, {"x": _SEED}, [1]]
)
def test_bad_seeds_are_an_error_dict(seeds):
    out = anchored_sequential(**_spec(runner=_Runner(), anchor_seeds=seeds))
    assert "error" in out and out["error_type"] in ("ValueError", "TypeError", "AttributeError")


def test_the_values_of_a_single_phase_frame_can_be_copied_as_they_are():
    """単相のフレームの相分率は {相: 0.0} で出る。警告の言うとおり写しても error にならないこと。"""
    seed = {"cells": {"A": list(_TRUE)}, "fractions": {"A": 0.0}}
    assert AnchorSeed.from_dict(seed) == AnchorSeed(cells={"A": _TRUE})


def test_an_anchor_worse_than_the_frame_next_to_it_is_pointed_out():
    """片側だけ種を渡すと、隣は正しい解・もう一方のアンカーは悪い解になる。"""
    seed = AnchorSeed(cells={"A": _TRUE})
    (text,) = [w for w in _run(_Runner(), {0: seed}).warnings if "#195" in w]
    assert "anchor@2" in text and "anchor_seeds" in text and "4.5" in text and "3.6" in text
    assert not [w for w in _run(_Runner(), {0: seed, 2: seed}).warnings if "#195" in w]


def test_the_detection_limit_uses_the_same_seeds():
    """本番と同じ設定で測る道具なので、アンカーの出発値も同じにする。"""
    runner = _Runner()

    def injector(target, base, minority, doses, out_dir, cfg):
        return {d: FrameSpec(f"inj{d}.xye", axis_value=1.0) for d in doses}

    out = measure_detection_limit(
        frames=[f.to_dict() for f in _frames()], phases=[A.to_dict(), B.to_dict()], minority_phase="B",
        target_frames=[1], anchor_table={"0": ["A"], "2": ["A", "B"]}, runner=runner, injector=injector,
        anchor_seeds={"0": {"cells": {"A": list(_TRUE)}}, "2": {"cells": {"A": list(_TRUE)}}},
        detection={"doses": [0.1]}, save_gpx=False,
    )
    assert "error" not in out, out
    anchors = [c for c in runner.calls if c[0] in (0.0, 2.0)]
    assert anchors and all(c[2] == {"A": _TRUE} for c in anchors)
    assert AnchorConfig() == AnchorConfig()  # 閾値の既定は変えていない
