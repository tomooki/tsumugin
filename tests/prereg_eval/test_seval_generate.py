"""S-eval 生成器の純関数 (P0 §6.3・計画 `docs/tasks/fit-then-judge/s-eval.md`)。合成の構造と行だけを使う。"""

from __future__ import annotations

import hashlib
import importlib.util
from collections import Counter
from pathlib import Path

import numpy as np
import pytest

from tsumugin.autorietveld.cif_normalize import Atom, Structure
from tsumugin.prereg_eval.defects import lattice_matrix

_SCRIPT = Path(__file__).resolve().parents[2] / "docs" / "benchmark" / "fit-then-judge-seval" / "generate_seval.py"


@pytest.fixture(scope="module")
def g():
    spec = importlib.util.spec_from_file_location("_seval_generate", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_CUBIC_OPS = tuple(
    f"{a},{b},{c}" for a, b, c in [("x", "y", "z"), ("z", "x", "y"), ("y", "z", "x"), ("-x", "-y", "-z"),
                                   ("-z", "-x", "-y"), ("-y", "-z", "-x")]
)


def _s(atoms, ops=("x,y,z", "-x,-y,-z"), cell=(5.0, 6.0, 7.0), sg=2):
    return Structure(a=cell[0], b=cell[1], c=cell[2], alpha=90.0, beta=90.0, gamma=90.0, spacegroup_hm="P",
                     it_number=sg, atoms=tuple(atoms), symops=ops)


def test_effect_sizes_are_the_frozen_ones(g):
    from tsumugin.prereg_eval import probes

    assert set(g.DELTA) == set(probes.PROBES)
    assert g.DELTA["zero_fixed"] == probes._ZERO_DEG and g.DELTA["minor_cell_frozen"] == probes._CELL_FRAC
    assert g.DELTA["minor_coords_frozen"] == probes._COORD_ANG
    assert g.DELTA["minor_uiso_frozen"] == g.DELTA["uiso_grouping"] == probes._UISO


def test_seed_is_the_registered_s_eval_formula(g):
    assert g.seval_seed("abc") == int(hashlib.sha256(b"abc:s-eval").hexdigest()[:8], 16)


@pytest.mark.parametrize("row, why", [
    ({"formula": "- Na Cl -", "nel": "2", "vol": "180", "sgNumber": "225"}, None),
    ({"formula": "- C O2 -", "nel": "2", "vol": "180", "sgNumber": "225"}, "contains H/D/C"),
    ({"formula": "- Na Cl -", "nel": "5", "vol": "180", "sgNumber": "225"}, "element count"),
    ({"formula": "- Na Cl -", "nel": "2", "vol": "900", "sgNumber": "225"}, "volume"),
    ({"formula": "- Na Cl -", "nel": "2", "vol": "180", "sgNumber": ""}, "no space group number"),
    ({"formula": "- Na Cl -", "nel": "2", "vol": "180", "sgNumber": "225", "celltemp": "100"}, "temperature"),
    ({"formula": "- Na Cl -", "nel": "2", "vol": "180", "sgNumber": "225", "cellpressure": "1e6"}, "pressure"),
])
def test_population_metadata_filter(g, row, why):
    assert g.population_reason(row, lambda f: None) == why


def test_population_respects_the_exclusion_callback(g):
    row = {"formula": "- Na Cl -", "nel": "2", "vol": "180", "sgNumber": "225"}
    assert g.population_reason(row, lambda f: "excluded") == "excluded"


def test_cell_factors_follow_the_independent_lattice_parameters(g):
    rng = np.random.default_rng(0)
    cubic = _s([], cell=(5.0, 5.0, 5.0))
    fa, fb, fc = g.independent_cell_factors(cubic, 3.0, rng)
    assert fa == fb == fc and abs(abs(fa - 1.0) - 0.015) < 1e-12
    tet = _s([], cell=(5.0, 5.0, 7.0))
    fa, fb, fc = g.independent_cell_factors(tet, 1.0, rng)
    assert fa == fb and all(abs(abs(f - 1.0) - 0.005) < 1e-12 for f in (fa, fb, fc))


def test_displacement_stays_on_the_special_position_and_has_the_requested_length(g):
    rng = np.random.default_rng(1)
    s = _s([Atom("A", "Na", 0.0, 0.0, 0.0, 1, 0.01), Atom("B", "O", 0.2, 0.2, 0.2, 1, 0.01),
            Atom("C", "O", 0.1, 0.3, 0.45, 1, 0.01)], ops=_CUBIC_OPS, cell=(6.0, 6.0, 6.0))
    moved = g.displace_free(s, 0.06, rng)
    lat = lattice_matrix(s)
    a0, b0, c0 = s.atoms
    a1, b1, c1 = moved.atoms
    assert (a1.x, a1.y, a1.z) == (0.0, 0.0, 0.0), "反転中心の原子は動けない"
    assert b1.x == pytest.approx(b1.y) == pytest.approx(b1.z), "(x,x,x) は結束を保つ"
    for before, after in ((b0, b1), (c0, c1)):
        d = (np.array([after.x, after.y, after.z]) - np.array([before.x, before.y, before.z])) @ lat
        assert float(np.linalg.norm(d)) == pytest.approx(0.06, rel=1e-6)


def test_tied_axes_are_detected(g):
    assert g.has_tied_axes(_CUBIC_OPS, (0.2, 0.2, 0.2))
    assert not g.has_tied_axes(("x,y,z",), (0.1, 0.3, 0.45))


def test_mixing_a_cation_declares_the_group_and_keeps_total_occupancy(g):
    s = _s([Atom("Mg1", "Mg", 0.1, 0.2, 0.3, 1.0, 0.01), Atom("O1", "O", 0.4, 0.1, 0.2, 1.0, 0.01)])
    assert g.mixable_label(s) == "Mg1"
    mixed, group = g.mix_cation(s, "Mg1")
    occ = {a.label: a.occ for a in mixed.atoms}
    assert group == ("Mg1", "FemMg1") and occ["Mg1"] + occ["FemMg1"] == pytest.approx(1.0)
    assert next(a for a in mixed.atoms if a.label == "FemMg1").type_symbol == "Fe"


def test_uiso_shift_is_per_element(g):
    s = _s([Atom("O1", "O", 0.1, 0.2, 0.3, 1, 0.01), Atom("O2", "O", 0.4, 0.1, 0.2, 1, 0.01),
            Atom("Na1", "Na", 0.3, 0.3, 0.3, 1, 0.02)])
    out = g.shift_uiso_by_element(s, 0.006, np.random.default_rng(3))
    d = {a.label: a.uiso - b.uiso for a, b in zip(out.atoms, s.atoms)}
    assert d["O1"] == pytest.approx(d["O2"]) and abs(abs(d["O1"]) - 0.006) < 1e-12 and abs(abs(d["Na1"]) - 0.006) < 1e-12


def _pool(n, *, polar_from=None, tied_from=None):
    return [{"id": str(1000 + i), "polar": polar_from is not None and i >= polar_from,
             "tied": tied_from is not None and i >= tied_from, "mixable": True, "uiso_ok": i % 2 == 0}
            for i in range(n)]


def test_plan_has_20_per_probe_split_by_magnitude_and_20_clean(g):
    cases, _notes = g.plan_cases(_pool(150, polar_from=0, tied_from=0), np.random.default_rng(0))
    assert len(cases) == 120
    by = Counter((c["probe"], c["magnitude"]) for c in cases)
    assert by[("clean", None)] == 20
    for p in g.PROBE_IDS:
        assert by[(p, 1.0)] == 10 and by[(p, 3.0)] == 10
    assert all(c["minor"] != c["main"] for c in cases)
    assert sum(c["mixed"] for c in cases) == 10
    assert len({c["main"] for c in cases}) == 120


def test_uiso_grouping_and_clean_cases_use_mains_that_can_be_grouped(g):
    cases, notes = g.plan_cases(_pool(150, polar_from=0, tied_from=0), np.random.default_rng(0))
    ok = {p["id"] for p in _pool(150) if p["uiso_ok"]}
    assert all(c["main"] in ok for c in cases if c["probe"] in ("uiso_grouping", "clean"))
    assert notes["uiso_ok_for_grouping_and_clean"] == 40


def test_type_quota_swaps_in_later_structures(g):
    # 先頭 120 に極性が無く、後ろに極性がある → 10 件入れ替える
    cases, notes = g.plan_cases(_pool(150, polar_from=120, tied_from=0), np.random.default_rng(0))
    assert notes["polar_mains"] == 10


def test_mismatch_fraction_is_about_six_tenths(g):
    cases, _ = g.plan_cases(_pool(150, polar_from=0, tied_from=0), np.random.default_rng(0))
    frac = sum(bool(c["mismatches"]) for c in cases) / len(cases)
    assert 0.5 <= frac <= 0.75
    assert all("kalpha2_ratio" not in c["mismatches"] for c in cases if c["instrument"] == "sync_ds")


def test_type_symbols_without_a_gsas_form_factor_are_reported(g):
    table = {"Pt+2", "Pt+4", "O-2", "Pt"}
    norm = {"Pt3+": "Pt+3", "O2-": "O-2", "Pt": "Pt"}
    missing = g.missing_form_factors(["Pt3+", "O2-", "Pt"], lookup=lambda s: norm.get(s, s) in table)
    assert missing == ["Pt3+"]


def test_uiso_must_be_physical_for_the_truth(g):
    assert g.uiso_out_of_range([0.0, 0.01])
    assert g.uiso_out_of_range([0.2])
    assert not g.uiso_out_of_range([0.005, 0.03])


def test_zero_point_cases_are_lab_bragg_brentano_only(g):
    """v1.7: テンプレートがゼロ点を固定するのは BB だけ — DS の事例にゼロ点のプローブは当てられない。"""
    cases, _ = g.plan_cases(_pool(150, polar_from=0, tied_from=0), np.random.default_rng(0))
    assert all(c["instrument"] == "lab_bb" for c in cases if c["probe"] == "zero_fixed")


def test_uiso_injection_is_never_clamped(g):
    """v1.7: 下限 0.001 に当たる向きなら符号を反転して、名目どおりの大きさを入れる。"""
    s = _s([Atom("O1", "O", 0.1, 0.2, 0.3, 1, 0.002), Atom("Na1", "Na", 0.3, 0.3, 0.3, 1, 0.003)])
    for seed in range(20):
        out = g.shift_uiso_by_element(s, 0.006, np.random.default_rng(seed))
        assert all(abs(abs(a.uiso - b.uiso) - 0.006) < 1e-12 for a, b in zip(out.atoms, s.atoms))


def test_signed_shift_flips_when_it_would_hit_the_floor(g):
    assert g.unclamped_shift(0.002, -0.006) == 0.006
    assert g.unclamped_shift(0.02, -0.006) == -0.006
