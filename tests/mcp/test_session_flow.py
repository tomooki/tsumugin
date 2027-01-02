"""投入 → 一覧 → 比較 → 採択 → 確認待ちが **MCP サーバ越しに JSON だけで** つながること (Issue #125)。

各ツールの単体テストは ``search_result`` を手で差し込んだ session を使うので、「投入の結果を session へ
残すコードが無い」「相の JSON を変換していない」「起動口が ReviewQueue を注入していない」を検出できず、
session 系ツールは全て緑のまま実運用では到達不能だった。ここでは起動口と同じ ``build_session`` と
実サーバの call_tool ハンドラだけを使い、``AnalysisSession`` へ値を差し込まない。
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from tsumugin.backends.simulated import SimulatedBackend
from tsumugin.joint.model import JointHistogram
from tsumugin.mcp.__main__ import build_session
from tsumugin.mcp._session_spec import (
    candidate_sets_from_spec,
    engine_notes,
)
from tsumugin.mcp.tools import (
    SESSION_TRANSITIONS,
    accept_hypothesis,
    compare_hypotheses,
    list_hypotheses,
    list_review_queue,
    submit_analysis,
)
from tsumugin.model import LatticeParams, PhaseInstance

GRID = np.arange(20.0, 80.0, 0.05)


def _p(a: float, ref: str, **extra: object) -> dict:
    return {"phase_ref": ref, "lattice": {"a": a, "b": a, "c": a}, **extra}


def _pattern(*cells: float) -> list[float]:
    phases = [PhaseInstance(f"T{i}", LatticeParams(a, a, a)) for i, a in enumerate(cells)]
    return SimulatedBackend().simulate(phases, GRID).tolist()


class _Client:
    """実サーバの call_tool ハンドラへ JSON を往復させる (③ と同じ入口)。"""

    def __init__(self) -> None:
        pytest.importorskip("mcp")
        from tsumugin.mcp.server import create_mcp_server

        self._server = create_mcp_server(build_session("simulated"))

    def __call__(self, name: str, **arguments: object) -> dict:
        import anyio
        import mcp.types as t

        request = t.CallToolRequest(
            method="tools/call",
            params=t.CallToolRequestParams(name=name, arguments=json.loads(json.dumps(arguments))),
        )

        async def _run() -> object:
            return await self._server.request_handlers[t.CallToolRequest](request)

        return json.loads(anyio.run(_run).root.content[0].text)

    def submit(self, intensity: list[float], sets: list, **extra: object) -> dict:
        return self(
            "submit_analysis",
            two_theta=GRID.tolist(),
            intensity=intensity,
            candidate_phase_sets=sets,
            **extra,
        )


# ---------------------------------------------------------------------------
# 縦串 (実サーバ)
# ---------------------------------------------------------------------------


@pytest.mark.mcp
def test_submitted_hypotheses_are_listed_compared_and_accepted():
    call = _Client()
    submitted = call.submit(_pattern(4.0), [[_p(4.005, "A")], [_p(4.4, "B")]])
    assert "error" not in submitted
    ids = [r["id"] for r in submitted["ranked"]]

    listed = call("list_hypotheses")
    assert [r["id"] for r in listed["ranked"]] == ids
    assert listed["ranked"][0]["phases"][0]["phase_ref"] == "A"
    # 投入の応答と一覧で数字が食い違わない
    assert listed["ranked"][0]["rwp"] == submitted["ranked"][0]["rwp"]

    compared = call("compare_hypotheses", hypothesis_ids=ids)
    assert [c["id"] for c in compared["compared"]] == ids

    diff = call("diff_hypotheses", hypothesis_a=ids[0], hypothesis_b=ids[1])
    assert diff["evidence"]["better"] == ids[0]
    assert diff["fit"]["rwp"]["a"] == submitted["ranked"][0]["rwp"]
    assert diff["residual"]["note"] is None and diff["residual"]["regions"]

    accepted = call("accept_hypothesis", hypothesis_id=ids[0], by="agent")
    assert accepted["status"] == "accepted"
    assert call("revert", hypothesis_id=ids[0])["status"] == "superseded"


@pytest.mark.mcp
def test_unexplained_peaks_reach_the_review_queue():
    call = _Client()
    # 4.0 Å と 5.3 Å の 2 相の観測に、4.0 Å の相だけを候補として渡す
    submitted = call.submit(_pattern(4.0, 5.3), [[_p(4.0, "A")]])
    assert "unknown_phase" in submitted["escalations"]
    listed = call("list_hypotheses")
    assert listed["unknown_phase_flag"] is True
    assert listed["unmatched_observed"]
    assert listed["escalations"] == submitted["escalations"]

    # 採択を待たずに確認待ちへ積まれ、採択しても増えない
    queue = call("list_review_queue")
    assert "unknown_phase" in [it["reason"] for it in queue["items"]]
    assert [it["item_id"] for it in queue["items"]] == submitted["review_items"]
    call("accept_hypothesis", hypothesis_id="hyp-0000", by="human")
    assert call("list_review_queue") == queue
    done = call("resolve_review_item", item_id=queue["items"][0]["item_id"], note="確認した")
    assert done["status"] == "resolved"


@pytest.mark.mcp
def test_json_histograms_are_refused_with_the_tool_to_use():
    call = _Client()
    y = _pattern(4.0)
    hist = {"two_theta": GRID.tolist(), "intensity": y, "probe": "neutron_tof"}
    out = call.submit(y, [[_p(4.0, "A")]], histograms=[hist])
    assert out["error_type"] == "ValueError" and "auto_rietveld" in out["error"]


def test_joint_results_are_kept_for_direct_callers():
    import dataclasses

    y = np.asarray(_pattern(4.0))
    out, after = SESSION_TRANSITIONS["submit_analysis"](
        build_session("simulated"),
        GRID,
        y,
        [[_p(4.0, "A")]],
        histograms=(JointHistogram(two_theta=GRID, intensity=y),),
    )
    assert out["mode"] == "joint" and out["verified_ids"] == ["hyp-0000"]
    assert after.verification is not None and list_hypotheses(after)["n_hypotheses"] == 1
    # joint 検証だけが失敗した仮説も採択しない
    bad = dataclasses.replace(
        after.verification.verified[0],
        metrics=dataclasses.replace(
            after.verification.verified[0].metrics, chi2=float("inf"), rwp=float("inf")
        ),
    )
    broken = dataclasses.replace(
        after, verification=dataclasses.replace(after.verification, verified=(bad,))
    )
    assert accept_hypothesis(broken, "hyp-0000", by="human")["error"] == "not_refined"
    assert list_hypotheses(broken)["ranked"][0]["probability"] is None
    # 次の単一パターン投入は、前の joint 検証を引きずらない
    _, after = SESSION_TRANSITIONS["submit_analysis"](after, GRID, y, [[_p(4.0, "A")]])
    assert after.verification is None


@pytest.mark.parametrize("level", [0.0, 5.0])
def test_measurement_without_peaks_is_not_clear_to_accept(level):
    out = submit_analysis(
        build_session("simulated"), GRID, np.full_like(GRID, level), [[_p(4.0, "A")]]
    )
    assert "unknown_phase" in out["escalations"]
    assert any("フラットパターン" in w for w in out["warnings"])


@pytest.mark.mcp
def test_resubmission_replaces_results_and_says_so():
    call = _Client()
    first = call.submit(_pattern(4.0), [[_p(4.0, "A")], [_p(4.4, "B")]])
    assert first["submission"] == 1
    assert not any("置き換え" in w for w in first["warnings"])
    second = call.submit(_pattern(4.4), [[_p(4.4, "C")]])
    assert second["submission"] == 2
    assert any("置き換え" in w for w in second["warnings"])
    listed = call("list_hypotheses")["ranked"][0]
    assert listed["phases"][0]["phase_ref"] == "C"
    assert listed["id"] == second["ranked"][0]["id"] == "s2-hyp-0000"


@pytest.mark.mcp
def test_accepted_ids_do_not_collide_across_submissions():
    call = _Client()
    call.submit(_pattern(4.0), [[_p(4.0, "A")]])
    call("accept_hypothesis", hypothesis_id="hyp-0000", by="agent")
    call.submit(_pattern(4.4), [[_p(4.4, "C")]])
    # 前の投入の id を今回の仮説と取り違えて採択しない
    assert call("accept_hypothesis", hypothesis_id="hyp-0000", by="agent")["status"] == "error"
    assert call("revert", hypothesis_id="s2-hyp-0000")["error"] == "not_accepted"
    assert call("accept_hypothesis", hypothesis_id="s2-hyp-0000", by="agent")["status"] == "accepted"
    # 前の採択は上書きされず、取り消せる
    assert call("revert", hypothesis_id="hyp-0000")["status"] == "superseded"


@pytest.mark.mcp
def test_failed_submission_keeps_previous_results():
    call = _Client()
    call.submit(_pattern(4.0), [[_p(4.0, "A")]])
    assert call.submit(_pattern(4.0), [[{"phase_ref": "X"}]])["error_type"] == "ValueError"
    assert call("list_hypotheses")["ranked"][0]["phases"][0]["phase_ref"] == "A"


# ---------------------------------------------------------------------------
# 起動口・縮退
# ---------------------------------------------------------------------------


def test_launcher_session_has_a_review_queue_on_the_shared_ledger():
    session = build_session("simulated")
    assert list_review_queue(session)["status"] == "ok"
    session.selection.review_queue.add("close_competitor")
    assert session.ledger.entries[-1].kind == "review_add"


class _NoSimulate:
    """精密化はできるが計算パターンを出せないエンジン (GSAS の計算失敗の代役)。"""

    name = "nosim"

    def __init__(self) -> None:
        self._inner = SimulatedBackend()

    def refine(self, model, *, max_cycles: int = 20):
        return self._inner.refine(model, max_cycles=max_cycles)

    def simulate(self, phases, two_theta):
        raise RuntimeError("計算できない")


def test_unmatched_peak_check_failure_is_reported_not_silent():
    import dataclasses

    session = dataclasses.replace(build_session("simulated"), backend=_NoSimulate())
    out = submit_analysis(session, GRID, _pattern(4.0), [[_p(4.0, "A")]])
    assert out["ranked"][0]["rwp"] is not None  # 精密化の結果は捨てない
    assert any("未知相" in w and "計算できない" in w for w in out["warnings"])
    assert "unknown_phase" in out["escalations"]  # 調べていないのに採択してよい顔をしない


def test_empty_phase_set_is_refused_next_to_real_ones():
    out = submit_analysis(build_session("simulated"), GRID, _pattern(4.0), [[_p(4.0, "A")], []])
    assert out["error_type"] == "ValueError" and "[1]" in out["error"]


def test_guard_of_a_losing_candidate_does_not_escalate(monkeypatch):
    import dataclasses

    from tsumugin.mcp import tools as t

    real = t.analyze_single_pattern

    def loser_escalated(*args, **kwargs):
        analysis = real(*args, **kwargs)
        reports = dict(analysis.reports)
        reports["hyp-0001"] = dataclasses.replace(reports["hyp-0001"], escalated=True)
        return dataclasses.replace(analysis, reports=reports)

    monkeypatch.setattr(t, "analyze_single_pattern", loser_escalated)
    out = submit_analysis(
        build_session("simulated"), GRID, _pattern(4.0), [[_p(4.0, "A")], [_p(4.6, "B")]]
    )
    assert "guard_escalated" not in out["escalations"]


def test_export_uses_the_wavelength_of_the_refinement(monkeypatch, tmp_path):
    from tsumugin.mcp import tools as t

    seen: dict = {}
    monkeypatch.setattr(t, "_export_gpx", lambda path, *a, **kw: seen.update(kw) or str(path))
    _, after = SESSION_TRANSITIONS["submit_analysis"](
        build_session("simulated"), GRID, _pattern(4.0), [[_p(4.0, "A")]]
    )
    after.backend.wavelength = 0.7
    out = t.export_gpx(after, str(tmp_path / "x.gpx"), "hyp-0000")
    assert seen["wavelength"] == 0.7 and out["wavelength"] == 0.7


def test_all_failed_candidates_stay_serializable_and_escalate():
    import dataclasses

    class _Failing(SimulatedBackend):
        def refine(self, model, *, max_cycles: int = 20):
            result = super().refine(model, max_cycles=max_cycles)
            return dataclasses.replace(result, chi2=float("inf"), rwp=float("inf"))

    session = dataclasses.replace(build_session("simulated"), backend=_Failing())
    out, after = SESSION_TRANSITIONS["submit_analysis"](
        session, GRID, _pattern(4.0), [[_p(4.0, "A")], [_p(4.4, "B")]]
    )
    listed = list_hypotheses(after)
    json.dumps([out, listed], allow_nan=False)
    assert [r["rwp"] for r in listed["ranked"]] == [None, None]
    # 比べていない仮説に確率や良好解の印を付けない
    assert [r["probability"] for r in listed["ranked"]] == [None, None]
    assert not any(r["in_good_cluster"] for r in listed["ranked"])
    assert "all_high_r" in out["escalations"] and "unknown_phase" in out["escalations"]


def test_a_candidate_that_failed_to_refine_is_named():
    import dataclasses

    class _FailsOnB(SimulatedBackend):
        def refine(self, model, *, max_cycles: int = 20):
            result = super().refine(model, max_cycles=max_cycles)
            if model.phases[0].phase_ref != "B":
                return result
            return dataclasses.replace(result, chi2=float("inf"), rwp=float("inf"))

    session = dataclasses.replace(build_session("simulated"), backend=_FailsOnB())
    out, after = SESSION_TRANSITIONS["submit_analysis"](
        session, GRID, _pattern(4.0), [[_p(4.0, "A")], [_p(4.4, "B")]]
    )
    assert any("hyp-0001" in w and "失敗" in w for w in out["warnings"])
    assert any("hyp-0001" in w for w in list_hypotheses(after)["warnings"])
    compared = compare_hypotheses(after, ["hyp-0000", "hyp-0001"])
    assert compared["failed_ids"] == ["hyp-0001"]
    assert {c["id"]: c["probability"] for c in compared["compared"]}["hyp-0001"] is None
    # 精密化していない仮説は採択できない
    refused = accept_hypothesis(after, "hyp-0001", by="human")
    assert refused["error"] == "not_refined" and not after.selection.accepted
    after.selection.set_mode("human")
    assert accept_hypothesis(after, "hyp-0001", by="agent")["error"] == "not_refined"
    assert accept_hypothesis(after, "hyp-0000", by="agent")["status"] == "recommend_only"


@pytest.mark.parametrize("factor", [float("inf"), 1.3])  # 発散 / ガード未満の悪化
def test_a_candidate_stuck_at_its_starting_point_is_named(factor):
    import dataclasses

    class _DivergesOnB(SimulatedBackend):
        def refine(self, model, *, max_cycles: int = 20):
            result = super().refine(model, max_cycles=max_cycles)
            if model.phases[0].phase_ref != "B" or "phase0.lattice.a" not in model.free_params:
                return result
            start = super().refine(dataclasses.replace(model, free_params=frozenset()))
            return dataclasses.replace(
                result, phases=model.phases, chi2=start.chi2 * factor, rwp=start.rwp * factor
            )

    session = dataclasses.replace(build_session("simulated"), backend=_DivergesOnB())
    out = submit_analysis(session, GRID, _pattern(4.0), [[_p(4.0, "A")], [_p(4.4, "B")]])
    assert next(r for r in out["ranked"] if r["id"] == "hyp-0001")["rwp"] is not None
    assert any("hyp-0001" in w and "lattice_zero" in w for w in out["warnings"])


def test_background_noise_is_not_an_unknown_phase():
    clean = np.asarray(_pattern(4.0))
    counts = np.random.default_rng(0).poisson(clean / clean.max() * 10000 + 600).astype(float)
    out, after = SESSION_TRANSITIONS["submit_analysis"](
        build_session("simulated"), GRID, counts, [[_p(4.0, "A")]]
    )
    assert list_hypotheses(after)["unmatched_observed"] == []
    # エンジンは背景を合わせない。Rwp が大きい理由を相の間違いと取り違えさせない
    assert any("背景" in w for w in out["warnings"])
    clean_out = submit_analysis(build_session("simulated"), GRID, clean, [[_p(4.0, "A")]])
    assert clean_out["warnings"] == []


# 強度が計数でも、規格化した値でも、背景を引いた値でも同じに答える
@pytest.mark.parametrize("prepare", [lambda y: y, lambda y: y / y.max() * 100, lambda y: y - 60])
@pytest.mark.parametrize("step", [0.01, 0.05])
def test_counting_noise_on_peak_flanks_is_not_an_unknown_phase(step, prepare):
    grid = np.arange(20.0, 80.0, step)
    phases = [PhaseInstance("A", LatticeParams(4.0, 4.0, 4.0))]
    minor = [PhaseInstance("B", LatticeParams(5.3, 5.3, 5.3), scale=0.15)]
    engine = SimulatedBackend()
    rng = np.random.default_rng(0)

    def listed(model: list[PhaseInstance]) -> dict:
        clean = engine.simulate(model, grid)
        counts = prepare(rng.poisson(clean * 2000 + 60).astype(float))
        _, after = SESSION_TRANSITIONS["submit_analysis"](
            build_session("simulated"), grid, counts, [[_p(4.0, "A")]]
        )
        return list_hypotheses(after)

    assert listed(phases)["unmatched_observed"] == []
    # 雑音に寛容にしたことで、本物の弱い相を消していない
    found = [p["position"] for p in listed(phases + minor)["unmatched_observed"]]
    first = engine.simulate(minor, grid)
    assert any(abs(pos - grid[int(first.argmax())]) < 0.1 for pos in found)


def test_a_line_near_the_detection_limit_is_not_an_unknown_phase():
    import dataclasses

    def fall(rate: float) -> np.ndarray:
        return np.exp(-rate * (GRID - GRID[0]))

    class _Falling(SimulatedBackend):
        def simulate(self, phases, two_theta):
            return super().simulate(phases, two_theta) * fall(0.09)

    # 観測だけが下限 (最強線の 5 %) を少し超える線がある
    session = dataclasses.replace(build_session("simulated"), backend=_Falling())
    observed = np.asarray(_pattern(4.0)) * fall(0.08)
    _, after = SESSION_TRANSITIONS["submit_analysis"](session, GRID, observed, [[_p(4.0, "A")]])
    listed = list_hypotheses(after)
    assert listed["unmatched_observed"] == []
    assert len(listed["loosely_explained_observed"]) == 1  # 数えなかったことは残す


def test_peaks_dropped_as_indistinct_are_listed():
    grid = np.arange(20.0, 80.0, 0.05)
    clean = SimulatedBackend().simulate([PhaseInstance("A", LatticeParams(4.0, 4.0, 4.0))], grid)
    counts = np.random.default_rng(1).poisson(clean * 60 + 40).astype(float)
    _, after = SESSION_TRANSITIONS["submit_analysis"](
        build_session("simulated"), grid, counts, [[_p(4.0, "A")]]
    )
    listed = list_hypotheses(after)
    assert listed["indistinct_observed"] and set(listed["indistinct_observed"][0]) == {
        "position", "height"
    }


def test_large_uncounted_peaks_are_reported():
    y = _with_kalpha2(4.0)
    out = submit_analysis(build_session("simulated"), FINE, y, [[_p(4.0, "A")]], kalpha2={})
    assert any("loosely_explained_observed" in w for w in out["warnings"])


def test_joint_submission_is_not_told_to_use_kalpha2():
    y = _with_kalpha2(4.0)
    joint = (JointHistogram(two_theta=FINE, intensity=y),)
    out = submit_analysis(
        build_session("simulated"), FINE, y, [[_p(4.0, "A")]], histograms=joint
    )
    assert not any("kalpha2" in w for w in out["warnings"])


def test_smoothed_input_is_reported():
    raw = np.random.default_rng(0).poisson(np.asarray(_pattern(4.0)) * 300 + 60).astype(float)
    args = (build_session("simulated"), GRID)
    smooth = np.convolve(raw, np.full(5, 0.2), "same")
    assert any("平滑化" in w for w in submit_analysis(*args, smooth, [[_p(4.0, "A")]])["warnings"])
    assert not any("平滑化" in w for w in submit_analysis(*args, raw, [[_p(4.0, "A")]])["warnings"])


def test_missing_lines_are_hidden_only_by_bumps_of_their_height():
    from tsumugin.search import HypothesisTreeSearch, Peak
    from tsumugin.search.matcher import UnmatchedPeakReport

    line = PhaseInstance("A", LatticeParams(4.0, 4.0, 4.0))
    pattern = SimulatedBackend().simulate([line], GRID)
    where = float(GRID[int(pattern.argmax())])
    report = UnmatchedPeakReport((), (where,), False, explained_observed=(Peak(50.0, 100.0),))
    search = HypothesisTreeSearch(SimulatedBackend())

    def seen(height: float) -> bool:
        return search._maybe_seen(where, GRID, [pattern], report, (Peak(where + 0.05, height),))

    assert seen(50.0) and not seen(8.0)


def _with_kalpha2(*cells: float) -> np.ndarray:
    phases = [PhaseInstance(f"T{i}", LatticeParams(a, a, a)) for i, a in enumerate(cells)]
    primary = SimulatedBackend(peak_fwhm=0.08).simulate(phases, FINE)
    second = SimulatedBackend(peak_fwhm=0.08, wavelength=1.544398).simulate(phases, FINE)
    return primary + 0.5 * second


FINE = np.arange(20.0, 100.0, 0.01)


@pytest.mark.mcp
def test_kalpha2_lines_are_not_an_unknown_phase_when_declared():
    call = _Client()

    def submit(y: np.ndarray, **extra: object) -> tuple[dict, list[dict]]:
        out = call(
            "submit_analysis",
            two_theta=FINE.tolist(),
            intensity=y.tolist(),
            candidate_phase_sets=[[_p(4.0, "A")]],
            **extra,
        )
        return out, call("list_hypotheses")["unmatched_observed"]

    # 指定が無ければ未知相の疑いを残し、何を指定すればよいかを言う
    out, left = submit(_with_kalpha2(4.0))
    assert left and any("kalpha2" in w for w in out["warnings"])
    out, left = submit(_with_kalpha2(4.0), kalpha2={})
    assert left == [] and not any("kalpha2" in w for w in out["warnings"])
    # 本物の未知相は Kα2 を指定しても残る
    _, left = submit(_with_kalpha2(4.0, 5.3), kalpha2={})
    assert left
    assert submit(_with_kalpha2(4.0), kalpha2={"ratio": 0.5})[0]["error_type"] == "ValueError"


def test_kalpha2_needs_its_ratio_when_the_wavelength_is_not_copper():
    session = build_session("simulated")
    session.backend.wavelength = 0.7093
    y = session.backend.simulate([PhaseInstance("A", LatticeParams(4.0, 4.0, 4.0))], GRID)
    args = (session, GRID, y, [[_p(4.0, "A")]])
    assert "wavelength_ratio" in submit_analysis(*args, kalpha2={})["error"]
    assert "error" not in submit_analysis(*args, kalpha2={"wavelength_ratio": 1.00604})


def test_uneven_two_theta_step_is_reported():
    uneven = np.concatenate([np.arange(20, 60, 0.01), np.arange(60, 100, 0.05)])
    y = SimulatedBackend().simulate([PhaseInstance("A", LatticeParams(4.0, 4.0, 4.0))], uneven)
    out = submit_analysis(build_session("simulated"), uneven, y, [[_p(4.0, "A")]])
    assert any("間隔" in w for w in out["warnings"])


def test_a_pattern_lost_in_noise_is_not_called_empty():
    noise = np.random.default_rng(1).poisson(np.full_like(GRID, 50.0)).astype(float)
    out = submit_analysis(build_session("simulated"), GRID, noise, [[_p(4.0, "A")]])
    assert "unknown_phase" in out["escalations"]
    assert any("区別できる" in w for w in out["warnings"])


def test_kalpha2_is_refused_where_it_would_be_ignored():
    y = np.asarray(_pattern(4.0))
    out = submit_analysis(
        build_session("simulated"), GRID, y, [[_p(4.0, "A")]],
        histograms=(JointHistogram(two_theta=GRID, intensity=y),), kalpha2={},
    )
    assert out["error_type"] == "ValueError" and "kalpha2" in out["error"]


def test_comparison_names_ids_it_could_not_compare():
    _, after = SESSION_TRANSITIONS["submit_analysis"](
        build_session("simulated"), GRID, _pattern(4.0), [[_p(4.0, "A")]]
    )
    out = compare_hypotheses(after, ["hyp-0000", "hyp-0009"])
    assert len(out["compared"]) == 1 and out["unknown_ids"] == ["hyp-0009"]
    assert compare_hypotheses(after, ["hyp-0009"])["error_type"] == "unknown_hypothesis"
    assert compare_hypotheses(build_session("simulated"), ["x"])["error_type"] == "no_search_result"


def test_placeholder_structure_is_reported_for_real_engines():
    # structure_ref の無い相を GSAS/TOPAS は仮の構造で計算する。順位は出るので黙っていると気づけない
    import dataclasses

    class _FakeGsas(SimulatedBackend):
        name = "gsasii"

    session = dataclasses.replace(build_session("simulated"), backend=_FakeGsas())
    out, after = SESSION_TRANSITIONS["submit_analysis"](
        session, GRID, _pattern(4.0), [[_p(4.0, "A")], [_p(4.4, "B", structure_ref="b.cif")]]
    )
    hits = [w for w in out["warnings"] if "structure_ref" in w]
    assert len(hits) == 1 and "A" in hits[0] and "B" not in hits[0]
    assert hits[0] in list_hypotheses(after)["warnings"]


def test_settings_the_engine_ignores_are_reported(tmp_path):
    cif = tmp_path / "hex.cif"
    cif.write_text(
        "data_x\n_cell_length_a 3\n_cell_length_b 3\n_cell_length_c 5\n_cell_angle_alpha 90\n"
        "_cell_angle_beta 90\n_cell_angle_gamma 120\n_symmetry_space_group_name_H-M 'P 1'\n"
        "loop_\n_atom_site_label\n_atom_site_type_symbol\n_atom_site_fract_x\n"
        "_atom_site_fract_y\n_atom_site_fract_z\nNi1 Ni 0 0 0\n"
    )

    def notes(engine: str = "gsasii", gamma: float = 120.0, **extra: object) -> tuple[str, ...]:
        cell = {"a": 3, "b": 3, "c": 5, "gamma": gamma}
        phase = {"phase_ref": "H", "lattice": cell, "structure_ref": str(cif), **extra}
        return engine_notes(engine, candidate_sets_from_spec([[phase]]))

    assert notes() == ()
    assert "occupancies" in notes(occupancies={"Ni1": 0.5})[0]
    assert "角度" in notes(gamma=100.0)[0]
    assert notes("simulated", occupancies={"Ni1": 0.5}) == ()


# ---------------------------------------------------------------------------
# JSON 変換
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        [],
        [[]],
        "A",
        [_p(4.0, "A")],  # 相集合の入れ子を忘れた
        [[{"phase_ref": "A"}]],
        [[_p(4.0, "A", cif_path="a.cif")]],  # 黙って仮の構造になるキーの書き間違い
        [[{"phase_ref": "A", "lattice": {"a": 4, "b": 4, "c": 4, "gama": 120}}]],
        [[_p(0.0, "A")]],
        [[_p(float("nan"), "A")]],
        [[_p("x", "A")]],
        [[_p(4.0, None)]],
        [[_p(4.0, "A", scale=float("nan"))]],
        [[_p(4.0, "A", wt_frac=0.0)]],
        [[_p(4.0, "A", occupancies={"Ni": float("inf")})]],
    ],
)
def test_bad_candidate_sets_are_refused(spec):
    with pytest.raises(ValueError):
        candidate_sets_from_spec(spec)


def test_candidate_sets_accept_dicts_and_instances():
    inst = PhaseInstance("A", LatticeParams(4, 4, 4))
    out = candidate_sets_from_spec([[inst], [_p(4.4, "B", structure_ref="b.cif")]])
    assert out[0][0] is inst
    assert out[1][0].structure_ref == "b.cif"


@pytest.mark.parametrize("tt,y",
    [
        ([], []),
        ([1.0, 2.0], [1.0]),
        ([1.0, 2.0], [1.0, float("nan")]),
        ([2.0, 1.0], [1.0, 1.0]),  # 逆順は正しい相の Rwp を黙って悪くする
    ],
)
def test_bad_pattern_is_refused_instead_of_ranked(tt, y):
    out = submit_analysis(build_session("simulated"), tt, y, [[_p(4.0, "A")]])
    assert out["error_type"] == "ValueError"


# ---------------------------------------------------------------------------
# 実 GSAS-II (実構造の CIF を渡し、波長も Cu Kα1 以外にする)
# ---------------------------------------------------------------------------


def _rock_salt_cif(path: Path, cation: str, a: float) -> None:
    structure = pytest.importorskip("pymatgen.core")
    from pymatgen.io.cif import CifWriter

    crystal = structure.Structure.from_spacegroup(
        "Fm-3m", structure.Lattice.cubic(a), [cation, "Cl"], [[0, 0, 0], [0.5, 0.5, 0.5]]
    )
    CifWriter(crystal, symprec=1e-3).write_file(path)


@pytest.mark.gsas
def test_real_engine_flow_from_cif_to_gpx(tmp_path):
    pytest.importorskip("GSASII")
    from tsumugin.mcp.tools import export_gpx

    def phase(ref: str, cation: str, a: float) -> dict:
        path = tmp_path / f"{ref}.cif"
        _rock_salt_cif(path, cation, a)
        return _p(a, ref, structure_ref=str(path))

    nacl, kcl = phase("NaCl", "Na", 5.64), phase("KCl", "K", 6.29)
    session = build_session("gsasii", 0.7)
    tt = np.arange(8.0, 40.0, 0.02)

    def observed(*phases: dict) -> np.ndarray:
        return session.backend.simulate(candidate_sets_from_spec([list(phases)])[0], tt)

    out, after = SESSION_TRANSITIONS["submit_analysis"](session, tt, observed(nacl), [[nacl], [kcl]])
    assert out["ranked"][0]["id"] == "hyp-0000" and out["ranked"][0]["rwp"] < 1.0
    # KCl はデータに無いので、消えたことだけが伝わる
    assert all("スケールが 0" in w and "(KCl)" in w for w in out["warnings"])
    assert out["escalations"] == []
    exported = export_gpx(after, str(tmp_path / "o.gpx"), "hyp-0000")
    assert exported["status"] == "ok" and exported["wavelength"] == 0.7
    assert (tmp_path / "o.gpx").exists()

    # KCl を候補に入れ忘れた 2 相の観測は、説明できないピークとして上がる
    mixed, _ = SESSION_TRANSITIONS["submit_analysis"](after, tt, observed(nacl, kcl), [[nacl]])
    assert "unknown_phase" in mixed["escalations"]


@pytest.mark.gsas
@pytest.mark.parametrize("coarse", [0.04, 0.5])
def test_real_engine_judges_unevenly_spaced_patterns(tmp_path, coarse):
    pytest.importorskip("GSASII")
    path = tmp_path / "NaCl.cif"
    _rock_salt_cif(path, "Na", 5.64)
    nacl = _p(5.64, "NaCl", structure_ref=str(path))
    session = build_session("gsasii")
    fine = np.arange(20.0, 100.0, 0.01)
    clean = session.backend.simulate(candidate_sets_from_spec([[nacl]])[0], fine)
    # 先頭だけ粗い。以前は粗い間隔で全域を計算し、細かい区間の線が計算から消えていた
    tt = np.concatenate([np.arange(20.0, 26.0, coarse), np.arange(26.0, 100.0, 0.02)])
    counts = np.random.default_rng(0).poisson(np.interp(tt, fine, clean / clean.max()) * 3000 + 60)
    _, after = SESSION_TRANSITIONS["submit_analysis"](session, tt, counts, [[nacl]])
    assert list_hypotheses(after)["unmatched_observed"] == []
    # GSAS-II が断る点数になる間隔が混じっても計算できる
    close = np.sort(np.append(tt, tt[500] + 3e-4))
    phases = candidate_sets_from_spec([[nacl]])[0]
    assert session.backend.simulate(phases, close).max() > 0
