"""フレーム並列 (#249) — 互いに独立な精密化を並列に回しても結果が逐次と同じであること。"""

from __future__ import annotations

import contextvars
import threading
import time

import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec, ValidityReport
from tsumugin.insitu._parallel import effective_workers, ordered_map
from tsumugin.insitu.anchor import run_anchored_sequential
from tsumugin.insitu.anchor.model import AnchorConfig
from tsumugin.insitu.model import FrameSpec

ALPHA = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
DELTA = PhaseSpec(structure_path="delta.cif", phase_name="new_delta")


# ---------------- ordered_map ----------------


def test_ordered_map_runs_tasks_concurrently_and_keeps_the_input_order():
    """2 本が同時に走らないと Barrier を抜けられない (逐次ならタイムアウトで落ちる)。"""
    barrier = threading.Barrier(2, timeout=5.0)

    def task(x):
        barrier.wait()
        return x * 10

    assert ordered_map(task, [3, 1], max_workers=2) == [30, 10]


def test_ordered_map_with_one_worker_is_the_plain_loop():
    seen: list[str] = []

    def task(x):
        seen.append(threading.current_thread().name)
        return x

    assert ordered_map(task, [1, 2, 3], max_workers=1) == [1, 2, 3]
    assert set(seen) == {threading.current_thread().name}, "1 本でもスレッドを作った"


def test_ordered_map_raises_the_first_failure_in_input_order():
    def task(x):
        if x == 1:
            time.sleep(0.05)  # 後から失敗する方が入力では先
            raise ValueError("first")
        if x == 2:
            raise KeyError("second")
        return x

    with pytest.raises(ValueError, match="first"):
        ordered_map(task, [0, 1, 2], max_workers=3)


def test_ordered_map_carries_the_callers_context_into_the_threads():
    """成果物の命名 (`gpxstore.gpx_context`) は contextvars — worker スレッドで空にならない。"""
    var: contextvars.ContextVar[str] = contextvars.ContextVar("v", default="empty")
    var.set("series-ctx")
    assert ordered_map(lambda _: var.get(), [0, 1, 2], max_workers=3) == ["series-ctx"] * 3


# ---------------- effective_workers ----------------


def test_effective_workers_honours_only_runners_that_declare_it():
    class Topas:
        _parallel_safe = True
        _backend = "topas"

    class Gsas:
        _backend = "gsasii"

    warnings: list[str] = []
    assert effective_workers(4, Topas(), warnings) == 4 and warnings == []
    assert effective_workers(4, Gsas(), warnings) == 1
    assert len(warnings) == 1 and "gsasii" in warnings[0] and "逐次" in warnings[0]
    assert effective_workers(1, Gsas(), warnings) == 1 and len(warnings) == 1, "1 なら警告しない"


@pytest.mark.parametrize("value", [0, -1, True, 2.0])
def test_anchor_config_rejects_a_bad_worker_count(value):
    with pytest.raises(ValueError, match="max_workers"):
        AnchorConfig(max_workers=value)


def test_anchor_config_reads_the_worker_count_from_json():
    assert AnchorConfig.from_dict({"max_workers": 4}).max_workers == 4


# ---------------- 系列: 並列でも逐次と同じ結果 ----------------


def _frames(n):
    return [FrameSpec(data_path=f"f{i}.xye", axis_value=float(i)) for i in range(n)]


def _series(max_workers: int, *, parallel_safe: bool = True):
    """アンカー 3 本 (0, 4, 8) と区間 2 つ。runner は入力から決定論的に結果を作り、同時実行数を数える。"""
    state = {"now": {"anchor": 0, "pass": 0}, "max": {"anchor": 0, "pass": 0}, "prepared": []}
    lock = threading.Lock()

    def identifier(frame):
        i = int(frame.axis_value)
        return (0.9, (ALPHA, DELTA) if i >= 4 else (ALPHA,)) if i in (0, 4, 8) else (0.1, (ALPHA,))

    def runner(frame, phases, cells):
        i = int(frame.axis_value)
        # アンカー確定 (0, 4, 8) と区間のパス (内側) で別々に同時実行数を数える — 片方だけ逐次に
        # 戻っても見落とさない。
        role = "anchor" if i in (0, 4, 8) else "pass"
        with lock:
            state["now"][role] += 1
            state["max"][role] = max(state["max"][role], state["now"][role])
        time.sleep(0.05)
        with lock:
            state["now"][role] -= 1
        names = [p.phase_name for p in phases]
        rwp = 8.0 + 0.1 * i + (0.5 if names == ["alpha"] and i >= 3 else 0.0)
        fracs = {n: 1.0 / len(names) for n in names}
        cells_ = {n: (5.0 + 0.001 * i, 5.0, 5.0, 90.0, 90.0, 90.0) for n in names}
        return AutoRietveldResult(
            stage_results=(), final_rwp=rwp, final_gof=1.0, refined_cells=cells_,
            validity=ValidityReport(passed=True), phase_fractions=fracs, n_obs=2000,
        )

    if parallel_safe:
        runner._parallel_safe = True  # type: ignore[attr-defined]
        runner.prepare_parallel = lambda specs: state["prepared"].append(  # type: ignore[attr-defined]
            sorted({s.phase_name for s in specs})
        )
    result = run_anchored_sequential(
        _frames(9), [ALPHA], runner=runner, identifier=identifier,
        cfg=AnchorConfig(max_workers=max_workers),
    )
    return result, state


def _digest(result):
    return [(f.frame_index, f.rwp, f.phase_names, tuple(sorted(f.refined_cells.items())))
            for f in result.frames]


def test_parallel_anchored_series_gives_the_serial_result():
    serial, s_state = _series(1)
    parallel, p_state = _series(4)
    assert _digest(parallel) == _digest(serial)
    assert parallel.warnings == serial.warnings
    assert s_state["max"] == {"anchor": 1, "pass": 1}
    assert p_state["max"]["anchor"] >= 2, "アンカーの確定が並列に走っていない"
    assert p_state["max"]["pass"] >= 2, "区間の前方/後方パスが並列に走っていない"


def test_shared_caches_are_prepared_before_parallel_anchors():
    """並列のアンカー確定の前に、相の共有キャッシュ (TOPAS の Sg/) を逐次で用意させる。"""
    _, state = _series(4)
    assert state["prepared"] == [["alpha", "new_delta"]]
    _, serial = _series(1)
    assert serial["prepared"] == [], "逐次なのに用意させた"


def test_a_runner_that_cannot_run_in_parallel_falls_back_to_serial_with_a_warning():
    result, state = _series(4, parallel_safe=False)
    assert state["max"] == {"anchor": 1, "pass": 1}
    assert any("逐次で回しました" in w for w in result.warnings)


def test_warnings_from_parallel_tasks_are_merged_in_the_serial_order(monkeypatch):
    """タスクごとの警告 (アンカー・前方・後方) は入力の順で合流する — 並列でも逐次と同じ並び。"""
    from tsumugin.insitu.anchor import engine as anchor_engine
    from tsumugin.insitu.anchor import extract

    original_anchor = extract._refine_anchor

    def anchor_with_warning(i, frame, specs, runner, **kw):
        kw["warn_sink"].append(f"anchor@{i}")
        return original_anchor(i, frame, specs, runner, **kw)

    def wrap(name, label):
        original = getattr(anchor_engine, name)

        def run(seg, frames, runner, charge_constraint, sink, *, cfg=None):
            sink.append(f"{label}@{seg.frame_indices[0]}")
            return original(seg, frames, runner, charge_constraint, sink, cfg=cfg)

        monkeypatch.setattr(anchor_engine, name, run)

    monkeypatch.setattr(extract, "_refine_anchor", anchor_with_warning)
    wrap("refine_segment_forward", "forward")
    wrap("refine_segment_backward", "backward")
    serial, _ = _series(1)
    parallel, _ = _series(4)
    injected = [w for w in serial.warnings if "@" in w and w.split("@")[0] in
                ("anchor", "forward", "backward")]
    assert injected == ["anchor@0", "anchor@4", "anchor@8",
                        "forward@1", "backward@1", "forward@5", "backward@5"]
    assert parallel.warnings == serial.warnings
