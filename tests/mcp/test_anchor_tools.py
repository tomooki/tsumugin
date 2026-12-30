"""② anchored_sequential (M10 アンカー基準双方向解析) の MCP 露出テスト (Issue #97)。

M10 anchor は 715 行の ① 実装があるのに ② ツール 0・skill 言及 0 だったため、実 operando 解析
(K2Mn[Fe(CN)6]) で使われず、M10 が既に解いている病理を ③ が再生産した。本ツールはその ②露出。

**runner/identifier は callable のため #93 と同型の JSON spec で到達可能にする**:
- runner → `instrument` spec (sequential_rietveld と共有ヘルパ `_runner_from_instrument`)
- identifier → `anchor_table` {frame_index: [phase_name]} (publication_m10.py の `_anchors.json` 方式)

決定論: runner はスタブ注入 (実 GSAS は @pytest.mark.gsas 側)。
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec, ValidityReport
from tsumugin.insitu.anchor.model import AnchorConfig
from tsumugin.insitu.model import FrameSpec
from tsumugin.mcp.anchor_tools import ANCHOR_TOOLS, anchored_sequential, measure_detection_limit


def _phase(name: str) -> dict:
    return PhaseSpec(structure_path=f"{name}.cif", phase_name=name).to_dict()


def _frame(i: int) -> dict:
    return FrameSpec(data_path=f"f{i}.xye", axis_value=float(i)).to_dict()


def _stub_result(phases) -> AutoRietveldResult:
    """相集合を反映した決定論精密化結果 (アンカー確定に足る Rwp・出版値付き)。"""
    names = [p.phase_name for p in phases]
    frac = {n: 1.0 / len(names) for n in names}
    return AutoRietveldResult(
        stage_results=(),
        final_rwp=7.0,
        final_gof=1.1,
        refined_cells={n: (10.4, 10.4, 10.4, 90.0, 90.0, 90.0) for n in names},
        validity=ValidityReport(passed=True),
        phase_fractions=frac,
        n_obs=1000,
        phase_weight_fractions=frac,
        phase_weight_fraction_esd={n: 0.006 for n in names},
        cell_esd={n: (0.0002, 0.0002, 0.0002, 0.0, 0.0, 0.0) for n in names},
    )


def _runner(frame, phases, initial_cells):
    return _stub_result(phases)


def test_anchor_tools_registry():
    assert ANCHOR_TOOLS == {
        "anchored_sequential": anchored_sequential, "measure_detection_limit": measure_detection_limit}


def test_anchored_sequential_runs_with_anchor_table_and_stub_runner():
    """anchor_table (JSON identifier 代替) + スタブ runner で系列を解けること。"""
    frames = [_frame(i) for i in range(3)]
    phases = [_phase("mono"), _phase("cubic")]
    out = anchored_sequential(
        frames, phases,
        anchor_table={"0": ["mono"], "2": ["mono", "cubic"]},
        runner=_runner,
    )
    assert "error" not in out
    assert len(out["frames"]) == 3
    # アンカーは table のフレーム (0, 2) が確定していること
    anchor_frames = {a["frame"] for a in out["anchors"]}
    assert anchor_frames == {0, 2}


def test_anchored_sequential_exposes_per_segment_bic_for_phase_count_suppression():
    """★crossovers に total_bic を出すこと (「BIC で相数抑制」の存在を ③ に見せる = #97 の核心)。

    ユーザーが `frame_bic` を独立再導出してしまったのは、この値が ② に露出していなかったため。
    相集合の違う区間 (mono / mono+cubic) は Rwp でなく bic で選定される。
    """
    frames = [_frame(i) for i in range(3)]
    phases = [_phase("mono"), _phase("cubic")]
    out = anchored_sequential(
        frames, phases,
        anchor_table={"0": ["mono"], "2": ["mono", "cubic"]},
        runner=_runner,
    )
    assert out["crossovers"], "相集合が変わる区間があるのに crossover が 0"
    for c in out["crossovers"]:
        assert "total_bic" in c, "区間選定の bic が ③ から見えない"


def test_anchored_sequential_exposes_bond_gate_result():
    """★crossovers に bond_gate を出すこと (FR-335 結合ゲートの効きを ③ に見せる)。

    skills/insitu 手順 3′ は「効いたかどうかは `crossovers[].bond_gate` で読む」と指示する。
    ② が返さなければその指示は**呼べるが黙って間違う**手順になる (§4.5 到達可能性)。
    特に "no_valid_candidate" (僅差帯に結合妥当な経路が無い) は ③ が相集合を疑い直す
    唯一の手掛かりなので、露出が欠けると疑う機会そのものが消える。
    """
    frames = [_frame(i) for i in range(3)]
    phases = [_phase("mono"), _phase("cubic")]
    out = anchored_sequential(
        frames, phases,
        anchor_table={"0": ["mono"], "2": ["mono", "cubic"]},
        runner=_runner,
    )
    assert out["crossovers"]
    for c in out["crossovers"]:
        assert "bond_gate" in c, "FR-335 ゲートの結果が ③ から見えない"
        assert c["bond_gate"] in ("", "kept", "moved", "no_valid_candidate")


def test_anchored_sequential_carries_publication_values_per_frame():
    """per-frame の出版値 (重量分率 ± esd) が届くこと (seq_result_to_dict 流用の確認)。"""
    frames = [_frame(i) for i in range(3)]
    out = anchored_sequential(
        frames, [_phase("mono")],
        anchor_table={"0": ["mono"], "2": ["mono"]},
        runner=_runner,
    )
    f0 = out["frames"][0]
    assert "phase_weight_fractions" in f0
    assert "phase_weight_fraction_esd" in f0
    assert "cell_esd" in f0


def test_anchored_sequential_without_anchor_table_falls_back_to_single_anchor():
    """anchor_table 省略 → identifier=None → M9 単一アンカー fallback に縮退 (REQ-1004)。"""
    frames = [_frame(i) for i in range(3)]
    out = anchored_sequential(frames, [_phase("mono")], runner=_runner)
    assert "error" not in out
    assert len(out["frames"]) == 3
    assert len(out["anchors"]) == 1
    assert out["anchors"][0]["fallback"] is True


def test_anchored_sequential_unknown_phase_in_table_returns_error_dict():
    """anchor_table が catalog に無い相名を参照 → error dict (③ の typo を黙って無視しない)。"""
    frames = [_frame(i) for i in range(3)]
    out = anchored_sequential(
        frames, [_phase("mono")],
        anchor_table={"0": ["nonexistent"]},
        runner=_runner,
    )
    assert "error" in out
    assert "error_type" in out
    assert "nonexistent" in out["error"]


def test_anchored_sequential_applies_anchor_config_from_json():
    """anchor_config (JSON) が適用されること: rwp 上限を厳しくするとアンカーが確定せず fallback。"""
    frames = [_frame(i) for i in range(3)]
    phases = [_phase("mono"), _phase("cubic")]
    # anchor_rwp_max=1.0 < stub rwp 7.0 → 段階 B で全候補が弾かれ fallback 単一アンカーへ
    out = anchored_sequential(
        frames, phases,
        anchor_table={"0": ["mono"], "2": ["mono", "cubic"]},
        anchor_config={"anchor_rwp_max": 1.0},
        runner=_runner,
    )
    assert "error" not in out
    assert len(out["anchors"]) == 1
    assert out["anchors"][0]["fallback"] is True


def test_anchored_sequential_bad_anchor_config_key_returns_error_dict():
    """anchor_config の未知キー → error dict (誤設定を黙って無視しない)。"""
    frames = [_frame(i) for i in range(3)]
    out = anchored_sequential(
        frames, [_phase("mono")],
        anchor_table={"0": ["mono"]},
        anchor_config={"typo_key": 1.0},
        runner=_runner,
    )
    assert "error" in out
    assert "typo_key" in out["error"]


def test_anchored_sequential_bad_instrument_returns_error_dict():
    """instrument の auto_freeze_minor_cells に bool → error dict (#80 の静かな全相凍結を拒否)。"""
    frames = [_frame(i) for i in range(2)]
    out = anchored_sequential(
        frames, [_phase("mono")],
        anchor_table={"0": ["mono"]},
        instrument={"path": "x.instprm", "auto_freeze_minor_cells": True},
    )
    assert "error" in out
    assert "error_type" in out


def test_anchored_sequential_reports_ledger_verification():
    """ledger のハッシュチェーン検証結果を返すこと (NFR-105; 追記型の健全性を ③ に見せる)。"""
    frames = [_frame(i) for i in range(3)]
    out = anchored_sequential(
        frames, [_phase("mono")],
        anchor_table={"0": ["mono"], "2": ["mono"]},
        runner=_runner,
    )
    assert out["ledger_verified"] is True


# --- ① AnchorConfig.from_dict (② の JSON 経路が依存するヘルパ) ---


def test_anchor_config_from_dict_empty_is_all_defaults():
    assert AnchorConfig.from_dict({}) == AnchorConfig()


def test_anchor_config_from_dict_coerces_types():
    cfg = AnchorConfig.from_dict(
        {"anchor_rwp_max": 15, "base_params": 40.0, "require_anchor_validity": True}
    )
    assert cfg.anchor_rwp_max == 15.0
    assert isinstance(cfg.anchor_rwp_max, float)
    assert cfg.base_params == 40
    assert isinstance(cfg.base_params, int)
    assert cfg.require_anchor_validity is True


def test_anchor_config_from_dict_rejects_unknown_keys():
    import pytest

    with pytest.raises(ValueError, match="unknown"):
        AnchorConfig.from_dict({"not_a_field": 1})


# ===========================================================================
# _identifier_from_table: id() を鍵にしない (_instrument_path_resolver と同型の根治)
# ---------------------------------------------------------------------------
# 実運用では engine が同一 FrameSpec を渡すため id ベースでも安全だが、id() は GC 後に再利用
# されるため、テスト注入や再構築フレームでは stale ヒットの脆さがある。フレームの内容で解決する。
# ===========================================================================


def _catalog(*names):
    return {n: PhaseSpec(structure_path=f"{n}.cif", phase_name=n) for n in names}


def test_identifier_from_table_resolves_fresh_frame_by_content():
    """★新規生成した (元 frame_specs と id が異なる) フレームでもアンカー相集合を引ける。"""
    from tsumugin.mcp.anchor_tools import _identifier_from_table

    frame_specs = [FrameSpec(data_path=f"f{i}.xye", axis_value=float(i)) for i in range(3)]
    catalog = _catalog("mono", "cubic")
    identify = _identifier_from_table(
        {"0": ["mono"], "2": ["mono", "cubic"]}, frame_specs, catalog, 1.0
    )
    # 元 frame_specs とは別インスタンス (id が異なる)
    conf, specs = identify(FrameSpec(data_path="f0.xye", axis_value=0.0))
    assert conf == 1.0
    assert [s.phase_name for s in specs] == ["mono"]
    conf2, specs2 = identify(FrameSpec(data_path="f2.xye", axis_value=2.0))
    assert [s.phase_name for s in specs2] == ["mono", "cubic"]
    # アンカーでないフレームは None
    assert identify(FrameSpec(data_path="f1.xye", axis_value=1.0)) is None


def test_identifier_from_table_duplicate_data_path_resolves_by_position():
    """★同一 data_path が複数フレームにある系列でも位置ごとに正しいアンカー相集合を引く。

    id fast-path を外れた新規フレームが最後のアンカーへ潰れず、値 (axis_value 等) で区別される。
    """
    from tsumugin.mcp.anchor_tools import _identifier_from_table

    frame_specs = [
        FrameSpec(data_path="same.xye", axis_value=0.0),
        FrameSpec(data_path="same.xye", axis_value=2.0),
    ]
    catalog = _catalog("mono", "cubic")
    identify = _identifier_from_table(
        {"0": ["mono"], "1": ["mono", "cubic"]}, frame_specs, catalog, 1.0
    )
    assert [s.phase_name for s in identify(FrameSpec(data_path="same.xye", axis_value=0.0))[1]] == [
        "mono"
    ]
    assert [s.phase_name for s in identify(FrameSpec(data_path="same.xye", axis_value=2.0))[1]] == [
        "mono",
        "cubic",
    ]



def test_anchored_sequential_instrument_backend_reaches_topas(monkeypatch):
    """``instrument.backend="topas"`` でアンカーも区間も TOPAS で回る (#249)。"""
    calls = []

    def fake_topas(histograms, phases, **kwargs):
        calls.append(kwargs)
        from dataclasses import replace

        return replace(_stub_result(phases), backend="topas")

    def boom_gsas(*a, **k):
        raise AssertionError("backend='topas' なのに GSAS で回った")

    monkeypatch.setattr("tsumugin.topas.engine.run_topas_rietveld", fake_topas)
    monkeypatch.setattr("tsumugin.autorietveld.engine.run_auto_rietveld", boom_gsas)
    # フレームは既定の XRDML 形式 (実ファイルなし) — 変換は素通しにする。
    monkeypatch.setattr("tsumugin.insitu.engine._xrdml_to_xye", lambda src, dst: None)
    frames = [_frame(i) for i in range(3)]

    out = anchored_sequential(
        frames, [_phase("mono")],
        anchor_table={"0": ["mono"]},
        instrument={"path": "x.instprm", "backend": "topas"},
    )
    assert "error" not in out, out
    assert calls
    assert {f["backend"] for f in out["frames"]} == {"topas"}


def _ghost_runner(frame, phases, initial_cells):
    """2 相の内側フレームでは cubic が 2 nm (#290 のゴースト) で BIC が良い。アンカー (frame 2) は健全。"""
    import dataclasses

    res = _stub_result(phases)
    names = [p.phase_name for p in phases]
    if len(names) == 1:
        res = dataclasses.replace(res, final_gof=2.0, final_rwp=14.0)
    ghost = len(names) == 2 and frame.axis_value != 2.0
    return dataclasses.replace(res, crystallite_size_nm={
        n: {"h0": 2.0 if (ghost and n == "cubic") else 80.0} for n in names
    })


def test_anchored_sequential_exposes_admissibility_when_enabled():
    """★#290: anchor_config で ON にすると不採用理由 (crossovers[].rejected) が ③ に見える。既定 OFF は旧挙動。"""
    frames = [_frame(i) for i in range(3)]
    phases = [_phase("mono"), _phase("cubic")]
    table = {"0": ["mono"], "2": ["mono", "cubic"]}
    on = anchored_sequential(frames, phases, anchor_table=table, runner=_ghost_runner,
                             anchor_config={"admissibility": True})
    assert "error" not in on
    (c,) = on["crossovers"]
    assert c["admissibility"] == "kept" and c["unconverged_frames"] == []
    assert any(r.startswith("size:cubic") for r in c["rejected"][0]["reasons"])
    assert on["frames"][1]["phase_names"] == ["mono"] and on["frames"][1]["inadmissible"] == []
    assert on["frames"][1]["crystallite_size_nm"] == {"mono": 80.0}
    off = anchored_sequential(frames, phases, anchor_table=table, runner=_ghost_runner)
    assert off["crossovers"][0]["admissibility"] == "" and off["crossovers"][0]["rejected"] == []
    assert off["frames"][1]["phase_names"] == ["mono", "cubic"]


# --- #289: 相の出入りする系列で cell_layers (電極層に系列の全相) ----------------------------------

_SERIES_LAYERS = {
    "radius_mm": 280, "entry_displacement_mm": 3.6, "refine_displacement": False,
    "layers": [
        {"name": "window", "thickness_mm": 0.015, "mu_cm": 10.0},
        {"name": "electrode", "thickness_mm": 0.05, "phases": ["mono", "cubic"], "mu_cm": 80.0},
    ],
}


def _topas_layer_calls(monkeypatch):
    calls: list = []

    def fake_topas(histograms, phases, **kwargs):
        from dataclasses import replace

        from tsumugin.topas.cell_layers import check_cell_layer_specs

        # 実エンジンと同じ入口の検査を通す (旧実装は相集合が層の相と違うフレームで全部ここで止まった)
        check_cell_layer_specs(histograms, [p.phase_name for p in phases])
        calls.append((sorted(histograms[0].cell_layers.phase_layers), sorted(p.phase_name for p in phases)))
        return replace(_stub_result(phases), backend="topas")

    monkeypatch.setattr("tsumugin.topas.engine.run_topas_rietveld", fake_topas)
    monkeypatch.setattr("tsumugin.insitu.engine._xrdml_to_xye", lambda src, dst: None)
    return calls


def test_anchored_sequential_cell_layers_follow_the_phase_set(monkeypatch):
    """電極層に系列の全相を書けば、相集合の違うアンカー/区間がどれも止まらずに回る (#289)。"""
    calls = _topas_layer_calls(monkeypatch)
    out = anchored_sequential(
        [_frame(i) for i in range(4)], [_phase("mono"), _phase("cubic")],
        anchor_table={"0": ["mono"], "3": ["mono", "cubic"]},
        instrument={"path": "x.instprm", "backend": "topas", "geometry": "debye_scherrer",
                    "cell_layers": _SERIES_LAYERS},
    )
    assert "error" not in out, out
    assert {tuple(layer) for layer, _ in calls} >= {("mono",), ("cubic", "mono")}
    assert all(layer == frame for layer, frame in calls)


def test_anchored_sequential_cell_layers_misspelled_phase_is_an_error_dict(monkeypatch):
    calls = _topas_layer_calls(monkeypatch)
    bad = {**_SERIES_LAYERS, "layers": [
        {"name": "electrode", "thickness_mm": 0.05, "phases": ["mono", "cubik"], "mu_cm": 80.0},
    ]}
    out = anchored_sequential(
        [_frame(i) for i in range(2)], [_phase("mono"), _phase("cubic")],
        anchor_table={"0": ["mono"]},
        instrument={"path": "x.instprm", "backend": "topas", "geometry": "debye_scherrer",
                    "cell_layers": bad},
    )
    assert out["error_type"] == "TopasInputError" and "cubik" in out["error"], out
    assert calls == []


def test_anchored_sequential_cell_layers_need_not_hold_unused_catalog_phases(monkeypatch):
    """catalog の未使用の候補相 (anchor_table も base_phases も参照しない) は層に無くてよい。

    ``base_phases`` を省くと既定相集合 = catalog 全体なので、その場合は全相が必須 (精密化されうる)。
    """
    calls = _topas_layer_calls(monkeypatch)
    out = anchored_sequential(
        [_frame(i) for i in range(4)], [_phase("mono"), _phase("cubic"), _phase("spare")],
        base_phases=[_phase("mono")],
        anchor_table={"0": ["mono"], "3": ["mono", "cubic"]},
        instrument={"path": "x.instprm", "backend": "topas", "geometry": "debye_scherrer",
                    "cell_layers": _SERIES_LAYERS},
    )
    assert "error" not in out, out
    assert calls


def test_anchored_sequential_bad_anchor_table_is_not_reported_as_a_layer_error(monkeypatch):
    """anchor_table の綴り違いは表の誤りとして返す (層の必須相を表から作るので、順序を誤ると層の誤りに見える)。"""
    _topas_layer_calls(monkeypatch)
    out = anchored_sequential(
        [_frame(i) for i in range(2)], [_phase("mono"), _phase("cubic")],
        base_phases=[_phase("mono")], anchor_table={"0": ["mnoo"]},
        instrument={"path": "x.instprm", "backend": "topas", "geometry": "debye_scherrer",
                    "cell_layers": _SERIES_LAYERS},
    )
    assert "error" in out and "層" not in out["error"] and "mnoo" in out["error"], out


def test_anchored_sequential_out_of_range_anchor_rows_are_not_required_in_layers(monkeypatch):
    """系列の外のフレームを指す anchor_table の行は精密化されないので、その相を層に必須にしない。"""
    calls = _topas_layer_calls(monkeypatch)
    out = anchored_sequential(
        [_frame(i) for i in range(4)], [_phase("mono"), _phase("cubic"), _phase("tetra")],
        base_phases=[_phase("mono")],
        anchor_table={"0": ["mono"], "3": ["mono", "cubic"], "999": ["tetra"]},
        instrument={"path": "x.instprm", "backend": "topas", "geometry": "debye_scherrer",
                    "cell_layers": _SERIES_LAYERS},
    )
    assert "error" not in out, out
    assert calls


def test_anchored_sequential_without_anchor_table_requires_only_the_base_phases(monkeypatch):
    """anchor_table が無ければ精密化されるのは既定相集合 (base_phases) だけ — catalog の他の相は層に無くてよい。"""
    calls = _topas_layer_calls(monkeypatch)
    only_mono = {**_SERIES_LAYERS, "layers": [
        {"name": "electrode", "thickness_mm": 0.05, "phases": ["mono"], "mu_cm": 80.0}]}
    out = anchored_sequential(
        [_frame(i) for i in range(3)], [_phase("mono"), _phase("cubic")], base_phases=[_phase("mono")],
        instrument={"path": "x.instprm", "backend": "topas", "geometry": "debye_scherrer",
                    "cell_layers": only_mono},
    )
    assert "error" not in out, out
    assert calls and all(layer == ["mono"] for layer, _ in calls)


# --- measure_detection_limit (#262 要望 3): ② の境界。手順そのものは tests/insitu/anchor/test_detection.py ---


def _inject(frame, base, minority, doses, out_dir, cfg):
    return {d: dataclasses.replace(frame, data_path=f"{frame.data_path}@{d}") for d in doses}


def _limit(**kw):
    args = dict(
        frames=[_frame(i) for i in range(3)], phases=[_phase("mono"), _phase("cubic")],
        minority_phase="cubic", target_frames=[1], anchor_table={"0": ["mono"], "2": ["mono", "cubic"]},
        runner=_runner, injector=_inject, save_gpx=False)
    return measure_detection_limit(**{**args, **kw})


def test_detection_limit_result_is_json():
    out = _limit(detection={"doses": [0.05]}, reason="r")
    json.dumps(out, allow_nan=False)
    # 足した相が χ² を下げないスタブ: どの量でも採用されない
    assert (out["detection_limit"], out["status"], out["reason"]) == (None, "not_reached", "r")
    assert [o["dose"] for o in out["outcomes"]] == [0.0, 0.05]
    assert out["by_frame"] == {"1": {"detection_limit": None, "status": "not_reached"}}
    assert out["detection"]["doses"] == [0.0, 0.05] and out["ledger_verified"]


@pytest.mark.parametrize("bad, error_type", [
    ({"frames": [{"data_path": "a", "two_theta_limits": [10]}]}, "IndexError"),
    ({"target_frames": "1"}, "ValueError"),
    ({"target_frames": [1.5]}, "ValueError"),
    ({"target_frames": [0]}, "InjectionError"),
    ({"minority_phase": "cubik"}, "ValueError"),
    ({"anchor_table": {"0": "mono", "2": ["mono", "cubic"]}}, "ValueError"),
    ({"anchor_table": {"0": [["mono"]], "2": ["mono", "cubic"]}}, "ValueError"),
    ({"detection": {"dose": [0.1]}}, "ValueError"),
    ({"detection": []}, "ValueError"),
    ({"anchor_config": {"typo": 1}}, "ValueError"),
    ({"gpx_dir": 3}, "TypeError"),
    ({"runner": None}, "MissingInstrumentError"),
    ({"runner": None, "instrument": {"paths": ["a", "b", "c"]}}, "ValueError"),
    ({"runner": None, "injector": None, "instrument": {
        "path": "a.instprm", "backend": "topas", "geometry": "debye_scherrer"}}, "InjectionError"),
    ({"runner": None, "injector": None, "instrument": {"path": "missing.instprm"}}, None),
])
def test_detection_limit_bad_input_is_an_error_dict(bad, error_type):
    out = _limit(**bad)
    assert out["error"] and (error_type is None or out["error_type"] == error_type), out
