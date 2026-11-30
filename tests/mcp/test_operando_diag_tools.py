"""operando 診断 ② 薄い MCP 4 ツール (operando_diag_tools) の純テスト。

SDK 非依存・素の型 dict 応答・json.dumps(allow_nan=False) 安全・決定論を検証する
(docs/design/operando-diagnosis/architecture.md §2)。stub runner のパターンは
tests/insitu/test_repair.py・tests/mcp/test_insitu_tools.py に倣う。
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec, ValidityReport
from tsumugin.insitu.model import FrameRietveldResult, FrameSpec, SequentialRietveldResult
from tsumugin.mcp.insitu_tools import seq_result_to_dict
from tsumugin.mcp.operando_diag_tools import (
    OPERANDO_DIAG_TOOLS,
    assess_data_quality,
    check_phase_set,
    repair_frames,
    residual_report,
)
from tsumugin.mcp.tools import MCP_TOOLS

ALPHA = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
GOOD_CELL = {"alpha": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}


def _frame(i, rwp, fractions, *, cells=None, phase_names=None, refine_failed=False):
    cells = cells or {name: (5.0, 5.0, 5.0, 90.0, 90.0, 90.0) for name in fractions}
    names = phase_names if phase_names is not None else tuple(fractions)
    return FrameRietveldResult(
        frame_index=i,
        axis_value=float(i),
        data_path=f"f{i}.xrdml",
        rwp=rwp,
        gof=1.0,
        refined_cells=cells,
        phase_fractions=fractions,
        phase_names=names,
        refine_failed=refine_failed,
    )


def _autorietveld_result(rwp, cells, fractions, valid=True):
    return AutoRietveldResult(
        stage_results=(),
        final_rwp=rwp,
        final_gof=1.0,
        refined_cells=cells,
        validity=ValidityReport(passed=valid),
        phase_fractions=fractions,
    )


def _base_frames(n=5):
    return [FrameSpec(data_path=f"f{i}.xrdml", axis_value=float(i)) for i in range(n)]


# ===========================================================================
# レジストリ
# ===========================================================================


def test_registry_has_four_tools():
    assert set(OPERANDO_DIAG_TOOLS) == {
        "assess_data_quality",
        "residual_report",
        "check_phase_set",
        "repair_frames",
    }


def test_operando_diag_tools_registered_in_mcp_tools():
    for name in OPERANDO_DIAG_TOOLS:
        assert MCP_TOOLS[name] is OPERANDO_DIAG_TOOLS[name]


# ===========================================================================
# assess_data_quality
# ===========================================================================


def _write_xy(tmp_path, x, y, esd=None, name="pattern.xy"):
    path = tmp_path / name
    with path.open("w", encoding="utf-8") as f:
        for i in range(len(x)):
            if esd is not None:
                f.write(f"{x[i]:.4f} {y[i]:.4f} {esd[i]:.4f}\n")
            else:
                f.write(f"{x[i]:.4f} {y[i]:.4f}\n")
    return str(path)


def test_assess_data_quality_detects_background_subtracted(tmp_path):
    rng = np.random.default_rng(0)
    x = np.linspace(5.0, 60.0, 400)
    y = np.zeros_like(x)
    for c in (15.0, 30.0, 45.0):
        y += 500.0 * np.exp(-0.5 * ((x - c) / 0.2) ** 2)
    # 背景減算済み: ピーク間はほぼ 0 (小さいノイズのみ)、esd=sqrt(強度) 慣習
    y = y + rng.normal(0.0, 0.5, size=x.size)
    y = np.maximum(y, 0.0)
    esd = np.sqrt(np.maximum(y, 1.0))
    path = _write_xy(tmp_path, x, y, esd)

    out = assess_data_quality(path)
    assert out["is_subtracted"] is True
    assert out["confidence"] > 0.5
    assert out["reasons"]
    assert out["suggested_two_theta_limit"] is not None
    json.dumps(out, allow_nan=False)


def test_assess_data_quality_raw_like_is_not_subtracted(tmp_path):
    rng = np.random.default_rng(1)
    x = np.linspace(5.0, 60.0, 400)
    # 生データ: 明確な背景 (低角で立ち上がる) + ピーク
    y = 200.0 + 50.0 * np.exp(-x / 30.0) * 10.0
    for c in (15.0, 30.0, 45.0):
        y += 500.0 * np.exp(-0.5 * ((x - c) / 0.2) ** 2)
    y = y + rng.normal(0.0, 5.0, size=x.size)
    path = _write_xy(tmp_path, x, y)

    out = assess_data_quality(path)
    assert out["is_subtracted"] is False
    json.dumps(out, allow_nan=False)


def test_assess_data_quality_missing_file_returns_error_dict(tmp_path):
    out = assess_data_quality(str(tmp_path / "nope.xy"))
    assert "error" in out
    assert "error_type" in out
    json.dumps(out, allow_nan=False)


def test_assess_data_quality_xye_keeps_esd(tmp_path):
    """XYE は 3 列 ascii なので XY 同様 esd を保持する (J1 の主証拠は esd ケース)。"""
    x = np.linspace(5.0, 60.0, 400)
    y = np.zeros_like(x)
    for c in (15.0, 30.0, 45.0):
        y += 500.0 * np.exp(-0.5 * ((x - c) / 0.2) ** 2)
    esd = np.sqrt(np.maximum(y, 1.0))
    path = _write_xy(tmp_path, x, y, esd, name="pattern.xye")

    out = assess_data_quality(path, data_format="XYE")
    assert out["is_subtracted"] is True
    # esd を保持していれば「補助情報」の esd 注記が reasons に載る
    assert any("esd" in r for r in out["reasons"])
    json.dumps(out, allow_nan=False)


def test_assess_data_quality_rejects_single_column_file(tmp_path):
    """1 列ファイル (強度のみ) は 2 列ガードで弾く — 1 行ファイルと混同してはならない。"""
    path = tmp_path / "one_column.xy"
    path.write_text("100\n105\n102\n99\n101\n", encoding="utf-8")

    out = assess_data_quality(str(path))
    assert "error" in out
    assert out["error_type"] == "ValueError"
    # 3 個の数値が「1 点のパターン」として自信ありげに診断されてはならない
    assert "is_subtracted" not in out
    json.dumps(out, allow_nan=False)


def test_assess_data_quality_accepts_single_row_file(tmp_path):
    """正当な 1 行 3 列ファイルは引き続き読める (1 列ガードの巻き添えにしない)。"""
    path = tmp_path / "one_row.xy"
    path.write_text("10.0 500.0 22.3\n", encoding="utf-8")

    out = assess_data_quality(str(path))
    assert "error" not in out
    assert out["peak_max"] == pytest.approx(500.0)
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize(
    "regions",
    [
        [[10.0, 12.0, 14.0]],  # 3 要素
        [[10.0]],  # 1 要素
        [10.0],  # スカラ (区間でない)
        [[12.0, 10.0]],  # lo >= hi
        [["a", "b"]],  # 非数値
    ],
)
def test_assess_data_quality_bad_excluded_regions_returns_error_dict(tmp_path, regions):
    """LLM 由来の不正な excluded_regions は例外でなく error dict (module docstring の約束)。"""
    x = np.linspace(5.0, 60.0, 400)
    y = 100.0 + 500.0 * np.exp(-0.5 * ((x - 30.0) / 0.2) ** 2)
    path = _write_xy(tmp_path, x, y)

    out = assess_data_quality(path, excluded_regions=regions)
    assert "error" in out
    assert out["error_type"] == "ValueError"
    json.dumps(out, allow_nan=False)


def test_assess_data_quality_passes_excluded_regions(tmp_path):
    x = np.linspace(5.0, 60.0, 400)
    y = np.zeros_like(x)
    for c in (15.0, 30.0, 45.0):
        y += 500.0 * np.exp(-0.5 * ((x - c) / 0.2) ** 2)
    # 寄生ピークを 50-55° に追加
    y += 300.0 * np.exp(-0.5 * ((x - 52.0) / 0.2) ** 2)
    esd = np.sqrt(np.maximum(y, 1.0))
    path = _write_xy(tmp_path, x, y, esd)

    out_excluded = assess_data_quality(path, excluded_regions=[[49.0, 56.0]])
    out_plain = assess_data_quality(path)
    # 寄生ピークを除外すると上限がより低くなる (信号終端が押し出されない)
    assert out_excluded["suggested_two_theta_limit"] <= out_plain["suggested_two_theta_limit"]
    json.dumps(out_excluded, allow_nan=False)


# ===========================================================================
# residual_report
# ===========================================================================


def test_residual_report_happy_path():
    x = list(np.linspace(5.0, 60.0, 200))
    yobs = [100.0] * 200
    ycalc = [100.0] * 200
    # 未説明の欠落相ピークを 1 点だけ追加
    yobs[50] = 5000.0
    ycalc[50] = 100.0

    out = residual_report(x, yobs, ycalc)
    assert out["rwp"] is not None
    assert out["top_features"]
    assert out["top_features"][0]["two_theta"] == pytest.approx(x[50], abs=1e-6)
    assert out["top_features"][0]["residual"] > 0  # calc 不足
    json.dumps(out, allow_nan=False)


def test_residual_report_graceful_failure_on_length_mismatch():
    out = residual_report([1.0, 2.0, 3.0], [1.0, 2.0], [1.0, 2.0, 3.0])
    assert "error" in out
    assert out["error_type"] == "ValueError"
    json.dumps(out, allow_nan=False)


# ===========================================================================
# check_phase_set
# ===========================================================================


def test_check_phase_set_detects_missing_phase():
    frames = (
        _frame(0, 8.0, {"alpha": 0.6, "beta": 0.4}),
        _frame(1, 8.0, {"alpha": 0.6, "beta": 0.4}),
        _frame(2, 8.0, {"alpha": 1.0}, phase_names=("alpha",)),  # beta 欠落
        _frame(3, 8.0, {"alpha": 0.6, "beta": 0.4}),
        _frame(4, 8.0, {"alpha": 0.6, "beta": 0.4}),
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=frames))

    out = check_phase_set(result)
    assert out["is_complete"] is False
    assert set(out["union"]) == {"alpha", "beta"}
    assert [fi for fi, _ in out["frames_with_missing"]] == [2]
    assert out["frames_with_missing"][0][1] == ["beta"]
    phases_by_name = {p["phase"]: p for p in out["phases"]}
    assert set(phases_by_name) == {"alpha", "beta"}
    json.dumps(out, allow_nan=False)


def test_check_phase_set_complete_series():
    frames = tuple(_frame(i, 8.0, {"alpha": 1.0}) for i in range(4))
    result = seq_result_to_dict(SequentialRietveldResult(frames=frames))

    out = check_phase_set(result)
    assert out["is_complete"] is True
    assert out["frames_with_missing"] == []
    json.dumps(out, allow_nan=False)


def test_check_phase_set_malformed_result_returns_error_dict():
    """壊れた系列結果は例外でなく error dict (repair_frames と同じ縮退契約)。

    `frame_index` 欠落は以前 `_result_from_dict` の KeyError として現れたが、現在は前段の
    `_validate_seq_result` が必須キーの欠落として先に捕らえる (ValueError)。error dict へ縮退する
    という契約は不変で、error_type が具体化しただけ。
    """
    out = check_phase_set({"frames": [{"rwp": 8.0}]})  # frame_index 欠落
    assert "error" in out
    assert out["error_type"] == "ValueError"
    assert "frame_index" in out["error"]
    assert "is_complete" not in out
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({"nope": 1}, id="frames キーが無い"),
        pytest.param({}, id="空 dict"),
        pytest.param({"frames": [], "phase_names": []}, id="frames が空"),
        pytest.param({"frames": [{"frame_index": 0}]}, id="必須フィールド欠落 (rwp/phase_names)"),
        pytest.param({"frames": "abc"}, id="frames が列でない"),
        pytest.param({"frames": [None]}, id="frame が dict でない"),
    ],
)
def test_check_phase_set_empty_or_malformed_result_is_never_clean(bad):
    """空/壊れた系列結果を「相集合は完全」と報告しない (J5 の最悪の失敗様態)。

    `frames` キーの無い dict は `_result_from_dict` で**例外にならず空の系列**へ復元されるため、
    ガードが働かず `is_complete=True`/`union=[]` の「無罪放免」が返っていた。③ に「相集合は
    完全だ」と告げることは、本設計が防ごうとしたまさにその失敗 (③ が疑うのをやめる) を招く。
    """
    out = check_phase_set(bad)
    assert "error" in out, f"空/壊れた入力が error dict にならない: {out}"
    assert out["error_type"]
    assert "is_complete" not in out, "壊れた入力から相集合の判定を返してはならない"
    json.dumps(out, allow_nan=False)


def test_check_phase_set_reports_seed_pinned_frames():
    """seed 張り付き (2 相で厳密 50/50) を ③ へ露出する (Issue #96)。

    実測 (K2Mn[Fe(CN)6] 247 フレーム) で 9 フレームが seed 値に張り付いたが Rwp は 8.4-8.5% と
    平凡で、`is_complete`/非単調性フラグのどれにも出なかった。**厳密な seed 一致が唯一の指紋**。
    """
    fractions = [0.42, 0.5, 0.5, 0.69]
    frames = tuple(
        _frame(i, 8.4, {"tetra": f, "cubic": 1.0 - f}) for i, f in enumerate(fractions)
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=frames))

    out = check_phase_set(result)
    assert [f["frame"] for f in out["seed_pinned_frames"]] == [1, 2]
    assert out["seed_pinned_frames"][0]["n_phases"] == 2
    assert out["seed_pinned_frames"][0]["seed_value"] == 0.5
    assert out["seed_pinned"] is True
    json.dumps(out, allow_nan=False)


def test_check_phase_set_single_phase_series_has_no_seed_pinning():
    """単相 (1.0) は seed 張り付きではない (偽陽性にしない)。"""
    frames = tuple(_frame(i, 8.0, {"alpha": 1.0}) for i in range(4))
    result = seq_result_to_dict(SequentialRietveldResult(frames=frames))

    out = check_phase_set(result)
    assert out["seed_pinned"] is False
    assert out["seed_pinned_frames"] == []
    json.dumps(out, allow_nan=False)


def test_check_phase_set_flags_oscillating_fraction():
    fractions = [0.5, 0.15, 0.55, 0.1, 0.6, 0.05]
    frames = tuple(
        _frame(i, 8.0, {"tetra": f, "mono": 1.0 - f}) for i, f in enumerate(fractions)
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=frames))

    out = check_phase_set(result)
    tetra = next(p for p in out["phases"] if p["phase"] == "tetra")
    assert tetra["flagged"] is True
    assert tetra["turning_points"] > 2
    json.dumps(out, allow_nan=False)


# ===========================================================================
# repair_frames
# ===========================================================================


def test_repair_frames_adopts_when_runner_improves():
    frame_specs = _base_frames(5)
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL) for i, r in enumerate([8.0, 8.0, 15.0, 8.0, 8.0])
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))

    def runner(frame, phases, initial_cells):
        return _autorietveld_result(7.0, GOOD_CELL, {"alpha": 1.0})

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict()],
        rwp_delta=1.8,
        runner=runner,
    )
    assert len(out["repairs"]) == 1
    rep = out["repairs"][0]
    assert rep["frame"] == 2
    assert rep["rwp_before"] == 15.0
    assert rep["rwp_after"] == 7.0
    assert out["needs_model_revision"] == []
    assert [d["frame"] for d in out["discontinuities"]] == [2]
    json.dumps(out, allow_nan=False)


def test_repair_frames_escalates_when_runner_does_not_improve():
    frame_specs = _base_frames(5)
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL) for i, r in enumerate([8.0, 8.0, 15.0, 8.0, 8.0])
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))

    def runner(frame, phases, initial_cells):
        return _autorietveld_result(16.0, GOOD_CELL, {"alpha": 1.0})

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict()],
        rwp_delta=1.8,
        runner=runner,
    )
    assert out["repairs"] == []
    assert out["needs_model_revision"] == [2]
    json.dumps(out, allow_nan=False)


def test_repair_frames_rejects_phase_subset():
    """系列で使われている相が phases に無いと、黙って相を落として「修復成功」に見せてしまう。"""
    frame_specs = _base_frames(5)
    fr_results = tuple(
        _frame(i, r, {"alpha": 0.6, "beta": 0.4}, cells={"alpha": (5.0,) * 3 + (90.0,) * 3,
                                                         "beta": (6.0,) * 3 + (90.0,) * 3})
        for i, r in enumerate([8.0, 8.0, 15.0, 8.0, 8.0])
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))

    def runner(frame, phases, initial_cells):  # pragma: no cover - 検証で弾かれ呼ばれないはず
        raise AssertionError("相集合が不完全なので精密化してはならない")

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict()],  # beta が欠落
        rwp_delta=1.8,
        runner=runner,
    )
    assert "error" in out
    assert out["error_type"] == "ValueError"
    assert "beta" in out["error"]
    assert "repairs" not in out
    json.dumps(out, allow_nan=False)


def test_repair_frames_accepts_superset_of_phases():
    """phases が系列の相を包含していれば (余剰があっても) 通す。"""
    frame_specs = _base_frames(5)
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL)
        for i, r in enumerate([8.0, 8.0, 15.0, 8.0, 8.0])
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))
    extra = PhaseSpec(structure_path="beta.cif", phase_name="beta")

    def runner(frame, phases, initial_cells):
        return _autorietveld_result(7.0, GOOD_CELL, {"alpha": 1.0})

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict(), extra.to_dict()],
        rwp_delta=1.8,
        runner=runner,
    )
    assert len(out["repairs"]) == 1


def test_repair_frames_frame_count_mismatch_returns_error_dict():
    """frames と result のフレーム数不一致は IndexError でなく error dict (docstring の約束)。"""
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL)
        for i, r in enumerate([8.0, 8.0, 8.0, 8.0, 15.0])
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))

    def runner(frame, phases, initial_cells):  # pragma: no cover - 検証で弾かれ呼ばれないはず
        raise AssertionError("フレーム数不一致なので精密化してはならない")

    out = repair_frames(
        result,
        [f.to_dict() for f in _base_frames(3)],  # 3 != 5
        [ALPHA.to_dict()],
        rwp_delta=1.8,
        runner=runner,
    )
    assert "error" in out
    assert out["error_type"] == "ValueError"
    assert "3" in out["error"] and "5" in out["error"]
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({"nope": 1}, id="frames キーが無い"),
        pytest.param({}, id="空 dict"),
        pytest.param({"frames": [], "phase_names": []}, id="frames が空"),
        pytest.param({"frames": [{"frame_index": 0}]}, id="必須フィールド欠落 (rwp/phase_names)"),
        pytest.param({"frames": "abc"}, id="frames が列でない"),
        pytest.param({"frames": [None]}, id="frame が dict でない"),
    ],
)
def test_repair_frames_empty_or_malformed_result_is_never_clean(bad):
    """空/壊れた系列結果を「不連続なし = 修復不要」と報告しない (check_phase_set と同じ縮退契約)。

    ``{"nope": 1}`` は空の系列へ復元され、フレーム数ガード (0 == 0) すら通り抜けて
    ``repairs=[]``/``needs_model_revision=[]`` の「異常なし」を返していた。
    """

    def runner(frame, phases, initial_cells):  # pragma: no cover - 検証で弾かれ呼ばれないはず
        raise AssertionError("壊れた入力で精密化してはならない")

    out = repair_frames(bad, [], [ALPHA.to_dict()], runner=runner)
    assert "error" in out, f"空/壊れた入力が error dict にならない: {out}"
    assert out["error_type"]
    assert "repairs" not in out, "壊れた入力から修復レポートを返してはならない"
    json.dumps(out, allow_nan=False)


def test_repair_frames_surfaces_ledger_entries():
    """P2 非破壊 — repair の採用/棄却が ledger エントリとして返り値に現れる。"""
    frame_specs = _base_frames(5)
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL)
        for i, r in enumerate([8.0, 8.0, 15.0, 8.0, 8.0])
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))

    def runner(frame, phases, initial_cells):
        return _autorietveld_result(7.0, GOOD_CELL, {"alpha": 1.0})

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict()],
        rwp_delta=1.8,
        runner=runner,
    )
    entries = out["ledger_entries"]
    assert [e["kind"] for e in entries] == ["insitu_repair_adopted"]
    assert entries[0]["frame"] == 2
    assert entries[0]["rwp_before"] == 15.0
    assert entries[0]["rwp_after"] == 7.0
    json.dumps(out, allow_nan=False)


def test_repair_frames_ledger_records_rejection():
    """改善しなかった試行も ledger に残る (監査可能性)。"""
    frame_specs = _base_frames(5)
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL)
        for i, r in enumerate([8.0, 8.0, 15.0, 8.0, 8.0])
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))

    def runner(frame, phases, initial_cells):
        return _autorietveld_result(16.0, GOOD_CELL, {"alpha": 1.0})

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict()],
        rwp_delta=1.8,
        runner=runner,
    )
    assert [e["kind"] for e in out["ledger_entries"]] == ["insitu_repair_rejected"]
    json.dumps(out, allow_nan=False)


def test_repair_frames_no_discontinuities_is_a_noop():
    frame_specs = _base_frames(4)
    fr_results = tuple(_frame(i, 8.0, {"alpha": 1.0}) for i in range(4))
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))

    def runner(frame, phases, initial_cells):  # pragma: no cover - 呼ばれないはず
        raise AssertionError("discontinuity が無いので呼ばれないはず")

    out = repair_frames(
        result, [f.to_dict() for f in frame_specs], [ALPHA.to_dict()], runner=runner
    )
    assert out["repairs"] == []
    assert out["needs_model_revision"] == []
    assert out["discontinuities"] == []
    json.dumps(out, allow_nan=False)


# ===========================================================================
# 出版値の直列化 (Issue #96 レビュー 第2巡 HIGH)
# ===========================================================================


def _publication_result(rwp=7.0):
    """出版値 (重量分率 ± esd・格子 esd) を実際に持つ試行結果。"""
    return AutoRietveldResult(
        stage_results=(),
        final_rwp=rwp,
        final_gof=1.0,
        refined_cells=GOOD_CELL,
        validity=ValidityReport(passed=True),
        phase_fractions={"cubic": 0.656, "tetra": 0.344},
        phase_weight_fractions={"cubic": 0.472, "tetra": 0.528},
        phase_weight_fraction_esd={"cubic": 0.006, "tetra": 0.006},
        cell_esd={"alpha": (0.0002, 0.0002, 0.0002, 0.0, 0.0, 0.0)},
    )


def _spike_series(n=5):
    frame_specs = _base_frames(n)
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL)
        for i, r in enumerate([8.0, 8.0, 15.0] + [8.0] * (n - 3))
    )
    return frame_specs, seq_result_to_dict(SequentialRietveldResult(frames=fr_results))


def test_repair_frames_serializes_publication_values_per_repair():
    """★修復したフレームの出版値が ② の `repairs[]` に**値ごと**載ること。

    ③ が修復するのは `check_phase_set` が名指ししたフレーム = 実測では転移ドーム頂点の直前
    (125-130) = 論文の主要値。Scale だけ返せば ③ は 1.39-1.62 倍誤る値を報告するしかなくなる。
    """
    frame_specs, result = _spike_series()

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict()],
        rwp_delta=1.8,
        runner=lambda frame, phases, initial_cells: _publication_result(),
    )

    rep = out["repairs"][0]
    assert rep["phase_fractions"] == {"cubic": 0.656, "tetra": 0.344}  # Scale は従来通り
    assert rep["phase_weight_fractions"] == {"cubic": 0.472, "tetra": 0.528}
    assert rep["phase_weight_fraction_esd"] == {"cubic": 0.006, "tetra": 0.006}
    assert rep["cell_esd"] == {"alpha": [0.0002, 0.0002, 0.0002, 0.0, 0.0, 0.0]}
    json.dumps(out, allow_nan=False)


def test_repair_frames_publication_keys_exist_even_when_the_trial_has_none():
    """出版値が無くてもキーは存在させる (③ から見たスキーマを安定させる; 他経路と同一規律)。

    空 dict = 「その精密化から値が得られなかった」であって esd=0 ではない。
    """
    frame_specs, result = _spike_series()

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict()],
        rwp_delta=1.8,
        runner=lambda frame, phases, initial_cells: _autorietveld_result(
            7.0, GOOD_CELL, {"alpha": 1.0}
        ),
    )

    rep = out["repairs"][0]
    for key in ("phase_weight_fractions", "phase_weight_fraction_esd", "cell_esd"):
        assert key in rep, f"{key} のキーが無い (③ が欠落と esd=0 を取り違える)"
        assert rep[key] == {}
    json.dumps(out, allow_nan=False)


def test_repair_frames_publication_values_are_json_safe():
    """非有限の出版値は None へ落ちる (json.dumps allow_nan=False 安全)。"""
    frame_specs, result = _spike_series()
    trial = AutoRietveldResult(
        stage_results=(),
        final_rwp=7.0,
        final_gof=1.0,
        refined_cells=GOOD_CELL,
        validity=ValidityReport(passed=True),
        phase_fractions={"alpha": 1.0},
        phase_weight_fractions={"alpha": float("nan")},
        phase_weight_fraction_esd={"alpha": float("inf")},
        cell_esd={"alpha": (float("nan"), 0.0002, 0.0002, 0.0, 0.0, 0.0)},
    )

    out = repair_frames(
        result,
        [f.to_dict() for f in frame_specs],
        [ALPHA.to_dict()],
        rwp_delta=1.8,
        runner=lambda frame, phases, initial_cells: trial,
    )

    rep = out["repairs"][0]
    assert rep["phase_weight_fractions"] == {"alpha": None}
    assert rep["phase_weight_fraction_esd"] == {"alpha": None}
    assert rep["cell_esd"]["alpha"][0] is None
    json.dumps(out, allow_nan=False)


# ===========================================================================
# G2: repair_frames の instrument spec / two_theta_limits (§4.5 到達可能性 #2)
# ===========================================================================


def _repair_inputs(n=5):
    frame_specs = _base_frames(n)
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL)
        for i, r in enumerate([8.0, 8.0, 15.0] + [8.0] * (n - 3))
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))
    return result, [f.to_dict() for f in frame_specs], [ALPHA.to_dict()]


def _capture_make_runner(monkeypatch):
    captured: dict[str, object] = {}

    def fake_make(**kwargs):
        captured.update(kwargs)

        def runner(frame, phases, initial_cells, initial_fractions=None):
            return _autorietveld_result(7.0, GOOD_CELL, {"alpha": 1.0})

        captured["runner"] = runner
        return runner

    monkeypatch.setattr("tsumugin.insitu.engine.make_gsas_runner", fake_make)
    return captured


def test_repair_frames_instrument_spec_builds_runner(monkeypatch):
    """instrument spec (JSON) からサーバ側で runner を組み立てる (③ の唯一の実運用経路)。"""
    from tsumugin.autorietveld.model import Geometry, Radiation

    made = _capture_make_runner(monkeypatch)
    result, frames, phases = _repair_inputs()

    out = repair_frames(
        result, frames, phases,
        instrument={
            "path": "sr.instprm",
            "radiation": "xray_synchrotron",
            "geometry": "debye_scherrer",
            "background_coeffs": 18,
            "max_cyc": 20,
            "auto_freeze_minor_cells": 0.2,
        },
        two_theta_limits=[2.0, 18.0],
    )

    assert made["instrument_path"] == "sr.instprm"
    assert made["radiation"] is Radiation.XRAY_SYNCHROTRON
    assert made["geometry"] is Geometry.DEBYE_SCHERRER
    assert made["background_coeffs"] == 18
    assert made["max_cyc"] == 20
    assert made["auto_freeze_minor_cells"] == pytest.approx(0.2)
    # (a) 修復試行を系列と**同じレンジ**で行う: Rwp 比較が同一データ域で成立する
    assert made["two_theta_limits"] == (2.0, 18.0)
    assert len(out["repairs"]) == 1
    json.dumps(out, allow_nan=False)


def test_repair_frames_instrument_paths_per_frame(monkeypatch):
    """paths (frames と 1:1) から フレーム→instprm の解決関数が組まれる (insitu_tools と同一ヘルパ)。"""
    made = _capture_make_runner(monkeypatch)
    result, frames, phases = _repair_inputs(3)

    repair_frames(
        result, frames, phases,
        instrument={"paths": ["a.instprm", "b.instprm", "c.instprm"]},
    )
    resolver = made["instrument_path"]
    assert callable(resolver)
    assert resolver(FrameSpec(data_path="f1.xrdml", axis_value=1.0)) == "b.instprm"


def test_repair_frames_two_theta_limits_reach_default_runner(monkeypatch):
    """instrument 未指定でも two_theta_limits は既定 runner の SequentialConfig へ届く。"""
    made = _capture_make_runner(monkeypatch)
    result, frames, phases = _repair_inputs()

    repair_frames(result, frames, phases, two_theta_limits=[2.0, 18.0])
    assert made["two_theta_limits"] == (2.0, 18.0)


def test_repair_frames_explicit_runner_overrides_instrument(monkeypatch):
    """runner= 明示注入は instrument より優先 (sequential_rietveld と同じ優先順)。"""
    def boom(**kwargs):
        raise AssertionError("runner= 注入時は make_gsas_runner を呼んではいけない")

    monkeypatch.setattr("tsumugin.insitu.engine.make_gsas_runner", boom)
    result, frames, phases = _repair_inputs()

    def runner(frame, phases_, initial_cells):
        return _autorietveld_result(7.0, GOOD_CELL, {"alpha": 1.0})

    out = repair_frames(result, frames, phases, runner=runner,
                        instrument={"path": "sr.instprm", "radiation": "xray_synchrotron"})
    assert len(out["repairs"]) == 1


def test_repair_frames_auto_freeze_bool_rejected(monkeypatch):
    """auto_freeze_minor_cells は float 閾値 (#80)。bool true = 全相凍結の罠なので拒否 (共有ガード)。"""
    _capture_make_runner(monkeypatch)
    result, frames, phases = _repair_inputs()

    out = repair_frames(result, frames, phases,
                        instrument={"path": "x.instprm", "auto_freeze_minor_cells": True})
    assert out["error_type"] == "ValueError"
    assert "threshold" in out["error"]
    assert "repairs" not in out
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize(
    "spec",
    [
        {"path": "x.instprm", "radiation": "synchrotron"},
        {"path": "x.instprm", "geometry": "capillary"},
        {"radiation": "xray_lab"},
    ],
)
def test_repair_frames_bad_instrument_spec_returns_error_dict(monkeypatch, spec):
    _capture_make_runner(monkeypatch)
    result, frames, phases = _repair_inputs()

    out = repair_frames(result, frames, phases, instrument=spec)
    assert out["error_type"] == "ValueError"
    assert "repairs" not in out
    json.dumps(out, allow_nan=False)


def test_repair_frames_bad_two_theta_limits_returns_error_dict():
    """two_theta_limits の要素数不正は例外でなく error dict (境界を例外が貫かない)。"""
    result, frames, phases = _repair_inputs()

    def runner(frame, phases_, initial_cells):
        return _autorietveld_result(7.0, GOOD_CELL, {"alpha": 1.0})

    out = repair_frames(result, frames, phases, two_theta_limits=[2.0], runner=runner)
    assert out["error_type"] == "ValueError"
    assert "two_theta_limits" in out["error"]
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize(
    ("label", "args", "kwargs"),
    [
        ("None 入力", (None, None, None), {}),
        ("スカラ入力", (5.0, 5.0, 5.0), {}),
        ("dict 混入", ({"a": 1}, [1.0, 2.0], [1.0, 2.0]), {}),
        ("n_bins 型不正", ([1.0, 2.0, 3.0], [10.0, 20.0, 30.0], [9.0, 19.0, 29.0]), {"n_bins": "x"}),
    ],
)
def test_residual_report_malformed_input_returns_error_dict(label, args, kwargs):
    """residual_report も「例外を送出しない」契約を守ること (兄弟 3 ツールと同じ)。

    ``ValueError`` しか捕捉しておらず ``IndexError``/``TypeError`` が MCP 境界を貫いていた。
    ``server.py:_call_tool`` は ``fn(**kwargs)`` を素通しするため、③ は回復不能なハード失敗を受ける。
    """
    out = residual_report(*args, **kwargs)
    assert "error" in out, f"{label}: 例外が境界を越えた (error dict へ縮退していない)"
    assert "error_type" in out
    json.dumps(out, allow_nan=False)


def test_residual_report_empty_arrays_is_never_a_perfect_fit():
    """空配列は rwp=0.0 (完璧なフィット) でなくエラーであること。

    J5 の garbage→"clean" と同型の最悪の失敗形: 「何も渡さなかったので残差ゼロ」は
    ③ が疑うのをやめる根拠になり得る。
    """
    out = residual_report([], [], [])
    assert "error" in out, f"空配列が完璧なフィットとして返った: {out}"
    assert out.get("rwp") is None


def test_check_phase_set_error_does_not_suggest_an_impossible_chain():
    """`frames` 欠落エラーの案内が、実際に通る手順のみを示すこと。

    旧メッセージは「repair_frames が返す系列結果を渡せ」と案内していたが、`repair_frames` の
    戻り値に `frames` キーは無い (repairs/needs_model_revision のみ, architecture.md §2)。
    案内に従うと**同じエラーを再生産する** — ③ が回復できない自己矛盾した指示だった。
    """
    out = check_phase_set({"nope": 1})
    assert out["error_type"] == "ValueError"
    msg = out["error"]
    assert "sequential_rietveld" in msg, "実際に通る入力元を案内していない"
    assert "渡せません" in msg, "repair_frames の戻り値が渡せないことを案内していない"


# ===========================================================================
# repair_frames(target_frames=...) — 検出統計に映らない欠陥の修復経路
# (Issue #96 レビュー HIGH-1: seed 張り付きは「平坦」なので detect_discontinuities では
#  原理的に到達できず、③ への指示「seed_pinned_frames[].frame を repair_frames で直す」が
#  **実行不能**だった)
# ===========================================================================


def _pinned_series():
    """f1,f2 が seed 張り付き (Rwp は全フレーム平凡 = ジャンプ検出には映らない) の系列。"""
    fr = [
        {"alpha": 0.42, "beta": 0.58},
        {"alpha": 0.5, "beta": 0.5},
        {"alpha": 0.5, "beta": 0.5},
        {"alpha": 0.61, "beta": 0.39},
    ]
    cells = {"alpha": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0), "beta": (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)}
    frames = tuple(_frame(i, 8.4, f, cells=cells) for i, f in enumerate(fr))
    return SequentialRietveldResult(frames=frames), cells


def test_repair_frames_default_detection_cannot_see_seed_pinning():
    """★回帰の据え付け: 既定の検出は張り付きフレームを 1 つも拾えない (欠陥の再現)。

    これが `target_frames` の存在理由である。張り付きは Rwp/分率の**ジャンプではない**ため、
    ② は「不連続なし」= 「直すものは無い」と答えてしまう — ③ が直前に「信用するな」と
    告げられたフレームに対して、である。
    """
    seq, _cells = _pinned_series()
    result = seq_result_to_dict(seq)
    frames = [FrameSpec(data_path=f"f{i}.xrdml", axis_value=float(i)).to_dict() for i in range(4)]
    phases = [ALPHA.to_dict(), PhaseSpec(structure_path="beta.cif", phase_name="beta").to_dict()]

    out = repair_frames(result, frames, phases, runner=lambda *a, **k: None)

    assert out["discontinuities"] == []
    assert out["repairs"] == []


def test_repair_frames_target_frames_repairs_exactly_those_frames():
    """`target_frames` で指定したフレームだけを修復する (検出を迂回する)。"""
    seq, cells = _pinned_series()
    result = seq_result_to_dict(seq)
    frames = [FrameSpec(data_path=f"f{i}.xrdml", axis_value=float(i)).to_dict() for i in range(4)]
    phases = [ALPHA.to_dict(), PhaseSpec(structure_path="beta.cif", phase_name="beta").to_dict()]
    seen = []

    def runner(frame, phases_, initial_cells, initial_fractions=None):
        seen.append((frame.data_path, initial_fractions))
        return _autorietveld_result(6.0, cells, {"alpha": 0.7, "beta": 0.3})

    out = repair_frames(result, frames, phases, target_frames=[1, 2], runner=runner)

    assert [d["frame"] for d in out["discontinuities"]] == [1, 2]
    assert all(d["reasons"] == ["targeted"] for d in out["discontinuities"])
    assert [r["frame"] for r in out["repairs"]] == [1, 2]  # Rwp 8.4 → 6.0 で採用
    assert {p for p, _ in seen} == {"f1.xrdml", "f2.xrdml"}
    json.dumps(out, allow_nan=False)


def test_repair_frames_target_frames_never_warm_starts_from_a_targeted_frame():
    """★両隣も同欠陥の罠: 指定フレーム同士は warm-start 元にならない。

    実測では張り付きが 6 連続した (125-130)。隣も張り付いているのにそこから種を貰えば、
    欠陥をそのまま引き継いで「修復した」と報告する。
    """
    seq, cells = _pinned_series()
    result = seq_result_to_dict(seq)
    frames = [FrameSpec(data_path=f"f{i}.xrdml", axis_value=float(i)).to_dict() for i in range(4)]
    phases = [ALPHA.to_dict(), PhaseSpec(structure_path="beta.cif", phase_name="beta").to_dict()]
    seeds = []

    def runner(frame, phases_, initial_cells, initial_fractions=None):
        seeds.append(initial_fractions)
        return _autorietveld_result(6.0, cells, {"alpha": 0.7, "beta": 0.3})

    repair_frames(result, frames, phases, target_frames=[1, 2], runner=runner)

    assert seeds
    for s in seeds:
        assert s != {"alpha": 0.5, "beta": 0.5}, f"張り付きフレームから warm-start した: {s}"


def test_repair_frames_target_frames_out_of_range_is_error():
    seq, _cells = _pinned_series()
    result = seq_result_to_dict(seq)
    frames = [FrameSpec(data_path=f"f{i}.xrdml", axis_value=float(i)).to_dict() for i in range(4)]
    phases = [ALPHA.to_dict(), PhaseSpec(structure_path="beta.cif", phase_name="beta").to_dict()]

    out = repair_frames(result, frames, phases, target_frames=[1, 99], runner=lambda *a, **k: None)

    assert "error" in out
    assert out["error_type"] == "ValueError"
    assert "repairs" not in out, "エラー時に「修復なし」と誤読される形を返さない"
    json.dumps(out, allow_nan=False)


def test_repair_frames_empty_target_frames_is_error_not_a_silent_noop():
    """空の `target_frames` を「異常なし」と答えない (② の最悪の失敗様態)。"""
    seq, _cells = _pinned_series()
    result = seq_result_to_dict(seq)
    frames = [FrameSpec(data_path=f"f{i}.xrdml", axis_value=float(i)).to_dict() for i in range(4)]
    phases = [ALPHA.to_dict(), PhaseSpec(structure_path="beta.cif", phase_name="beta").to_dict()]

    out = repair_frames(result, frames, phases, target_frames=[], runner=lambda *a, **k: None)

    assert "error" in out
    assert "repairs" not in out
    json.dumps(out, allow_nan=False)


def test_repair_frames_target_frames_end_to_end_from_check_phase_set():
    """★到達可能性 (§4.5): `check_phase_set` の出力だけから `repair_frames` を組めること。

    ③ は JSON しか持たない。`seed_pinned_frames[].frame` → `target_frames` が実際に繋がることを
    **両ツールを繋いで**確かめる (片方ずつのテストでは経路の断絶を見逃す — それが本 PR の欠陥だった)。
    """
    seq, cells = _pinned_series()
    result = seq_result_to_dict(seq)
    frames = [FrameSpec(data_path=f"f{i}.xrdml", axis_value=float(i)).to_dict() for i in range(4)]
    phases = [ALPHA.to_dict(), PhaseSpec(structure_path="beta.cif", phase_name="beta").to_dict()]

    diag = check_phase_set(result)
    targets = [f["frame"] for f in diag["seed_pinned_frames"]]
    assert targets == [1, 2]

    out = repair_frames(
        result, frames, phases, target_frames=targets,
        runner=lambda f, p, c, initial_fractions=None: _autorietveld_result(
            6.0, cells, {"alpha": 0.7, "beta": 0.3}
        ),
    )

    assert [r["frame"] for r in out["repairs"]] == [1, 2]


# ===========================================================================
# check_phase_set: 分率凍結 (Issue #96 レビュー MEDIUM-3)
# ===========================================================================


def test_check_phase_set_reports_frozen_fraction_frames():
    """分率 warm-start 下で「直前フレームの値のまま」凍結したフレームを露出する。

    1/n 検査 (`seed_pinned`) は warm-start が効いていないことの canary。warm-start が効いた後の
    死んだ分率精密化は **1/n ではなく直前フレームの値**に張り付くため 1/n 検査の視野の外に出る。
    """
    fr = [0.42, 0.42, 0.42, 0.69]
    frames = tuple(_frame(i, 8.4, {"tetra": f, "cubic": 1.0 - f}) for i, f in enumerate(fr))
    result = seq_result_to_dict(SequentialRietveldResult(frames=frames))

    out = check_phase_set(result)

    assert out["fractions_frozen"] is True
    assert [f["frame"] for f in out["frozen_fraction_frames"]] == [1, 2]
    assert out["frozen_fraction_frames"][0]["previous_frame"] == 0
    assert out["seed_pinned"] is False, "1/n ではないので seed 検査には出ない (別シグナル)"
    assert "target_frames" in out["frozen_fraction_recommendation"]
    json.dumps(out, allow_nan=False)


def test_check_phase_set_static_plateau_is_not_frozen():
    """★偽陽性ガード: 揺らぎのある静止プラトー (実在の物理) を欠陥と報告しない。"""
    fr = [0.4000, 0.4003, 0.3998, 0.4001]
    frames = tuple(_frame(i, 8.0, {"tetra": f, "cubic": 1.0 - f}) for i, f in enumerate(fr))
    result = seq_result_to_dict(SequentialRietveldResult(frames=frames))

    out = check_phase_set(result)

    assert out["fractions_frozen"] is False
    assert out["frozen_fraction_frames"] == []
    json.dumps(out, allow_nan=False)


def test_check_phase_set_frozen_keys_always_present_for_stable_schema():
    frames = tuple(_frame(i, 8.0, {"alpha": 1.0}) for i in range(3))
    result = seq_result_to_dict(SequentialRietveldResult(frames=frames))

    out = check_phase_set(result)

    for key in ("fractions_frozen", "frozen_fraction_frames", "frozen_fraction_recommendation"):
        assert key in out


# ===========================================================================
# 相分率の basis 表明 (Issue #96 レビュー第4巡 HIGH)
# ---------------------------------------------------------------------------
# `check_phase_set`/`repair_frames` は「相分率からは数字を導出しない」と宣言されていたが**偽**
# だった。両者とも `phase_fractions` (Scale) から判断を作る:
#   - `check_phase_set` → `phases[].flagged` (J7 のトリガ; `min_amplitude` は Scale 単位の絶対閾値)
#   - `repair_frames`   → `fraction_deviation` 基準 (格子基準は存在しない) → 再精密化するフレーム集合
# どちらも basis で答えが変わるため、**どちらの基準で判断したかを出力に label する**。
# Scale を選ぶのは意図的 (J7 の病理は散乱寄与 = Scale に現れ、seed 指紋は Scale でしか定義できず、
# 検出器と warm-start の作動器は同じ座標で喋る必要がある) — 詳細は各 docstring / test_layer_coverage。
# ===========================================================================


def _oscillating_seq(scales):
    """cubic の Scale 系列を持つ 2 相系列 (tetra は補数)。"""
    frames = tuple(
        FrameRietveldResult(
            frame_index=i, axis_value=float(i), data_path=f"f{i}.xrdml", rwp=8.0, gof=1.0,
            refined_cells={
                "cubic": (10.4, 10.4, 10.4, 90.0, 90.0, 90.0),
                "tetra": (10.0, 10.0, 10.2, 90.0, 90.0, 90.0),
            },
            phase_fractions={"cubic": s, "tetra": 1.0 - s},
            phase_names=("cubic", "tetra"),
        )
        for i, s in enumerate(scales)
    )
    return seq_result_to_dict(
        SequentialRietveldResult(frames=frames, phase_names=("cubic", "tetra"))
    )


def test_check_phase_set_labels_its_fraction_basis():
    """★判断の基準 (Scale) を出力に明示すること。

    label が無ければ ③ は wt% の話だと読みうる (`parametric_fit` は `fraction_basis` を返すので、
    返さないツールは「basis 非依存」と誤読される)。**Scale か wt% かで `flagged` は変わる**。
    """
    out = check_phase_set(_oscillating_seq([0.02, 0.11, 0.02, 0.11, 0.02, 0.11, 0.02]))

    assert out["fraction_basis"] == "scale"
    json.dumps(out, allow_nan=False)


def test_repair_frames_labels_its_detection_fraction_basis():
    """★不連続**検出**の基準 (Scale) を出力に明示すること。

    `frac_delta` は Scale 単位の絶対閾値であり、**再精密化されるフレーム集合は basis 依存**
    (ledger に残る状態変化)。実測: Scale `[0.10,0.12,0.45,0.16,0.18]` は 3 フレーム、
    同じ系列の wt% は 1 フレームを選ぶ。
    """
    seq = _oscillating_seq([0.10, 0.12, 0.45, 0.16, 0.18])
    frames = [FrameSpec(data_path=f"f{i}.xrdml", axis_value=float(i)).to_dict() for i in range(5)]
    phases = [
        PhaseSpec(structure_path="c.cif", phase_name="cubic").to_dict(),
        PhaseSpec(structure_path="t.cif", phase_name="tetra").to_dict(),
    ]

    def runner(frame, phases_, initial_cells):
        return AutoRietveldResult(
            stage_results=(), final_rwp=7.0, final_gof=1.0,
            refined_cells=dict(initial_cells), validity=ValidityReport(passed=True),
            phase_fractions={"cubic": 0.5, "tetra": 0.5},
            phase_weight_fractions={"cubic": 0.68, "tetra": 0.32},
            phase_weight_fraction_esd={"cubic": 0.006, "tetra": 0.006},
            cell_esd={"cubic": (0.0002,) * 6, "tetra": (0.0002,) * 6},
        )

    out = repair_frames(seq, frames, phases, runner=runner)

    assert out["fraction_basis"] == "scale"
    # 分率由来の基準が実在すること (「Rwp/格子で検出する」は偽だった)
    assert any("fraction_deviation" in d["reasons"] for d in out["discontinuities"]), (
        "fraction_deviation 基準が発火していない — この系列は Rwp/セル一定で分率だけが飛ぶ"
    )
    json.dumps(out, allow_nan=False)


def test_check_phase_set_returns_the_series_it_judged():
    """★`flagged` の根拠となった系列そのものを返すこと (boolean を信じるしかない状態にしない)。

    `min_amplitude=0.1` は **Scale 単位の絶対**振幅フィルタなので、`flagged=False` は
    「Scale 振幅が閾値未満」であって「相量が動いていない」ではない。実測 K2Mn[Fe(CN)6]
    (cubic 1103.4 / tetra 517.8 amu = 質量比 2.13) では、cubic Scale 0.02↔0.11 の振幅 0.09 は
    既定閾値を通らず `flagged=False` になるが、同じ系列の wt% は 0.042↔0.209 = 振幅 0.167 で
    **flagged=True** 相当になる。① の `NonMonotonicReport` は判定系列を持っているのに ② が
    捨てていたため、③ は閾値際の偽陰性を**自分で見直す材料が無かった** (① にあっても ② に
    無ければ ③ にとって「無い」= ★ 規則)。
    """
    scales = [0.02, 0.11, 0.02, 0.11, 0.02, 0.11, 0.02]
    out = check_phase_set(_oscillating_seq(scales))

    cubic = next(p for p in out["phases"] if p["phase"] == "cubic")
    assert cubic["fractions"] == pytest.approx(scales), (
        "判定に使った Scale 系列が返っていない — ③ は flagged の boolean を信じるしかなくなる"
    )
    # この系列は既定閾値では発火しない (= 偽陰性が起こりうる閾値際であることの回帰固定)
    assert cubic["flagged"] is False
    # しかし振幅を下げれば発火する = ③ には再判定の手段がある
    lowered = check_phase_set(_oscillating_seq(scales), min_amplitude=0.05)
    assert next(p for p in lowered["phases"] if p["phase"] == "cubic")["flagged"] is True
    json.dumps(out, allow_nan=False)


def test_repair_frames_degrades_a_phase_spec_error():
    """修復の再精密化で engine が相の指定を拒否しても、例外で ② を越えない。"""
    from tsumugin.errors import InvalidPhaseSpecError

    frame_specs = _base_frames(5)
    fr_results = tuple(
        _frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL) for i, r in enumerate([8.0, 8.0, 15.0, 8.0, 8.0])
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))

    def runner(frame, phases, initial_cells):
        raise InvalidPhaseSpecError("相 'alpha': 相に無い原子ラベルがあります: ['Ox']")

    out = repair_frames(
        result, [f.to_dict() for f in frame_specs], [ALPHA.to_dict()], runner=runner,
    )
    assert out.get("error_type") == "InvalidPhaseSpecError", out
    assert "Ox" in out["error"]



# --- #249: 修復は系列と同じエンジンで (エンジンを跨いだ Rwp は比べられない) ---


def _repair_inputs_on(backends):
    """frames[].backend を指定した修復入力 (TOPAS で回した系列など)。"""
    from dataclasses import replace

    frame_specs = _base_frames(len(backends))
    rwps = [8.0, 8.0, 15.0] + [8.0] * (len(backends) - 3)
    fr_results = tuple(
        replace(_frame(i, r, {"alpha": 1.0}, cells=GOOD_CELL), backend=b)
        for i, (r, b) in enumerate(zip(rwps, backends))
    )
    result = seq_result_to_dict(SequentialRietveldResult(frames=fr_results))
    return result, [f.to_dict() for f in frame_specs], [ALPHA.to_dict()]


def test_repair_frames_refuses_a_runner_on_another_engine():
    """TOPAS の系列を GSAS で修復しない — `backend` を書き忘れると GSAS の Rwp と TOPAS の Rwp を比べる。"""
    result, frames, phases = _repair_inputs_on(["topas"] * 5)

    out = repair_frames(result, frames, phases, instrument={"path": "x.instprm"})
    assert out["error_type"] == "ValueError"
    assert "backend" in out["error"] and "topas" in out["error"]


def test_repair_frames_refuses_a_series_that_mixes_engines():
    result, frames, phases = _repair_inputs_on(["topas", "topas", "gsasii", "topas", "topas"])

    out = repair_frames(
        result, frames, phases, instrument={"path": "x.instprm", "backend": "topas"}
    )
    assert out["error_type"] == "ValueError"
    assert "混ざ" in out["error"]


def test_repair_frames_on_the_same_engine_proceeds(monkeypatch):
    """系列と同じ `backend` なら修復は走る (TOPAS の試行で採否を決める)。"""
    calls = []

    def fake_topas(histograms, phases, **kwargs):
        calls.append(kwargs)
        return _autorietveld_result(7.0, GOOD_CELL, {"alpha": 1.0})

    monkeypatch.setattr("tsumugin.topas.engine.run_topas_rietveld", fake_topas)
    # フレームは XRDML 名 (実ファイルなし) — 変換は TOPAS の runner も通るので素通しにする。
    monkeypatch.setattr("tsumugin.insitu.engine._xrdml_to_xye", lambda src, dst: None)
    result, frames, phases = _repair_inputs_on(["topas"] * 5)

    out = repair_frames(
        result, frames, phases, instrument={"path": "x.instprm", "backend": "topas"}
    )
    assert "error" not in out, out
    assert len(out["repairs"]) == 1
    assert calls, "TOPAS で修復していない"


def test_repair_frames_cell_layers_check_only_the_phases_the_series_used(monkeypatch):
    """層に書いてよい相 = 入力の全相、層に必須の相 = 系列で使った相 (#289)。

    repair は相を名前で引くだけなので余分な相は無害 — 層に属さない未使用の相 (beta) で止まらず、
    `anchored_sequential` と同じ書き方 (系列で一度も出なかった gamma も層に書く) も受ける。
    """
    captured: dict[str, object] = {}

    def fake_topas(histograms, phases, **kwargs):
        captured["layers"] = histograms[0].cell_layers
        return _autorietveld_result(7.0, GOOD_CELL, {"alpha": 1.0})

    monkeypatch.setattr("tsumugin.topas.engine.run_topas_rietveld", fake_topas)
    monkeypatch.setattr("tsumugin.insitu.engine._xrdml_to_xye", lambda src, dst: None)
    result, frames, phases = _repair_inputs()
    extra = [PhaseSpec(structure_path=f"{n}.cif", phase_name=n).to_dict() for n in ("beta", "gamma")]
    layers = {
        "radius_mm": 280, "entry_displacement_mm": 0.5, "refine_displacement": False,
        "layers": [{"name": "el", "thickness_mm": 0.05, "phases": ["alpha", "gamma"], "mu_cm": 80.0}],
    }
    out = repair_frames(
        result, frames, [*phases, *extra], two_theta_limits=[2.0, 18.0],
        instrument={"path": "x.instprm", "backend": "topas", "geometry": "debye_scherrer",
                    "cell_layers": layers},
    )
    assert "error" not in out, out
    assert captured["layers"].phase_layers == {"alpha": 0}


def test_repair_frames_cell_layers_still_catch_a_misspelled_layer_phase(monkeypatch):
    monkeypatch.setattr("tsumugin.insitu.engine._xrdml_to_xye", lambda src, dst: None)
    result, frames, phases = _repair_inputs()
    layers = {
        "radius_mm": 280, "entry_displacement_mm": 0.5, "refine_displacement": False,
        "layers": [{"name": "el", "thickness_mm": 0.05, "phases": ["alpha", "gama"], "mu_cm": 80.0}],
    }
    out = repair_frames(
        result, frames, phases, two_theta_limits=[2.0, 18.0],
        instrument={"path": "x.instprm", "backend": "topas", "geometry": "debye_scherrer",
                    "cell_layers": layers},
    )
    assert out["error_type"] == "TopasInputError" and "gama" in out["error"], out


def test_repair_frames_nested_junk_in_instrument_is_an_error_dict(monkeypatch):
    """instrument の入れ子のゴミ (`.get` を持たない値) も例外でなく error dict (② は例外を送出しない)。"""
    result, frames, phases = _repair_inputs()
    out = repair_frames(
        result, frames, phases, two_theta_limits=[2.0, 18.0],
        instrument=["x.instprm"],  # dict でない (③ の取り違え) → `.get` で AttributeError
    )
    assert out.get("error_type") == "AttributeError", out
