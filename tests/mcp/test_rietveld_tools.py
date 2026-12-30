"""② `auto_rietveld` のバックエンド専用引数 (M12 W2)。

`seed_profile` は **TOPAS 経路だけ**の概念 (GSAS-II は装置ファイルの U,V,W をそのまま
読む)。③ は JSON しか送れないので、engine まで届くことと、誤用が黙って無視されずに
error dict になることの両方を固定する。
"""

from __future__ import annotations

import json

import pytest

from tsumugin.refine_loop.action import AnalysisInput
from tsumugin.mcp.rietveld_tools import auto_rietveld




# ---------------- TOPAS のプロファイル種付け (#179) ----------------


def test_seed_profile_reaches_the_topas_engine_from_json():
    """③ は JSON しか送れない — `seed_profile` が engine まで届くこと。"""
    from tsumugin.refine_loop.orchestrator import _default_gsas_runner

    seen: dict[str, object] = {}

    def fake_engine(histograms, phases, **kw):
        seen.update(kw)
        raise RuntimeError("stop after capturing kwargs")

    import tsumugin.autorietveld.backends as backends_mod

    original = backends_mod.resolve_backend
    backends_mod.resolve_backend = lambda name: fake_engine  # type: ignore[assignment]
    try:
        runner = _default_gsas_runner(0, backend="topas", seed_profile=True)
        with pytest.raises(RuntimeError):
            runner(
                AnalysisInput(
                    histograms=(), phases=(), background_coeffs=6, extra_stages=()
                )
            )
    finally:
        backends_mod.resolve_backend = original  # type: ignore[assignment]
    assert seen.get("seed_profile") is True


def test_seed_profile_with_gsas_is_an_error_not_a_silent_ignore():
    """GSAS 経路は装置ファイルの U,V,W をそのまま読むので種付けの概念が無い。

    黙って無視すると「頼んだのに効いていない」が結果に現れない。
    """
    out = auto_rietveld([], [], seed_profile=True)
    assert "error" in out and "seed_profile" in out["error"]


def _captured_engine_kwargs(backend: str, **runner_kw) -> dict:
    """既定 runner がエンジンへ渡したキーワード引数 (エンジンは呼ばれた所で止める)。"""
    from tsumugin.refine_loop.orchestrator import _default_gsas_runner

    seen: dict[str, object] = {}

    def fake_engine(histograms, phases, **kw):
        seen.update(kw)
        raise RuntimeError("stop after capturing kwargs")

    import tsumugin.autorietveld.backends as backends_mod

    original = backends_mod.resolve_backend, backends_mod.resolve_recipe_builder
    backends_mod.resolve_backend = lambda name: fake_engine  # type: ignore[assignment]
    # 空の入力でレシピ構築が先に落ちないよう、レシピも差し替える (見たいのはエンジンの引数)。
    backends_mod.resolve_recipe_builder = lambda name: (lambda *a, **k: ())  # type: ignore[assignment]
    try:
        runner = _default_gsas_runner(0, backend=backend, **runner_kw)
        with pytest.raises(RuntimeError, match="stop after capturing"):
            runner(AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=()))
    finally:
        backends_mod.resolve_backend, backends_mod.resolve_recipe_builder = original
    assert seen, "エンジンまで届いていない"
    return seen


def test_unspecified_seed_profile_leaves_the_default_to_the_backend():
    """★#221: ② の既定は「バックエンドの既定に従う」(None)。② が False を明示して送ると、
    TOPAS の既定 (種付けあり) を ② だけが黙って上書きする。"""
    assert "seed_profile" not in _captured_engine_kwargs("topas")


def test_an_explicit_false_still_reaches_the_topas_engine():
    """既定が ON になっても、種付けを外す道は残る (False は**明示値として**届く)。"""
    assert _captured_engine_kwargs("topas", seed_profile=False).get("seed_profile") is False


def test_gsas_never_receives_seed_profile():
    """GSAS の `run_auto_rietveld` は seed_profile を受けない — 既定 (None) では渡さない。"""
    assert "seed_profile" not in _captured_engine_kwargs("gsasii")


@pytest.mark.parametrize("value", [True, False])
def test_an_explicit_seed_profile_on_gsas_is_an_error(value):
    """★#221: 既定が None になったので false も「頼んだ」値。GSAS は常に装置ファイルの
    U,V,W から始めるので「種付けしない」も実現できない — 黙って無視せず止める。"""
    from tsumugin.refine_loop.orchestrator import _default_gsas_runner

    with pytest.raises(ValueError, match="seed_profile"):
        _default_gsas_runner(0, backend="gsasii", seed_profile=value)


def test_default_seed_profile_does_not_trip_the_search_guard():
    """既定 (未指定) は探索経路で「seed_profile の誤用」にならない (GSAS 単独経路は
    `test_gsas_never_receives_seed_profile` が runner の構築まで通ることで見ている)。"""
    out = auto_rietveld([], [], search=["polish"])
    assert out.get("error_type") != "UnsupportedBackendCombination", out
    assert "seed_profile" not in str(out.get("error", "")), out


def test_cell_strain_reaches_layer_two_output():
    """③ は結果 dict しか見ない — ε がそこに無ければ「無い」のと同じ。"""
    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    result = AutoRietveldResult(
        stage_results=(), final_rwp=7.19, final_gof=1.44,
        refined_cells={"PbSO4": (8.48, 5.40, 6.96, 90.0, 90.0, 90.0)},
        validity=ValidityReport(passed=True, checks=(), warnings=()),
        cell_strain={"PbSO4": {"a_h1": 0.0031}},
    )
    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    assert payload["cell_strain"] == {"PbSO4": {"a_h1": 0.0031}}



def test_unquotable_size_and_strain_reach_layer_two_next_to_the_values():
    """③ は `hap_size` だけを見れば引用してしまう — 引用できない理由が同じ返り値に出る。"""
    from tsumugin.autorietveld.microstructure import WidthHistogram, microstructure_warnings
    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    warnings = microstructure_warnings(
        {"0:0:Size;i": -1.2e16, ":0:X": 0.1}, ((0, "A"),), (WidthHistogram(index=0, hid=0),)
    )
    result = AutoRietveldResult(
        stage_results=(), final_rwp=6.7, final_gof=2.0, refined_cells={},
        validity=ValidityReport(passed=True, checks=(), warnings=warnings),
        hap_size={"A": {"hist0": 0.001}}, hap_size_esd={"A": {"hist0": None}},
    )
    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    json.dumps(payload, allow_nan=False)
    assert payload["hap_size"] == {"A": {"hist0": 0.001}}
    text = "\n".join(payload["validity"]["warnings"])
    assert "和しか決まりません" in text and "感度の外" in text and "instrument_profile" in text


def test_series_fixed_values_reach_layer_two_output_in_the_input_shape():
    """代表フレームの値 (ゼロ点・選択配向・サイズ) は ② の出力に**系列の固定値へそのまま渡せる形**で出る (#249)。"""
    from tsumugin.autorietveld.model import (
        AutoRietveldResult,
        FixedPreferredOrientation,
        ValidityReport,
    )
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    po = {"order": 4, "coefficients": {"y20": -0.0666, "y22p": -0.021}}
    result = AutoRietveldResult(
        stage_results=(), final_rwp=7.9, final_gof=1.4,
        refined_cells={"PbSO4": (8.48, 5.40, 6.96, 90.0, 90.0, 90.0)},
        validity=ValidityReport(passed=True, checks=(), warnings=()),
        hist_profile=({"Zero": -0.0126},),
        preferred_orientation={"PbSO4": {"h0": po}},
        crystallite_size_nm={"PbSO4": {"h0": 338.2}},
    )
    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    json.dumps(payload, allow_nan=False)
    assert payload["hist_profile"] == [{"Zero": -0.0126}]
    assert payload["crystallite_size_nm"] == {"PbSO4": {"h0": 338.2}}
    reported = payload["preferred_orientation"]["PbSO4"]["h0"]
    assert FixedPreferredOrientation.from_dict(reported) == FixedPreferredOrientation.from_dict(po)


def test_cell_layer_results_reach_layer_two_output_in_the_series_input_shape():
    """電池セルの s₀ と層の µ は ② の出力に出て、系列の固定スタック (`CellLayerStack.with_fixed`) へそのまま渡せる。"""
    from tsumugin.autorietveld.cell_layers import CellLayer, CellLayerStack
    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    result = AutoRietveldResult(
        stage_results=(), final_rwp=7.9, final_gof=1.4, refined_cells={},
        validity=ValidityReport(passed=True, checks=(), warnings=()),
        hist_cell_displacement_mm=(0.81, None), hist_cell_displacement_esd=(0.004, None),
        hist_cell_layer_mu=((("Cu", 442.6, "dense"), ("cathode", 80.1, "loading")), ()),
    )
    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    json.dumps(payload, allow_nan=False)
    assert payload["hist_cell_displacement_mm"] == [0.81, None]
    assert payload["hist_cell_displacement_esd"] == [0.004, None]
    assert payload["hist_cell_layer_mu"][0][1] == {"layer": "cathode", "mu_cm": 80.1, "source": "loading"}
    stack = CellLayerStack(
        (CellLayer("Cu", 0.01, phases=("Cu",)),
         CellLayer("cathode", 0.139, phases=("NMC",), areal_loading_mg_cm2=12.0, pore_fill="lp30")),
        radius_mm=280.0,
    )
    fixed = stack.with_fixed(
        payload["hist_cell_displacement_mm"][0],
        {row["layer"]: row["mu_cm"] for row in payload["hist_cell_layer_mu"][0]},
    )
    assert fixed.layers[1].mu_cm == 80.1 and fixed.layers[1].pore_fill is None
    assert CellLayerStack.from_dict(fixed.to_dict()) == fixed


def test_auto_rietveld_histogram_cell_layers_reach_the_engine(monkeypatch):
    """``histograms[].cell_layers`` は JSON から `HistogramSpec.cell_layers` に届く (② → ① の到達性)。"""
    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport

    seen: list = []

    def fake(histograms, phases, **kwargs):
        seen.append(histograms[0].cell_layers)
        return AutoRietveldResult(stage_results=(), final_rwp=1.0, final_gof=1.0, refined_cells={},
                                  validity=ValidityReport(passed=True, checks=(), warnings=()))

    monkeypatch.setattr("tsumugin.topas.engine.run_topas_rietveld", fake)
    hist = {"data_path": "d.xye", "instrument_path": "i.instprm", "radiation": "xray_lab",
            "geometry": "debye_scherrer", "data_format": "XYE",
            "cell_layers": {"radius_mm": 280, "layers": [
                {"name": "Cu", "thickness_mm": 0.01, "phases": ["Cu"]}]}}
    out = auto_rietveld([hist], [{"structure_path": "cu.cif", "phase_name": "Cu"}], backend="topas")
    assert "error" not in out, out
    assert seen and seen[0].layers[0].name == "Cu" and seen[0].radius_mm == 280.0


def test_seed_profile_with_search_is_refused_not_silently_dropped():
    """探索経路は候補ごとに runner を組むので種付けを運べない。

    単独経路では同じ引数が ValueError になるのに、探索経路だけ**沈黙して種付けなしで
    走る**のは最悪の非対称 (結果からは区別できない)。
    """
    out = auto_rietveld([], [], seed_profile=True, search=["polish"])
    assert "error" in out and out["error_type"] == "UnsupportedBackendCombination"
    assert "seed_profile" in out["error"]


def test_stage_revert_reason_and_noop_reach_layer_two_output():
    """fit-then-judge P1a タスク 1: 段の revert 理由と no-op は ③ が読める形で出す。

    note の文言に頼らせない (文言は変わってよい) — 理由は語彙の決まった独立キーにする。
    """
    from tsumugin.autorietveld.model import AutoRietveldResult, StageResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    result = AutoRietveldResult(
        stage_results=(
            StageResult("scale", 30.0, 3.0, 2, True),
            StageResult("cell", 30.0, 3.0, 2, False, reverted=True, revert_reason="gate:cell"),
            StageResult("profile", 30.0, 3.0, 2, True, is_noop=True),
            StageResult("lorentz", 30.0, 3.0, 2, True, is_noop=False),
            # 理由を記録しない経路 (例: TOPAS) の revert は "unrecorded" — null だと受理と区別不能
            StageResult("asym", 30.0, 3.0, 2, True, reverted=True),
        ),
        final_rwp=30.0, final_gof=3.0, refined_cells={},
        validity=ValidityReport(passed=True, checks=(), warnings=()),
    )
    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    stages = payload["stages"]
    assert [s["revert_reason"] for s in stages] == [None, "gate:cell", None, None, "unrecorded"]
    # 検査していない (None) は null のまま — False (= 動いた) と答えない
    assert [s["noop"] for s in stages] == [None, None, True, False, None]


def test_uiso_equiv_groups_reach_engine_from_layer_two_json():
    """fit-then-judge P1a タスク 2: ③ は JSON しか送れない — phases の dict で届くこと。"""
    from tsumugin.mcp.rietveld_tools import _build_input

    inp = _build_input(
        [], [{"structure_path": "x.cif", "phase_name": "x", "uiso_equiv_groups": [["O1", "O2"]]}],
        6, None,
    )
    assert inp.phases[0].uiso_equiv_groups == (("O1", "O2"),)


# ---------------- engine のドメインエラーを ② の境界で縮退する (fit-then-judge P1a) ----------------


def _raising_runner(exc):
    def run(inp):
        raise exc

    return run


# ---------------- 相 spec の null / 型取り違え ----------------

_HIST = {
    "data_path": "d.xye",
    "instrument_path": "i.instprm",
    "radiation": "xray_lab",
    "geometry": "bragg_brentano",
}


def _capturing_runner(seen: list):
    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport

    def run(inp):
        seen.append(inp)
        return AutoRietveldResult(
            stage_results=(), final_rwp=10.0, final_gof=1.0, refined_cells={},
            validity=ValidityReport(passed=True, checks=(), warnings=()),
        )

    return run


@pytest.mark.parametrize("tool", ["auto_rietveld", "refine_with_revisions"])
def test_engine_domain_error_is_degraded_not_raised(tool):
    """`run(inp)` から出る Tsumugin のドメインエラー (相仕様の誤り・エンジン未導入等) は
    error dict にする。③ は LLM なので例外は回復不能なハード失敗になる (CLAUDE.md 不変条件)。

    P1a で engine に足した入力仕様の検査 (`uiso_equiv_groups` の未知ラベル・極性原点の
    site symmetry) は精密化の前に送出されるので、ここで縮退しないと境界を越える。
    """
    from tsumugin.errors import InvalidPhaseSpecError
    from tsumugin.mcp import rietveld_tools

    fn = getattr(rietveld_tools, tool)
    args = ([], []) if tool == "auto_rietveld" else ([], [], [])  # refine_with_revisions は actions 必須
    out = fn(*args, runner=_raising_runner(InvalidPhaseSpecError("相 x に原子 Ox がありません")))
    assert out == {"error": "相 x に原子 Ox がありません", "error_type": "InvalidPhaseSpecError"}


def test_logic_bugs_are_not_swallowed_at_the_boundary():
    """ドメインエラー以外 (論理バグ) は握り潰さない — 縮退対象を広げすぎない対照。"""
    from tsumugin.mcp.rietveld_tools import auto_rietveld

    with pytest.raises(ZeroDivisionError):
        auto_rietveld([], [], runner=_raising_runner(ZeroDivisionError("bug")))


def test_phase_integrated_intensity_reaches_layer_two_output():
    """fit-then-judge P1a タスク 5: 相ごとの積分計算強度を ③ が読めること (欠測は null)。"""
    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    result = AutoRietveldResult(
        stage_results=(), final_rwp=10.0, final_gof=1.0, refined_cells={},
        validity=ValidityReport(passed=True, checks=(), warnings=()),
        phase_integrated_intensity={"A": (7.0, None), "B": (3.0, float("nan"))},
    )
    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    assert payload["phase_integrated_intensity"] == {"A": [7.0, None], "B": [3.0, None]}


def test_unmeasured_observations_are_null_not_empty():
    """計測していない経路 (例: TOPAS) の観測は null — 空 ({} = 食い違いなし) と混同させない。"""
    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    result = AutoRietveldResult(
        stage_results=(), final_rwp=10.0, final_gof=1.0, refined_cells={},
        validity=ValidityReport(passed=True, checks=(), warnings=()),
    )
    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    assert payload["phase_integrated_intensity"] is None
    assert payload["coordinate_freedom_mismatches"] is None


def test_coordinate_freedom_mismatches_reach_layer_two_output():
    """fit-then-judge P1a タスク 6: 座標の自由度の食い違いを ③ が読めること。"""
    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    result = AutoRietveldResult(
        stage_results=(), final_rwp=10.0, final_gof=1.0, refined_cells={},
        validity=ValidityReport(passed=True, checks=(), warnings=()),
        coordinate_freedom_mismatches={"p": (("O1", "??", "1"),)},
    )
    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    assert payload["coordinate_freedom_mismatches"] == {"p": [["O1", "??", "1"]]}


def test_correlation_group_violation_is_degraded_at_the_boundary():
    """③ が相関群を割る段を `stages` で渡すと engine が `CorrelationGroupViolation` を送出する。
    これは入力の誤りなので ② の境界で error dict にする (以前は ValueError だけを継いでいて
    ドメインエラーとして扱われず、境界を越えていた)。"""
    from tsumugin.autorietveld.recipe import CorrelationGroupViolation
    from tsumugin.mcp.rietveld_tools import auto_rietveld

    out = auto_rietveld([], [], runner=_raising_runner(CorrelationGroupViolation("群を分割")))
    assert out == {"error": "群を分割", "error_type": "CorrelationGroupViolation"}


def test_degrade_domain_errors_decorator():
    """関数レベルのドメインエラー縮退 (M4)。論理バグは透過させる。"""
    from tsumugin.errors import InvalidPhaseSpecError
    from tsumugin.mcp._degrade import degrade_domain_errors

    @degrade_domain_errors
    def tool(exc):
        raise exc

    assert tool(InvalidPhaseSpecError("x")) == {"error": "x", "error_type": "InvalidPhaseSpecError"}
    with pytest.raises(ZeroDivisionError):
        tool(ZeroDivisionError("bug"))


@pytest.mark.parametrize(
    "module, name",
    [
        ("tsumugin.mcp.insitu_tools", "sequential_rietveld"),
        ("tsumugin.mcp.anchor_tools", "anchored_sequential"),
        ("tsumugin.mcp.operando_diag_tools", "repair_frames"),
    ],
)
def test_series_tools_degrade_engine_domain_errors(module, name):
    """系列の ② ツールも、精密化の奥で出るドメインエラーを error dict にする (M4)。

    縮退の振舞いは上の装飾子のテストが担う。ここでは 3 ツールに装飾が**実際に掛かっている**
    ことを確かめる (実行には系列データと精密化が要るので、モジュールのソースの装飾行で見る)。
    """
    import importlib
    import inspect

    src = inspect.getsource(importlib.import_module(module))
    assert f"@degrade_domain_errors\ndef {name}(" in src


def test_release_params_flags_are_validated_like_stages():
    """`ReleaseParams` の flags も `stages` と同じ検証を通す — 迂回すると綴りが黙って凍結に化ける (N4)。"""
    from tsumugin.mcp.rietveld_tools import refine_with_revisions

    out = refine_with_revisions(
        [], [], [{"type": "ReleaseParams", "label": "r", "flags": {"freeze_others": ["zero"]}}],
        runner=_raising_runner(AssertionError("検証で止まらず実行された")),
    )
    assert out["error_type"] == "ValueError" and "未知の名前" in out["error"]
def _call(tool: str, phases, seen: list) -> dict:
    from tsumugin.mcp.rietveld_tools import refine_with_revisions

    runner = _capturing_runner(seen)
    if tool == "auto_rietveld":
        return auto_rietveld([_HIST], phases, runner=runner)
    return refine_with_revisions([_HIST], phases, [], runner=runner)


@pytest.mark.parametrize("tool", ["auto_rietveld", "refine_with_revisions"])
def test_refine_cell_null_reaches_the_engine_as_refined(tool):
    """③ が「未指定」の null を送っても、相の格子が黙って凍結されないこと。

    旧実装は ``bool(None) == False`` で engine に ``refine_cell=False`` を渡していた
    (GSAS は Cell 解放を飛ばす — 例外も警告も無く、格子は初期値のまま出版される)。
    """
    seen: list = []
    out = _call(
        tool, [{"structure_path": "a.cif", "phase_name": "A", "refine_cell": None}], seen
    )
    assert "error" not in out
    assert [p.refine_cell for p in seen[0].phases] == [True]


@pytest.mark.parametrize("tool", ["auto_rietveld", "refine_with_revisions"])
def test_refine_cell_string_is_an_error_dict_not_a_silent_flip(tool):
    seen: list = []
    out = _call(
        tool, [{"structure_path": "a.cif", "phase_name": "A", "refine_cell": "false"}], seen
    )
    assert out["error_type"] == "ValueError" and "refine_cell は真偽値" in out["error"]
    assert seen == []  # 精密化を回してから失敗しない


def test_result_with_an_instrument_profile_survives_the_mcp_json_boundary():
    """source_rwp 省略の instrument_profile でも、応答 (specs 同梱) が JSON に乗ること。

    旧実装は specs に NaN を載せ、server の ``json.dumps(allow_nan=False)`` が**精密化を回した後に**
    応答全体を error dict へ置き換えていた。
    """
    import json

    seen: list = []
    hist = {**_HIST, "instrument_profile": {"values": {"U": 1.0}}}
    out = auto_rietveld(
        [hist], [{"structure_path": "a.cif", "phase_name": "A"}],
        runner=_capturing_runner(seen),
    )
    assert "error" not in out
    json.dumps(out, allow_nan=False)
    assert out["specs"]["histograms"][0]["instrument_profile"]["source_rwp"] is None


@pytest.mark.parametrize("tool", ["auto_rietveld", "refine_with_revisions"])
def test_layer_two_tools_forward_an_unspecified_seed_profile_as_none(monkeypatch, tool):
    """★#221: ② の 2 ツールの既定は None (= バックエンドの既定)。ツール側の既定が False に
    戻ると、TOPAS の既定 (種付けあり) を ② の経路だけが黙って外す。"""
    import tsumugin.mcp.rietveld_tools as tools

    seen: dict[str, object] = {}

    def fake_runner_factory(seed, **kw):
        seen.update(kw)
        raise ValueError("stop after capturing")

    monkeypatch.setattr(tools, "_default_gsas_runner", fake_runner_factory)
    args = ([], [], []) if tool == "refine_with_revisions" else ([], [])
    out = getattr(tools, tool)(*args, backend="topas")
    assert out.get("error") == "stop after capturing", out
    assert seen["seed_profile"] is None


def test_final_checks_run_by_default_on_topas_and_can_be_turned_off():
    """runner はレシピを自分で組むので、エンジンの既定に任せると ② からは一度も回らない。"""
    assert _captured_engine_kwargs("topas")["final_checks"] is True
    assert _captured_engine_kwargs("topas", final_checks=False)["final_checks"] is False
    assert "final_checks" not in _captured_engine_kwargs("gsasii")


@pytest.mark.parametrize("value", [True, False])
def test_final_checks_on_gsas_is_an_error(value):
    out = auto_rietveld([], [], final_checks=value)
    assert "final_checks" in out["error"]


def test_final_checks_with_search_is_refused():
    out = auto_rietveld([], [], final_checks=True, search=["polish"])
    assert "final_checks" in out["error"]
