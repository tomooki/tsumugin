"""② anchored_sequential (M10 アンカー基準双方向解析) の MCP 露出テスト (Issue #97)。

M10 anchor は 715 行の ① 実装があるのに ② ツール 0・skill 言及 0 だったため、実 operando 解析
(K2Mn[Fe(CN)6]) で使われず、M10 が既に解いている病理を ③ が再生産した。本ツールはその ②露出。

**runner/identifier は callable のため #93 と同型の JSON spec で到達可能にする**:
- runner → `instrument` spec (sequential_rietveld と共有ヘルパ `_runner_from_instrument`)
- identifier → `anchor_table` {frame_index: [phase_name]} (publication_m10.py の `_anchors.json` 方式)

決定論: runner はスタブ注入 (実 GSAS は @pytest.mark.gsas 側)。
"""

from __future__ import annotations

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec, ValidityReport
from tsumugin.insitu.anchor.model import AnchorConfig
from tsumugin.insitu.model import FrameSpec
from tsumugin.mcp.anchor_tools import ANCHOR_TOOLS, anchored_sequential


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


def test_anchor_tools_registry_exposes_anchored_sequential():
    """ANCHOR_TOOLS が anchored_sequential を 1 ツールとして登録していること。"""
    assert ANCHOR_TOOLS == {"anchored_sequential": anchored_sequential}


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


def test_anchored_sequential_exposes_admissibility_rejections():
    """★#290: 不採用理由 (crossovers[].rejected) と「収束せず」(frames[].inadmissible) が ③ に見えること。"""
    frames = [_frame(i) for i in range(3)]
    phases = [_phase("mono"), _phase("cubic")]
    out = anchored_sequential(
        frames, phases, anchor_table={"0": ["mono"], "2": ["mono", "cubic"]}, runner=_ghost_runner,
    )
    assert "error" not in out
    c = out["crossovers"][0]
    assert c["admissibility"] == "moved"
    assert c["rejected"] and c["rejected"][0]["direction"] == "backward"
    assert any(r.startswith("size:cubic") for r in c["rejected"][0]["reasons"])
    assert c["unconverged_frames"] == []
    assert c["moved_frames"] == [1]
    assert c["forced_frames"] == []
    assert c["phase_onset_frame"] is None  # ゴーストを退けた = 新相の出現なし
    assert all(a["inadmissible"] == [] for a in out["anchors"])
    f1 = out["frames"][1]
    assert f1["phase_names"] == ["mono"]
    assert f1["inadmissible"] == []
    assert f1["crystallite_size_nm"] == {"mono": 80.0}


def test_anchored_sequential_admissibility_is_configurable_from_json():
    frames = [_frame(i) for i in range(3)]
    phases = [_phase("mono"), _phase("cubic")]
    out = anchored_sequential(
        frames, phases, anchor_table={"0": ["mono"], "2": ["mono", "cubic"]}, runner=_ghost_runner,
        anchor_config={"admissibility": False},
    )
    assert out["crossovers"][0]["admissibility"] == ""
    assert out["frames"][1]["phase_names"] == ["mono", "cubic"]


def test_anchored_sequential_exposes_the_phase_onset_moved_off_an_unconverged_frame():
    """★#290: crossover の onset が「収束せず」なら、出現として記録した onset (phase_onset_frame) を別に出す。"""
    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        two = len(names) == 2
        j = int(frame.axis_value)
        res = _stub_result(phases)
        import dataclasses

        size = {n: {"h0": 1.0 if j == 1 and (n == "cubic" or not two) else 80.0} for n in names}
        return dataclasses.replace(
            res, final_gof=1.0 if two else 2.0, final_rwp=7.0 if two else 14.0, crystallite_size_nm=size
        )

    frames = [_frame(i) for i in range(5)]
    out = anchored_sequential(
        frames, [_phase("mono"), _phase("cubic")], anchor_table={"0": ["mono"], "4": ["mono", "cubic"]},
        base_phases=[_phase("mono")], runner=runner,
    )
    (c,) = out["crossovers"]
    assert c["onset_frame"] == 1 and c["phase_onset_frame"] == 2
    assert [a["frame_index"] for a in out["appearances"] if a["phase_name"] == "cubic"] == [2]


def test_anchored_sequential_marks_an_anchor_whose_fit_is_inadmissible():
    """★#290: 1 つのアンカーにだけ nm 級で入った相 (ゴースト) は anchors[].inadmissible に出る。"""
    import dataclasses

    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        res = _stub_result(phases)
        return dataclasses.replace(
            res, crystallite_size_nm={n: {"h0": 2.0 if n == "cubic" else 80.0} for n in names}
        )

    out = anchored_sequential(
        [_frame(i) for i in range(3)], [_phase("mono"), _phase("cubic")],
        anchor_table={"0": ["mono"], "2": ["mono", "cubic"]}, runner=runner,
    )
    by_frame = {a["frame"]: a["inadmissible"] for a in out["anchors"]}
    assert by_frame[0] == [] and by_frame[2] and by_frame[2][0].startswith("size:cubic")
    assert out["frames"][2]["inadmissible"] == by_frame[2]


def test_anchored_sequential_exposes_per_phase_onsets():
    """★#290: 同じ区間で違うフレームから現れる新相の onset を相ごとに出す。"""
    import dataclasses

    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        j = int(frame.axis_value)
        res = _stub_result(phases)
        if len(names) == 1:
            return dataclasses.replace(res, final_gof=3.0, final_rwp=15.0)
        b = 0.0 if j <= 1 else 0.2
        fr = {"mono": 0.7 - b, "cubic": 0.3, "tetra": b}
        return dataclasses.replace(res, phase_fractions=fr, phase_weight_fractions=fr)

    out = anchored_sequential(
        [_frame(i) for i in range(5)], [_phase("mono"), _phase("cubic"), _phase("tetra")],
        anchor_table={"0": ["mono"], "4": ["mono", "cubic", "tetra"]},
        base_phases=[_phase("mono")], runner=runner,
        anchor_config={"min_weight_fraction": 0.0, "significance_sigma": 0.0},
    )
    (c,) = out["crossovers"]
    assert c["phase_onset_frames"] == {"cubic": 1, "tetra": 2} and c["phase_onset_frame"] == 1
