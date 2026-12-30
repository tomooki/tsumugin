"""#262: 相ごとの変数の数 (`engine._phase_n_params_map`)。変数名は実 GSAS-II の実測の形。"""

from __future__ import annotations

from types import SimpleNamespace as NS

from tsumugin.autorietveld.engine import _phase_n_clamped_map, _phase_n_params_map


def _var(name):
    return NS(varname=lambda: name)


def _gpx(vary, start=(), eqns=(), equivs=()):
    entries = [[*([1.0, _var(n)] for n in names), 1.0, None, "c"] for names in eqns]
    entries += [[*([1.0, _var(n)] for n in names), None, None, "e"] for names in equivs]
    return NS(data={
        "Covariance": {"data": {"varyList": list(vary), "varyListStart": tuple(start or vary)}},
        "Constraints": {"data": {"Phase": entries, "_seqmode": "auto-wildcard"}},
    })


PHASES = [NS(id=0, name="A"), NS(id=1, name="B")]


def test_counts_variables_by_phase_without_the_fraction():
    gpx = _gpx(["0::A0", "0:0:Size;i", "1::AUiso:0", "1:0:Scale", ":0:Scale", ":0:Back;0"])
    assert _phase_n_params_map(gpx, PHASES) == {"A": 2, "B": 1}


def test_occupancy_sum_constraint_is_given_back_to_its_phase():
    """混合占有は ``::constr0`` に置き換わる。相分率の和=1 (相を跨ぐ) は数えない。"""
    gpx = _gpx(
        ["0::A0", "1::AUiso:0", "::constr0", "::constr1"],
        start=["0::A0", "1::Afrac:0", "1::Afrac:1", "1::AUiso:0", "1::AUiso:1", "0:0:Scale", "1:0:Scale"],
        eqns=[["1::Afrac:0", "1::Afrac:1"], ["0:0:Scale", "1:0:Scale"]],
        equivs=[["1::AUiso:0", "1::AUiso:1"]],
    )
    assert _phase_n_params_map(gpx, PHASES) == {"A": 1, "B": 2}


def test_constraint_on_unreleased_occupancies_adds_nothing():
    gpx = _gpx(["1::AUiso:0"], eqns=[["1::Afrac:0", "1::Afrac:1"]])
    assert _phase_n_params_map(gpx, PHASES) == {"A": 0, "B": 1}


def test_counts_the_variables_that_stopped_at_a_bound_by_phase():
    stopped = {"1:0:Size;i", "1::A0", "1:0:Scale", ":0:Shift"}
    gpx = _gpx(["0::A0"], start=["0::A0", *stopped])
    assert _phase_n_clamped_map(gpx, PHASES, stopped) == {"A": 0, "B": 2}
    # 後の段でフラグを下ろした Size は、止まっていない変数と同じく数えない
    gpx = _gpx(["0::A0"], start=["0::A0", "1::A0"])
    assert _phase_n_clamped_map(gpx, PHASES, stopped) == {"A": 0, "B": 1}


def test_missing_covariance_is_unknown_not_zero():
    assert _phase_n_params_map(NS(data={}), PHASES) == {}
