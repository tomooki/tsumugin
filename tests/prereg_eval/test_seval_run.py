"""S-eval の R3 (i)(ii) の集計 (P0 §7 R3)。合成の結果だけ。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "docs" / "benchmark" / "fit-then-judge-seval" / "run_seval.py"


@pytest.fixture(scope="module")
def r():
    spec = importlib.util.spec_from_file_location("_seval_run", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _records(r, *, detect: dict, false_alarm: int = 0, unev: dict | None = None):
    recs = []
    for p in r.PROBE_IDS:
        for i in range(20):
            o = "refuted" if i < detect.get(p, 20) else "not_refuted"
            if unev and i >= 20 - unev.get(p, 0):
                o = "unevaluated(x)"
            recs.append({"probe": p, "magnitude": 1.0 if i % 2 else 3.0, "outcomes": {p: o}})
    for i in range(20):
        recs.append({"probe": "clean", "magnitude": None,
                     "outcomes": {p: ("refuted" if i < false_alarm else "not_refuted") for p in r.PROBE_IDS}})
    return recs


def test_floors_and_roles_are_the_registered_ones(r):
    assert r.MIN_DETECT_MAIN == 0.8 and r.MIN_DETECT_MINOR == 0.5 and r.MAX_FALSE_ALARM == 0.10
    assert set(r.MAIN_PROBES) | set(r.MINOR_PROBES) == set(r.PROBE_IDS)
    assert r.probe_phase("minor_cell_frozen") == "MINOR" and r.probe_phase("uiso_grouping") == "MAIN"
    assert r.probe_phase("zero_fixed") is None


def test_all_detected_no_false_alarm_does_not_fire(r):
    assert r.summarize(_records(r, detect={}))["r3_i_ii"] == "not fired"


def test_main_probe_below_0_8_fires_but_minor_at_0_6_does_not(r):
    s = r.summarize(_records(r, detect={"zero_fixed": 15, "minor_cell_frozen": 12}))
    assert s["probes"]["zero_fixed"]["fired"] and not s["probes"]["minor_cell_frozen"]["fired"]
    assert s["r3_i_ii"] == "fired"


def test_false_alarm_above_0_10_fires(r):
    s = r.summarize(_records(r, detect={}, false_alarm=3))  # 3/20 = 0.15
    assert all(t["fired"] == ["(ii) false alarm above 0.10"] for t in s["probes"].values())


def test_unevaluated_excluded_from_rates_and_over_half_makes_it_indeterminate(r):
    s = r.summarize(_records(r, detect={}, unev={"minor_uiso_frozen": 4}))
    t = s["probes"]["minor_uiso_frozen"]
    assert t["injected_unevaluated"] == 4 and t["detection_rate"] == 1.0 and not t["indeterminate"]
    recs = _records(r, detect={})
    for rec in recs:
        rec["outcomes"] = {k: "unevaluated(x)" for k in rec["outcomes"]}
    assert r.summarize(recs)["r3_i_ii"] == "indeterminate"


def test_clean_cases_get_all_five_probes_and_injected_one(r):
    assert r.probes_for({"probe": "clean"}) == r.PROBE_IDS
    assert r.probes_for({"probe": "zero_fixed"}) == ("zero_fixed",)


def test_not_applicable_is_left_out_of_every_denominator(r):
    recs = _records(r, detect={})
    for rec in recs:
        if rec["probe"] == "clean":
            rec["outcomes"]["zero_fixed"] = "not_applicable(debye-scherrer refines zero)"
    t = r.summarize(recs)["probes"]["zero_fixed"]
    assert t["clean"] == 0 and t["unevaluated_rate"] == 0.0 and t["false_alarm_rate"] is None


def test_zero_probe_is_not_applicable_to_debye_scherrer(r):
    assert r.applicability("zero_fixed", "sync_ds") is not None
    assert r.applicability("zero_fixed", "lab_bb") is None
    assert r.applicability("minor_cell_frozen", "sync_ds") is None
