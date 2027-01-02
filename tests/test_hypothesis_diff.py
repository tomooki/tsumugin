"""2 仮説の差分 (FR-422 / Issue #125): ① ``diff_hypotheses`` と ② の到達。"""

from __future__ import annotations

import dataclasses
import json

import numpy as np
import pytest

from tsumugin.backends.gsasii import GSASIIBackend, gsasii_available
from tsumugin.backends.simulated import SimulatedBackend
from tsumugin.mcp.__main__ import build_session
from tsumugin.mcp.tools import SESSION_TRANSITIONS, diff_hypotheses as diff_tool
from tsumugin.model import LatticeParams, PhaseInstance
from tsumugin.pipeline import analyze_single_pattern
from tsumugin.selection import diff_hypotheses

GRID = np.arange(20.0, 80.0, 0.05)


def _phase(ref: str, a: float, scale: float = 1.0, **extra) -> PhaseInstance:
    return PhaseInstance(ref, LatticeParams(a, a, a), scale=scale, **extra)


def _observed(*phases: PhaseInstance, background: bool = True) -> np.ndarray:
    y = SimulatedBackend().simulate([dataclasses.replace(p, scale=1000 * p.scale) for p in phases], GRID)
    return y + (50 + 0.5 * GRID if background else 0.0)


def _fit(y: np.ndarray, *sets, terms: int = 6, backend=None):
    backend = backend or SimulatedBackend()
    found = analyze_single_pattern(GRID, y, sets, backend=backend, background_terms=terms)
    hyps = {r.hypothesis.id: r.hypothesis for r in found.ranked}
    return [hyps[k] for k in sorted(hyps)]


def _diff(y, a, b, *, terms: int = 6, backend=None, **extra):
    return diff_hypotheses(
        a, b, backend=backend or SimulatedBackend(), two_theta=GRID, intensity=y,
        background_terms=terms, **extra,
    )


def _center(a: float, s: int) -> float:
    return 2 * np.degrees(np.arcsin(1.5406 * np.sqrt(s) / (2 * a)))


def test_missing_phase_shows_up_where_its_peaks_are():
    y = _observed(_phase("A", 4.0), _phase("B", 5.3, 0.3))
    one, two = _fit(y, [_phase("A", 4.0)], [_phase("B", 5.3), _phase("A", 4.0)])
    diff = _diff(y, one, two)
    out = diff.to_dict()

    assert [p["phase_ref"] for p in out["phases"]["common"]] == ["A"]
    assert out["phases"]["only_in_a"] == []
    assert [p["phase_ref"] for p in out["phases"]["only_in_b"]] == ["B"]
    assert out["fit"]["rwp"]["delta"] == pytest.approx(two.metrics.rwp - one.metrics.rwp)
    assert out["fit"]["rwp"]["delta"] < 0 and out["evidence"]["delta"] < 0
    assert out["evidence"]["better"] == two.id
    assert out["evidence"]["close_competitor"] is False

    assert out["residual"]["note"] is None and diff.regions
    lines = [_center(5.3, s) for s in (1, 2, 3, 4, 5, 6)]
    for region in diff.regions:
        lo, hi = region.two_theta
        assert any(lo <= x <= hi for x in lines)
        assert region.chi2_a > region.chi2_b
        # 相の足りない a には、説明できていない強度が残る
        assert region.net_a > 0.1 and abs(region.net_b) < 0.01
    gaps = [r.difference for r in diff.regions]
    assert gaps == sorted(gaps, reverse=True)
    assert diff.covered > 0.9
    # 相の組が違うので、同じ解かどうかは答えない
    assert out["basin"]["same_basin"] is None and out["basin"]["note"]
    json.dumps(out, allow_nan=False)


def test_lattice_differences_are_b_minus_a_with_their_errors():
    y = _observed(_phase("A", 4.0))
    good = _fit(y, [_phase("A", 4.0)])[0]
    moved = dataclasses.replace(good, id="hyp-0009", phases=(_phase("A", 4.04, 900.0),))
    row = _diff(y, good, moved).to_dict()["phases"]["common"][0]
    assert row["delta"]["a_pct"] == pytest.approx(1.0, abs=1e-3)
    assert row["delta"]["volume_pct"] == pytest.approx(3.03, abs=0.01)
    assert row["delta"]["alpha_deg"] == 0
    assert row["a"]["sigma"]["a"] > 0 and row["b"]["sigma"] == {}


def test_pattern_that_does_not_reproduce_the_recorded_rwp_is_not_compared():
    y = _observed(_phase("A", 4.0))
    good, other = _fit(y, [_phase("A", 4.0)], [_phase("B", 4.4)])
    stale = dataclasses.replace(good, phases=(_phase("A", 4.04, 1000.0),))
    diff = _diff(y, stale, other)
    assert diff.regions == () and "Rwp" in diff.residual_note and good.id in diff.residual_note


def test_solutions_that_met_are_one_basin_and_leave_no_region():
    y = _observed(_phase("A", 4.0), _phase("B", 5.3))
    # 相の順序が違っても名前で対にする
    x, z = _fit(y, [_phase("A", 4.0), _phase("B", 5.31)], [_phase("B", 5.3), _phase("A", 4.005)])
    diff = _diff(y, x, z)
    assert diff.same_basin is True and diff.regions == ()
    far = dataclasses.replace(z, phases=(z.phases[0], _phase("A", 4.2, z.phases[1].scale)))
    assert _diff(y, x, far).same_basin is False
    other_cif = dataclasses.replace(z, phases=(z.phases[0], z.phases[1].with_updates(structure_ref="x.cif")))
    diff = _diff(y, x, other_cif)
    assert diff.same_basin is None and "CIF" in diff.basin_note


def test_two_analyses_with_the_same_id_are_refused():
    y = _observed(_phase("A", 4.0))
    good, wrong = _fit(y, [_phase("A", 4.0)])[0], _fit(y, [_phase("B", 4.4)])[0]
    with pytest.raises(ValueError, match="hyp-0000"):
        _diff(y, good, wrong)


def test_slightly_drifted_histogram_scale_does_not_make_regions():
    """背景を合わせない経路では、記録の Rwp に近い方 (スケールを合わせ直した計算) を使う。"""
    y = _observed(_phase("A", 4.0), _phase("B", 5.3, 0.3), background=False)
    good = _fit(y, [_phase("A", 4.0)], terms=0)[0]
    drifted = dataclasses.replace(good, id="hyp-0009", phases=(
        good.phases[0].with_updates(scale=1.01 * good.phases[0].scale),))
    diff = _diff(y, good, drifted, terms=0)
    assert diff.regions == () and "実質同じ" in diff.residual_note


def test_convergence_differences_on_noisy_data_are_not_residual_regions():
    y = np.random.default_rng(0).poisson(_observed(_phase("A", 4.0), _phase("B", 5.3))).astype(float)
    x = _fit(y, [_phase("A", 4.0), _phase("B", 5.3)])[0]
    z = dataclasses.replace(x, id="hyp-0009", phases=(
        x.phases[0].with_updates(scale=(1 + 1e-5) * x.phases[0].scale), x.phases[1]))
    diff = _diff(y, x, z)
    assert diff.same_basin is True and diff.regions == () and "実質同じ" in diff.residual_note


def test_small_share_of_a_large_chi2_is_still_a_difference():
    """χ² の大きいデータでは、ΔBIC で決着する差でも χ² の 0.1 % に満たない。「実質同じ」と言わない。"""
    y = _observed(_phase("A", 4.0)) * (1 + 0.5 * np.sin(40 * GRID))  # 仮説に合わない系統誤差
    one = _fit(y, [_phase("A", 4.0)])[0]
    other = dataclasses.replace(one, id="hyp-0009", phases=(
        one.phases[0].with_updates(scale=1.0008 * one.phases[0].scale),))
    diff = _diff(y, one, other)
    assert diff.regions and diff.residual_note is None
    gap = sum(r.difference for r in diff.regions) / diff.covered
    assert 10 < gap < 1e-3 * one.metrics.chi2


def test_recalculation_error_larger_than_the_gap_is_not_shown_as_a_gap():
    y = np.random.default_rng(0).poisson(_observed(_phase("A", 4.0), _phase("B", 5.3))).astype(float)
    good = _fit(y, [_phase("A", 4.0), _phase("B", 5.3)])[0]
    near = dataclasses.replace(
        good,
        id="hyp-0009",
        phases=(good.phases[0].with_updates(scale=1.01 * good.phases[0].scale), good.phases[1]),
        # 記録では near の方が良いのに、計算し直すと悪い
        metrics=dataclasses.replace(good.metrics, chi2=good.metrics.chi2 - 8),
    )
    diff = _diff(y, good, near)
    assert diff.regions == () and "食い違い" in diff.residual_note


def test_repeated_names_are_paired_by_structure_first():
    y = _observed(_phase("A", 4.0))
    good = _fit(y, [_phase("A", 4.0)])[0]
    p1, p2 = _phase("A", 4.0, structure_ref="1.cif"), _phase("A", 4.1, structure_ref="2.cif")
    a = dataclasses.replace(good, phases=(p1, p2))
    b = dataclasses.replace(good, id="hyp-0001", phases=(p2,))
    diff = _diff(y, a, b)
    assert [(p.a.structure_ref, p.b.structure_ref) for p in diff.common] == [("2.cif", "2.cif")]
    assert [p.structure_ref for p, _ in diff.only_a] == ["1.cif"]


def test_same_lattice_variants_are_paired_by_the_closest_cell():
    y = _observed(_phase("A", 4.0), _phase("A", 4.2))
    x, z = _fit(y, [_phase("A", 4.0), _phase("A", 4.2)], [_phase("A", 4.2), _phase("A", 4.0)])
    diff = _diff(y, x, z)
    assert diff.same_basin is True
    assert all(abs(p.a.lattice.a - p.b.lattice.a) < 1e-3 for p in diff.common)
    alone = dataclasses.replace(z, phases=(_phase("A", 4.2),))
    assert [round(p.lattice.a, 2) for p, _ in _diff(y, x, alone).only_a] == [4.0]


def test_nearby_cell_that_misses_the_peaks_is_another_solution():
    y = _observed(_phase("A", 4.0))
    good = _fit(y, [_phase("A", 4.0)])[0]
    near = dataclasses.replace(good, id="hyp-0009", phases=(
        good.phases[0].with_updates(lattice=LatticeParams(4.035, 4.035, 4.035)),))
    assert _diff(y, good, near).same_basin is False
    # 格子が同じでも、片方だけ当てはまっていなければ別の解
    stuck = dataclasses.replace(good, id="hyp-0009", metrics=dataclasses.replace(
        good.metrics, chi2=good.metrics.chi2 + 5000.0, rwp=good.metrics.rwp + 20))
    assert _diff(y, good, stuck).same_basin is False


def test_same_cell_with_a_decisively_different_fit_is_not_called_the_same():
    y = _observed(_phase("A", 4.0)) * (1 + 0.5 * np.sin(40 * GRID))
    one = _fit(y, [_phase("A", 4.0)])[0]
    other = dataclasses.replace(
        one, id="hyp-0009", metrics=dataclasses.replace(one.metrics, chi2=one.metrics.chi2 + 60)
    )
    diff = _diff(y, one, other)
    assert diff.same_basin is None and "収束" in diff.basin_note
    # 計算し直すと同じパターンでも、記録の χ² が違うなら「実質同じ」とは言わない
    assert diff.regions == () and "食い違い" in diff.residual_note


def test_common_scale_factor_does_not_split_a_basin():
    """背景を合わせない GSAS-II では、全体の倍率が相の外 (ヒストグラム) へ逃げる。"""
    y = _observed(_phase("A", 4.0), _phase("B", 5.3))
    good = _fit(y, [_phase("A", 4.0), _phase("B", 5.3)])[0]

    def scaled(*factors):
        return dataclasses.replace(good, id="hyp-0009", phases=tuple(
            p.with_updates(scale=p.scale * f) for p, f in zip(good.phases, factors)))

    assert _diff(y, good, scaled(1.2, 1.2)).same_basin is True
    assert _diff(y, good, scaled(1.0, 1.2)).same_basin is False


def test_wrong_pattern_is_caught_under_a_high_background():
    # Rwp の全体が 1 % に満たないので、Rwp の差だけでは見分けられない
    y = _observed(_phase("A", 4.0)) + 2e5
    good, other = _fit(y, [_phase("A", 4.0)], [_phase("B", 4.4)])
    stale = dataclasses.replace(good, phases=(_phase("A", 4.2, 1000.0),))
    diff = _diff(y, stale, other)
    assert diff.regions == () and diff.residual_note


def test_spread_out_difference_is_reported_with_its_coverage():
    from tsumugin.selection.diff import _regions

    x = np.arange(5.0, 150.0, 0.05)
    y = np.full(x.size, 100.0)
    regions, covered = _regions(x, y, 1 / y, 1.1 * y, y)
    assert regions and 0 < covered < 0.1
    assert _regions(x, y, 1 / y, y, y) == ((), None)


def test_engine_without_a_scale_floor_does_not_claim_a_phase_survived():
    class NoFloor(SimulatedBackend):
        scale_floor = None

    y = _observed(_phase("A", 4.0))
    good = _fit(y, [_phase("A", 4.0)])[0]
    a = dataclasses.replace(good, phases=(*good.phases, _phase("B", 5.3, 0.0)))
    rows = _diff(y, a, dataclasses.replace(a, id="hyp-0001"), backend=NoFloor()).to_dict()
    vanished = {r["phase_ref"]: r["a"]["vanished"] for r in rows["phases"]["common"]}
    assert vanished == {"A": None, "B": True}
    # 0 ではないが極端に小さいスケールでは、消えたかどうか分からない
    x, z = (
        dataclasses.replace(good, id=i, phases=(*good.phases, _phase("B", 5.3, scale)))
        for i, scale in (("hyp-0000", 1e-9), ("hyp-0001", 1e-12))
    )
    diff = _diff(y, x, z, backend=NoFloor())
    assert diff.same_basin is None and "極端に小さ" in diff.basin_note


def test_failed_hypothesis_gets_no_winner_no_deltas():
    y = _observed(_phase("A", 4.0))
    good, bad = _fit(y, [_phase("A", 4.0)], [_phase("A", 4.1)])
    inf = float("inf")
    bad = dataclasses.replace(
        bad, metrics=dataclasses.replace(bad.metrics, chi2=inf, rwp=inf, gof=inf)
    )
    for diff in (_diff(y, good, bad), _diff(y, good, good.__class__(
        "hyp-0001", good.phases, metrics=good.metrics), failed_ids=["hyp-0001"])):
        out = diff.to_dict()
        assert out["failed_ids"] == ["hyp-0001"]
        assert out["evidence"]["better"] is None and out["evidence"]["close_competitor"] is None
        assert out["fit"]["rwp"]["delta"] is None
        assert out["phases"]["common"][0]["delta"] is None
        assert out["residual"]["regions"] == [] and out["residual"]["note"]
        assert out["basin"]["same_basin"] is None
        json.dumps(out, allow_nan=False)


def test_vanished_phase_gives_no_lattice_difference():
    y = _observed(_phase("A", 4.0))
    good = _fit(y, [_phase("A", 4.0)])[0]
    gone = _phase("B", 5.3, SimulatedBackend.scale_floor)
    a = dataclasses.replace(good, phases=(*good.phases, gone))
    b = dataclasses.replace(a, id="hyp-0001")
    diff = _diff(y, a, b)
    rows = {r["phase_ref"]: r for r in diff.to_dict()["phases"]["common"]}
    assert rows["B"]["a"]["vanished"] and rows["B"]["delta"] is None
    assert rows["A"]["delta"] is not None
    assert diff.same_basin is None


def test_engine_that_cannot_simulate_keeps_the_rest():
    class Broken(SimulatedBackend):
        def simulate(self, phases, two_theta):
            raise RuntimeError("計算できない")

    y = _observed(_phase("A", 4.0))
    a, b = _fit(y, [_phase("A", 4.0)], [_phase("B", 4.4)])
    diff = _diff(y, a, b, backend=Broken())
    assert diff.regions == () and "RuntimeError" in diff.residual_note
    assert diff.evidence_a is not None


# ---------------------------------------------------------------------------
# ② の入口
# ---------------------------------------------------------------------------


def _submitted(y, *sets, **extra):
    spec = [[{"phase_ref": r, "lattice": {"a": a, "b": a, "c": a}} for r, a in s] for s in sets]
    return SESSION_TRANSITIONS["submit_analysis"](
        build_session("simulated"), GRID.tolist(), y.tolist(), spec, **extra
    )[1]


@pytest.mark.parametrize("terms", [None, 0])
def test_tool_uses_the_background_of_the_submission(terms):
    y = _observed(_phase("A", 4.0), _phase("B", 5.3, 0.3), background=terms is None)
    session = _submitted(y, [("A", 4.0)], [("A", 4.0), ("B", 5.3)], background_terms=terms)
    out = diff_tool(session, "hyp-0000", "hyp-0001")
    assert out["residual"]["note"] is None and out["residual"]["regions"]


def test_tool_refuses_ids_it_cannot_compare():
    assert diff_tool(build_session("simulated"), "x", "y")["error_type"] == "no_search_result"
    session = _submitted(_observed(_phase("A", 4.0)), [("A", 4.0)], [("B", 4.4)])
    out = diff_tool(session, "hyp-0000", "hyp-0007")
    assert out["error_type"] == "unknown_hypothesis" and out["unknown_ids"] == ["hyp-0007"]
    assert diff_tool(session, ["hyp-0000"], "hyp-0001")["error_type"] == "unknown_hypothesis"
    assert diff_tool(session, "hyp-0000", "hyp-0000")["error_type"] == "ValueError"


def test_tool_carries_the_warnings_about_either_hypothesis():
    session = _submitted(
        _observed(_phase("A", 4.0)), [("A", 4.0)], [("A", 4.0), ("Z", 7.77)], [("B", 4.4)]
    )
    # 他の仮説だけの警告は除き、全体への注意 (仮の構造、背景の多さ) は落とさない
    notes = ("hyp-0001 が怪しい", "hyp-0002 が怪しい", "全体の注意")
    session = dataclasses.replace(
        session, search_result=dataclasses.replace(session.search_result, warnings=notes)
    )
    assert diff_tool(session, "hyp-0000", "hyp-0001")["warnings"] == [notes[0], notes[2]]
    # エンジンの警告 (特殊位置の吸着など) は別の欄にある
    session = dataclasses.replace(
        session, search_result=dataclasses.replace(session.search_result, backend_warnings=("吸着",))
    )
    assert diff_tool(session, "hyp-0000", "hyp-0001")["warnings"] == [notes[0], notes[2], "吸着"]


def test_tool_reports_the_cif_angles_topas_used():
    """TOPAS は CIF の角度で計算し、渡された角度 (既定 90) のまま相を返す。"""
    from pathlib import Path

    from tsumugin.autorietveld.cell_refine import _cif_cell

    cif = next(
        str(p) for p in sorted(Path("docs/benchmark/testdata").rglob("*.cif"))
        if any(abs(float(v) - 90) > 1 for v in tuple(_cif_cell(str(p)))[3:])
    )
    session = _submitted(_observed(_phase("A", 4.0)), [("A", 4.0)], [("B", 4.4)])
    result = session.search_result
    hyps = {
        k: dataclasses.replace(h, phases=(h.phases[0].with_updates(structure_ref=cif),))
        for k, h in result.hypotheses.items()
    }

    class Topas(SimulatedBackend):
        name = "topas"

    def with_hypotheses(found):
        return dataclasses.replace(
            session, backend=Topas(), search_result=dataclasses.replace(result, hypotheses=found)
        )

    # CIF を読めなければ、渡された 90 度を精密化の結果のように見せない
    lost = {
        k: dataclasses.replace(h, phases=(h.phases[0].with_updates(phase_ref="A", structure_ref="無い.cif"),))
        for k, h in hyps.items()
    }
    out = diff_tool(with_hypotheses(lost), "hyp-0000", "hyp-0001")
    row = out["phases"]["common"][0]
    assert row["a"]["lattice"]["beta"] is None and row["a"]["volume"] is None
    assert row["delta"]["volume_pct"] is None and out["basin"]["same_basin"] is None
    assert any("CIF を読めない" in w for w in out["warnings"])
    json.dumps(out, allow_nan=False)

    # CIF の無い相は、渡された角度によらず 90 度の仮の構造で計算される
    bare = {
        k: dataclasses.replace(h, phases=(h.phases[0].with_updates(
            phase_ref="A", lattice=LatticeParams(4.0, 4.0, 4.0, gamma=g)),))
        for (k, h), g in zip(result.hypotheses.items(), (90.0, 120.0))
    }
    row = diff_tool(with_hypotheses(bare), "hyp-0000", "hyp-0001")["phases"]["common"][0]
    assert row["delta"]["gamma_deg"] == 0 and row["delta"]["volume_pct"] == 0

    session = with_hypotheses(hyps)
    cell = diff_tool(session, "hyp-0000", "hyp-0001")["phases"]["only_in_a"][0]["lattice"]
    assert [cell[k] for k in ("alpha", "beta", "gamma")] == [
        float(v) for v in tuple(_cif_cell(cif))[3:]
    ]


# ---------------------------------------------------------------------------
# 実 GSAS-II: 計算し直したパターンが、精密化の Rwp を再現すること
# ---------------------------------------------------------------------------


@pytest.mark.gsas
@pytest.mark.skipif(not gsasii_available(), reason="GSAS-II 未導入")
@pytest.mark.parametrize("terms", [0, 6])
def test_gsas_residual_reproduces_the_refinement(terms):
    backend = GSASIIBackend()
    truth = [_phase("A", 4.0, 1.0), _phase("B", 5.3, 0.5)]
    y = backend.simulate(truth, GRID)
    y = y * (5000.0 / y.max()) + (100 + GRID if terms else 30.0)
    one, two = _fit(y, [_phase("A", 4.0)], [_phase("A", 4.0), _phase("B", 5.3)],
                    terms=terms, backend=backend)
    diff = _diff(y, one, two, terms=terms, backend=backend)
    assert diff.residual_note is None and diff.regions
    assert all(r.chi2_a > r.chi2_b for r in diff.regions[:3])
    assert diff.regions[0].net_a > 0.05


@pytest.mark.gsas
@pytest.mark.skipif(not gsasii_available(), reason="GSAS-II 未導入")
def test_gsas_same_fit_from_another_start_is_one_basin():
    backend = GSASIIBackend()
    y = backend.simulate([_phase("A", 4.0)], GRID)
    y = y * (5000.0 / y.max()) + 1.0
    x, z = _fit(y, [_phase("A", 4.0)], [_phase("A", 4.0, 20.0)], terms=0, backend=backend)
    assert abs(x.phases[0].scale / z.phases[0].scale - 1) > 0.02  # 倍率はヒストグラムへ逃げている
    diff = _diff(y, x, z, terms=0, backend=backend)
    assert diff.same_basin is True and "実質同じ" in diff.residual_note


@pytest.mark.gsas
@pytest.mark.skipif(not gsasii_available(), reason="GSAS-II 未導入")
def test_gsas_residual_uses_the_refined_angle_of_a_monoclinic_phase():
    backend = GSASIIBackend()
    cif = "docs/benchmark/testdata/m9/cucr2o4/CuO.cif"  # β = 99.83
    def cuo(beta):
        cell = LatticeParams(4.683, 3.4226, 5.1288, beta=beta)
        return PhaseInstance("CuO", cell, structure_ref=cif)

    y = backend.simulate_refined([cuo(100.1)], GRID)
    assert not np.allclose(y, backend.simulate([cuo(100.1)], GRID))  # simulate は CIF の角度のまま
    y = y * (5000.0 / y.max()) + 100 + GRID
    one, two = _fit(y, [cuo(99.83)], [_phase("A", 4.0)], backend=backend)
    assert one.phases[0].lattice.beta == pytest.approx(100.1, abs=0.05)
    diff = _diff(y, one, two, backend=backend)
    assert diff.residual_note is None and diff.regions
    assert all(r.chi2_a < r.chi2_b for r in diff.regions)
