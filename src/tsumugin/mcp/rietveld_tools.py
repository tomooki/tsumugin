"""薄い MCP 5 ツール (M8 要素3 + REQ-SAR-40x + M12 バックエンド選択) — 実構造自動 Rietveld の計器+アクチュエータ。

閉ループの丸ごと (agentic_analyze) は **出さない**。③ (Claude Code) が以下を反復駆動して回す
(architecture.md §0, §6, 二重反転回避):

- ``auto_rietveld``: spec (JSON) を run_auto_rietveld で実行 → 段階別/最終 Rwp・格子・validity・
  **残差レポート**・**出版値** (重量分率 ± esd・格子 esd) を構造化して返す。spec ハンドルは
  stateless echo (サーバ状態なし)。残差配列
  (実データで 2392 点 × 3 本 ≈ 150KB) は跨がせず、小さなレポートのみサーバ側で算出して同梱する
  (operando 診断 ②, docs/design/operando-diagnosis/architecture.md §2)。
  ⚠ **``phase_weight_fractions`` が定量相分析の出版値**であり ``phase_fractions`` (Scale) ではない。
- ``propose_next_actions``: 直前結果 + 残差シグネチャ → ActionProposal[] (rationale/priority/**safe**)。
- ``refine_with_revisions``: spec + ③ が決めた AnalysisAction[] を適用して再実行。
- ``propose_data_preprocessing``: 観測ファイル → **データレンジ / 背景項数 / 除外領域候補**
  (① `autorietveld.autorange`, REQ-SAR-401/402/403)。**提案のみ** — 除外領域は自動適用しない
  (P-SAR-3: 未知相のピークをアーチファクトとして消すと相同定を殺す)。手で決めていた前処理
  (CaTeO3 の背景 24 項・T4 のデータリミット) を関数化したもので、返り値は ``auto_rietveld`` /
  ``sequential_rietveld`` の入力へそのまま貼れる。

**SDK 非依存**: 素の型 dict のみを返す (json.dumps allow_nan=False 安全)。GSAS は runner 内で遅延
import。runner は注入可能 (既定 GSAS 駆動; テストは決定論スタブ)。

信頼性: 🔵 architecture.md §6 の 3 ツール表 + docs/design/stable-auto-rietveld/architecture.md WS-4。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable, Mapping, Sequence

from .._json import finite_or_none
from ..autorietveld import (
    AutoRietveldResult,
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    StabilityOptions,
    ValidityReport,
)
from ..autorietveld.backends import DEFAULT_BACKEND, normalize_backend
from ..autorietveld.search import (
    CANDIDATE_NAMES,
    DEFAULT_CANDIDATES,
    RecipeCandidate,
    SearchConfig,
    run_recipe_search,
)
from ..errors import TsumuginError
from ..gpxstore import fallback_warning, is_fallback_warning
from ._degrade import degrade_oserror
from ._gpx_spec import gpx_args
from ._recipe_spec import stage_from_dict, stage_to_dict, stages_from_dicts
from ..refine_loop.action import (
    AnalysisInput,
    ReleaseParams,
    RestrictUiso,
    SetAbsorption,
    releases_absorption,
)
from ..refine_loop.diagnostics import ActionProposal, ResidualFeatures
from ..refine_loop.diagnostics import propose_next_actions as _propose
from ..refine_loop.orchestrator import _default_gsas_runner
from ..refine_loop.serialization import (
    action_from_dict,
    features_from_dicts,
    proposals_payload,
    read_hist_id,
    unknown_feature_keys,
)
#: 反射位置を自前で立てるときの既定波長 (Cu Kα1 = 実験室 X 線であるという**主張**)。
#: `identify_and_add_phase` と**同じ定数を共有する** — 値を 2 系統持つと片方だけが古くなる。
from .insitu_tools import _CU_KA1
from .operando_diag_tools import residual_report_to_dict

Runner = Callable[[AnalysisInput], AutoRietveldResult]
#: 探索 (REQ-SAR-500) 用の候補ランナー。``Runner`` (AnalysisInput 版) とは**別の型**である —
#: 候補はレシピもヒストグラム (適応層のレンジ) も変えるので `AnalysisInput` では表せない。
#: `runner` と同じくテスト注入専用のシームで、実運用経路は JSON spec (``search``) である。
SearchRunner = Callable[[RecipeCandidate], AutoRietveldResult]

__all__ = [
    "RIETVELD_TOOLS",
    "auto_rietveld",
    "export_claims_csv",
    "list_refinement_backends",
    "propose_data_preprocessing",
    "propose_next_actions",
    "refine_with_revisions",
]


def _specs_dict(inp: AnalysisInput) -> dict[str, object]:
    """spec ハンドル (stateless echo): ③ が refine_with_revisions へ差し戻すための往復可能な spec。

    ``stages`` (Issue #101: ③ が渡した追加段階 = ``AnalysisInput.extra_stages``) も同梱する —
    背景係数と同じく、渡した spec がそのまま往復できないと ③ は次呼び出しで追加段階を失う。
    """
    return {
        "histograms": [h.to_dict() for h in inp.histograms],
        "phases": [p.to_dict() for p in inp.phases],
        "background_coeffs": inp.background_coeffs,
        "stages": [stage_to_dict(s) for s in inp.extra_stages],
    }


def _residual_report_dict(result: AutoRietveldResult) -> dict[str, object] | None:
    """精密化結果から残差レポートを**サーバ側で**算出し素の型 dict で返す (None = 残差なし)。

    【配列を跨がせない】: ``residual_two_theta``/``residual_intensity``/``residual_sigma`` は実データで
      2392 点 × 3 本 ≈ 150KB あり、MCP 境界を跨がせるべきでない。一方レポートは数個の float +
      ~6 特徴と小さいため、ここで算出して同梱する。これにより ③ (MCP しか触れない skill) が
      残差診断 (J2/J3: 未説明ピーク → 欠落相/対称性低下) を**再精密化なしに**行える
      (architecture.md §2 の ``residual_report`` 行)。
    【縮退】: ``residual_report_from_result`` は残差フィールドが空/長さ不一致/全点非有限のとき
      None を返す (後方互換の既定は空タプル = スタブ runner や旧構築)。その場合は None を返し、
      呼び出し側が ``"residual_report": None`` として出す (キーは常に存在させスキーマを安定させる)。
    """
    from ..autorietveld.residual_report import residual_report_from_result

    rep = residual_report_from_result(result)
    if rep is None:
        return None
    return residual_report_to_dict(rep)


def _atom_scalars(
    values: Mapping[str, Mapping[str, "float | None"]],
) -> dict[str, dict[str, "float | None"]]:
    """相名 → 原子ラベル → 値 を JSON 安全にする (非有限値は None)。"""
    return {
        phase: {label: finite_or_none(v) for label, v in atoms.items()}
        for phase, atoms in values.items()
    }


def _atom_scalars_from_dict(
    raw: object, *, missing: "float | None"
) -> dict[str, dict[str, "float | None"]]:
    """`_atom_scalars` の逆写像。``null`` は ``missing`` にして、原子のキーは落とさない。

    値の null は発散した印なので NaN へ戻す (消すと下流には問題の無い相に見える)。esd は None のまま。
    """
    return {
        str(phase): {
            str(label): missing if v is None else float(v) for label, v in atoms.items()
        }
        for phase, atoms in (raw or {}).items()  # type: ignore[attr-defined]
    }


def _result_to_dict(result: AutoRietveldResult, inp: AnalysisInput) -> dict[str, object]:
    """AutoRietveldResult + spec を素の型 dict へ (③ の判断入力)。"""
    return {
        "specs": _specs_dict(inp),
        # 【final_rwp は常に**データ項のみ**】: restraint を χ² に入れても意味が切り替わらない
        #   (`AutoRietveldResult.final_rwp` の契約)。penalty 込みの生 Rwp は別キーで並べる —
        #   ③ が 2 つの値を**同じ列**として比較しないための分離。
        "final_rwp": finite_or_none(result.final_rwp),
        "final_gof": finite_or_none(result.final_gof),
        # 除外窓の外だけで測り直した Rwp (#192)。null = 補正が要らない (除外窓なし・TOPAS)。
        "rwp_included": finite_or_none(result.rwp_included),
        # 拘束を χ² に入れたときだけ非 None (None = penalty なし = final_rwp と同義)。
        #   ここを落とすと ③ から見て「拘束がどれだけ引いているか」が結果に一切現れない。
        "final_rwp_penalized": finite_or_none(result.final_rwp_penalized),
        "final_restraint_penalty": finite_or_none(result.final_restraint_penalty),
        "n_obs": result.n_obs,
        # 相ごとの積分計算強度 Σ Fc²·Icorr (ヒストグラム索引順; その相が無ければ null)。
        #   どの相が散乱を担っているかの観測 (相分率は潰れうるので別に要る)。
        #   null = 計測していない (例: TOPAS 経路)。{} と混同させない。
        "phase_integrated_intensity": (
            None
            if result.phase_integrated_intensity is None
            else {
                name: [finite_or_none(v) if v is not None else None for v in values]
                for name, values in result.phase_integrated_intensity.items()
            }
        ),
        # 座標の自由度の食い違い: 相名 → [[原子, 原子行の site symmetry, 再計算した site
        #   symmetry], ...]。空 = なし。engine が黙って座標を凍結した原子をここで見つける。
        #   null = 計測していない (例: TOPAS 経路) — 空 ({} = 食い違いなし) と区別する。
        "coordinate_freedom_mismatches": (
            None
            if result.coordinate_freedom_mismatches is None
            else {
                name: [list(t) for t in found]
                for name, found in result.coordinate_freedom_mismatches.items()
            }
        ),
        "stages": [
            {
                "label": s.label,
                "rwp": finite_or_none(s.rwp),
                "rwp_penalized": finite_or_none(s.rwp_penalized),
                "gof": finite_or_none(s.gof),
                "n_params": s.n_params,
                "converged": bool(s.converged),
                "reverted": bool(s.reverted),
                # revert の理由と no-op は語彙の決まった独立キーで出す (note の文言に頼らせない)。
                #   revert したのに理由を記録しない経路 (例: TOPAS) は "unrecorded" と明示する
                #   (null だと「受理」と区別できない)。noop は検査していなければ null。
                "revert_reason": (
                    s.revert_reason
                    if s.revert_reason is not None
                    else ("unrecorded" if s.reverted else None)
                ),
                "noop": s.is_noop,
                # 格子の発散で格子を止めた相 (#190)。段は受理でも、この相の格子は解けていない。
                "cells_held": list(s.cells_held),
                # 【note を落とさない (★ ②到達可能性)】: 段の所見 (``unconverged`` /
                #   ``noop`` / ``pruned=N`` / ``bound_hits=N`` / ``auto_frozen_cells=…``) は
                #   **ここにしか出ない**。ledger は ② の戻り値に含まれないので、note を落とすと
                #   ③ から見て診断ゲートも箱拘束も「結果に何も現れない」機能になる。
                "note": s.note,
            }
            for s in result.stage_results
        ],
        # 計算が成り立たずに revert された段 (#190)。「改善しなかった」段 (worse) は含まない。
        "failed_stages": list(result.failed_stages),
        # 格子が発散したので固定したまま終わった相 (#190)。``refined_cells`` の値は出発値で、結果ではない。
        "held_cells": list(result.held_cells),
        # 【ε は出版値】: 温度差をどれだけ吸収したかは ``refined_cells`` からは読めない
        #   (あちらは構造としての 1 本のセル)。空 dict = 張っていない/未対応経路。
        "cell_strain": {
            phase: dict(axes) for phase, axes in (result.cell_strain or {}).items()
        },
        # esd を伴わない精密化値は出版できない (±0.002% と ±0.4% で意味が反転する)。
        "cell_strain_esd": {
            phase: dict(axes) for phase, axes in (result.cell_strain_esd or {}).items()
        },
        # 【系列で固定する量の値 (#249)】: 代表フレームで決めた値を系列の固定値 (instrument spec の
        #   ``fixed_zero_deg`` / phases[] の ``fixed_preferred_orientation`` /
        #   ``fixed_crystallite_size_nm``) へ**そのまま**渡すための出力。ここに無いと ③ は INP を
        #   読みに行くしかない。ゼロ点 [°2θ] は ``hist_profile[i]["Zero"]`` (GSAS は U,V,W 等も並ぶ)。
        "hist_profile": [
            {str(k): finite_or_none(float(v)) for k, v in profile.items()}
            for profile in result.hist_profile
        ],
        "preferred_orientation": {
            phase: {hkey: dict(value) for hkey, value in per_hist.items()}
            for phase, per_hist in (result.preferred_orientation or {}).items()
        },
        "crystallite_size_nm": {
            phase: {hkey: finite_or_none(v) for hkey, v in per_hist.items()}
            for phase, per_hist in (result.crystallite_size_nm or {}).items()
        },
        # 幅を全部サイズとみなした下限 [nm] (TOPAS)。装置・歪みを引いていない — 引用する量ではない。
        "width_size_bound_nm": {
            phase: {hkey: finite_or_none(v) for hkey, v in per_hist.items()}
            for phase, per_hist in (result.width_size_bound_nm or {}).items()
        },
        # 【相ごとの装置プロファイル (#294, TOPAS)】: TOPAS は TCHZ を相ごとに持つ。全相で同じ値の
        #   ときだけ ``hist_profile`` にも U,V,W,X,Y (GSAS の語彙と単位) が並ぶ。軸発散は
        #   ``hist_profile[i].Simple_Axial_Model`` [mm] (GSAS の SH/L とは別の量)。
        "phase_profile": {
            phase: {
                hkey: {k: finite_or_none(float(v)) for k, v in values.items()}
                for hkey, values in per_hist.items()
            }
            for phase, per_hist in (result.phase_profile or {}).items()
        },
        # 【精密化後の構造と計算パターン (#294)】: 相名 → CIF パス / ヒストグラム順の Ycalc ファイル
        #   (見出し付きタブ区切り: x, yobs, ycalc, ydiff, weight, ycalc_nonphase, ycalc[相]…)。
        #   ① にあっても ② に無ければ ③ は受け取れない。空 = 書き出していない (保存しない解析等)。
        "exported_cifs": dict(result.exported_cifs or {}),
        # 【段列の後の最終検査 (TOPAS)】: 戻した段の再試験・偽極小の検査・占有率と ADP の相関。
        #   空 = 回していない (GSAS 経路・系列・final_checks=false)。「検査して問題なし」とは違う。
        "final_checks": dict(result.final_checks or {}),
        "fit_pattern_paths": list(result.fit_pattern_paths),
        # 【電池セルの層補正 (cell_layers, TOPAS 専用)】: 入射面の変位 s₀ [mm] (ヒストグラム順; 層の
        #   無いヒストグラムは null) は系列の固定値 (``cell_layers.entry_displacement_mm`` +
        #   ``refine_displacement: false``) へ、層ごとの µ [1/cm] は ``layers[].mu_cm`` へそのまま渡せる。
        "hist_cell_displacement_mm": [finite_or_none(v) for v in result.hist_cell_displacement_mm],
        "hist_cell_displacement_esd": [finite_or_none(v) for v in result.hist_cell_displacement_esd],
        "hist_cell_layer_mu": [
            [{"layer": name, "mu_cm": finite_or_none(mu), "source": source} for name, mu, source in layers]
            for layers in result.hist_cell_layer_mu
        ],
        "refined_cells": {
            # 発散/崩壊した精密化で GSAS が NaN/Inf セルを返しうるため finite_or_none で None 化
            # (allow_nan=False の json.dumps クラッシュを防ぐ; 他フィールドと同一規律)。
            name: [finite_or_none(x) for x in cell] for name, cell in result.refined_cells.items()
        },
        "validity": {
            "passed": bool(result.validity.passed),
            "checks": [[name, bool(ok), detail] for name, ok, detail in result.validity.checks],
            "warnings": list(result.validity.warnings),
        },
        # 【残差レポート同梱 (operando 診断 ②)】: 大きな残差配列は跨がせず、小さなレポートのみを
        #   サーバ側で算出して返す。残差フィールドが空 (既定/スタブ) なら None (キーは常に存在) 🔵
        "residual_report": _residual_report_dict(result),
        # 【出版値 (Issue #96 レビュー)】: `phase_fractions` は **Scale** であって重量分率ではない。
        #   単位胞質量が相間で異なると乖離する (実測 K2Mn[Fe(CN)6] tetra: 同じ fit で 65.6 Scale%
        #   が 47.2 wt%。乖離はフレーム毎に違い [実測 1.39-1.62 倍]、大きさは単位胞質量比
        #   [cubic 1103.4 / tetra 517.8 amu = 2.13 倍] と分率で決まる = **換算係数は無い**)。
        #   定量相分析の出版値は重量分率であり、esd を伴わない
        #   精密化値は出版できない。① にあっても ② に無ければ ③ は受け取れない (★ 規則)。
        #   キーは常に存在させる (欠落と「esd=0」を ③ が取り違えないため; residual_report と同一規律)。
        "phase_weight_fractions": {
            name: finite_or_none(v) for name, v in result.phase_weight_fractions.items()
        },
        "phase_weight_fraction_esd": {
            name: finite_or_none(v) for name, v in result.phase_weight_fraction_esd.items()
        },
        "cell_esd": {
            name: [finite_or_none(x) for x in esd] for name, esd in result.cell_esd.items()
        },
        # 【精密化座標 + esd】: 座標は出版値なので esd とセットで出す。**esd の 3 状態を潰さない** —
        #   ``>0.0`` = 精密化した su / ``0.0`` = 対称拘束で厳密に固定 (真の陳述) /
        #   ``null`` = この精密化では決まっていない。0.0 と null を同一視すると「厳密に固定された
        #   座標」と「決まらなかった座標」が読み分けられなくなる (`cell_esd` と同じ規律)。
        "atom_coords": {
            phase: {label: [finite_or_none(x) for x in xyz] for label, xyz in atoms.items()}
            for phase, atoms in result.atom_coords.items()
        },
        # 【微細構造 (サイズ/微小歪み) + esd】: **収束の判定対象は「構造 + 歪」**なので、
        #   歪は装置プロファイル (nuisance) と分けて出す。
        "hap_size": {
            ph: {h: finite_or_none(v) for h, v in d.items()}
            for ph, d in result.hap_size.items()
        },
        "hap_mustrain": {
            ph: {h: finite_or_none(v) for h, v in d.items()}
            for ph, d in result.hap_mustrain.items()
        },
        "hap_size_esd": {
            ph: {h: finite_or_none(v) if v is not None else None for h, v in d.items()}
            for ph, d in result.hap_size_esd.items()
        },
        "hap_mustrain_esd": {
            ph: {h: finite_or_none(v) if v is not None else None for h, v in d.items()}
            for ph, d in result.hap_mustrain_esd.items()
        },
        "atom_coord_esd": {
            phase: {label: [finite_or_none(x) for x in esd] for label, esd in atoms.items()}
            for phase, atoms in result.atom_coord_esd.items()
        },
        # 【占有率・Uiso + esd (Issue #200)】: 鍵は原子ラベル (CIF の並び順に依存しない)。esd の
        #   ``null`` は「この精密化では決まっていない」(解放していない・段が取り消された)。0.0 にしない。
        #   ⚠ 正の esd だけでは「決まった」と言えない — 上下限で止まった値も esd を持つ
        #   (GSAS は `clamped_parameters`、TOPAS は段の note の ``LIMIT_…`` に出る)。
        #   異方性の原子は Uiso を持たないので `atom_uiso` にキーが無い。両者は相関するので対で出す。
        "atom_occupancy": _atom_scalars(result.atom_occupancy),
        "atom_occupancy_esd": _atom_scalars(result.atom_occupancy_esd),
        "atom_uiso": _atom_scalars(result.atom_uiso),
        "atom_uiso_esd": _atom_scalars(result.atom_uiso_esd),
        # 【決まらなかったパラメータ (REQ-SAR-103)】: 最終収束後に残った ``esd >= |値|``。
        #   **これは失敗ではなく所見** — 「このデータではこのパラメータは決まらない」という
        #   情報であり、③ がモデルを疑う材料になる (NaCuHCF の占有率発散が Ow 必要性の決め手に
        #   なったのと同種の診断信号)。凍結して隠さず、そのまま渡す。
        #   ⚠ 空リストは「弱い変数が無かった」**ではなく**「診断を要求していない」ことがある —
        #   `stability.report_undetermined` を立てて初めて埋まる。
        "undetermined_parameters": [w.to_dict() for w in result.undetermined_parameters],
        # 比 (``esd/|値|``) が構造的に意味を持たないため判定対象外にした変数 (既定 dAx/dAy/dAz)。
        #   捨てずに並べるのは、報告が**何を見なかったか**を隠さないため。
        "undetermined_exempt": [w.to_dict() for w in result.undetermined_exempt],
        # この結果の fit で凍結されていた変数 (救済 + 毎段プルーニング + 最終研磨)。
        #   出版値がどの母数集合の上に載っているかを ③ が読める唯一の窓。
        "frozen_parameters": list(result.frozen_parameters),
        # 上下限に達して境界値で止まった変数。値を精密化結果として報告しない。
        "clamped_parameters": list(result.clamped_parameters),
        # 相名 → 実際に精密化したその相の変数の数 (相分率を除く; #262)。相数の違う fit を bic で比べる
        #   ときの、足した相の罰の検算に使う。
        "phase_n_params": {k: int(v) for k, v in result.phase_n_params.items()},
        # 相名 → 上下限で止まって変数から外れた数。足した相の罰に数える。
        "phase_n_clamped": {k: int(v) for k, v in result.phase_n_clamped.items()},
        # 最終研磨 (opt-in) の記録。null = 研磨していない。非 null かつ ``applied`` なら
        #   **final_rwp は一部の変数を凍結した fit の値**である (黙って意味を変えない)。
        "final_polish": result.final_polish.to_dict() if result.final_polish else None,
        "gpx_path": result.gpx_path,
        # 【どのエンジンで精密化したか】: "gsasii" / "topas" (M12)。Rwp や BIC を跨いで比較する
        #   ときの前提条件なので常に出す。出所を隠すと ③ が「同じ数字だから同じ条件」と読む。
        "backend": result.backend,
        # バックエンド中立の成果物ハンドル。TOPAS では .gpx が無いので `gpx_path` は空になり、
        #   MEM 経路 (gpx を要求する) は適用できない。
        "project_path": result.project_path,
        # 【joint の内訳】: 索引順のヒストグラム別 Rwp。総合値 (`final_rwp`) だけでは
        #   **どちらのヒストグラムが悪いのか分からない** — 放射源ごとに当てはまりが大きく
        #   違うのが普通なので、③ が次に何を触るか決めるのに要る。空 = 未計測。
        "histogram_rwp": list(result.histogram_rwp),
        # 【成果物の退避を黙らない (gpx-retention 設計 §5)】: 頼まれた根に書けず一時領域へ
        #   退避したときの理由。エンジンは台帳 (`m7_gpx_fallback`) にも書くが、② の単発経路は
        #   台帳を返さないので、ここに無いと ③ に見えるのは %TEMP% を指す `gpx_path` だけになる。
        #   形は兄弟の ② (`compare_structure_models` の `warnings`・探索の `search.warnings`) と同じ。
        #   キーは常に在る (空 = 警告なし。欠落と取り違えさせない)。探索/収束確認経路の退避は
        #   run ディレクトリ単位で決まるので、`_run_search` / `_run_convergence` がそちらの
        #   警告からここへ拾い上げる (③ は経路によらずこのキーを見ればよい)。
        "warnings": (
            [fallback_warning(result.artifact_fallback_reason)]
            if result.artifact_fallback_reason
            else []
        ),
    }


def _run_degrading_domain_errors(
    run: "Callable[[AnalysisInput], AutoRietveldResult]", inp, probe: "_ProbeRequest | None" = None,
) -> dict:
    """runner を実行し、Tsumugin の**ドメインエラー**だけを ``{"error","error_type"}`` へ縮退する。

    精密化の前に engine が送出する入力仕様の誤り (`errors.InvalidPhaseSpecError`: 相に無い
    ラベル・極性原点の site symmetry・TOPAS が実装していない相の指定 等) やエンジン未導入は、
    ここで縮退しないと ② の境界を越える (③ は LLM なので例外は回復不能)。**ドメインエラー以外 (論理バグ) は透過させる** —
    縮退対象を広げると不具合が「入力の誤り」に見えて握り潰される。
    """
    try:
        result = run(inp)
    except TsumuginError as exc:
        return {"error": str(exc), "error_type": type(exc).__name__}
    payload = _result_to_dict(result, inp)
    _attach_claims(payload, result, inp.phases, probe=_run_probe(payload, probe))
    return payload


@dataclass(frozen=True)
class _ProbeRequest:
    """② から頼まれた初期値プローブ (fit-then-judge 1B)。``prober`` はテスト注入専用。"""

    config: object
    prober: "Callable[..., AutoRietveldResult] | None" = None


def _probe_request(
    spec: "Mapping[str, object] | None", prober: "Callable[..., AutoRietveldResult] | None"
) -> "_ProbeRequest | None":
    """``initial_value_probe`` spec を検証する (null = 回さない。不正なキー・値は ValueError)。"""
    if spec is None:
        return None
    from ..autorietveld.probe import ProbeConfig

    if not isinstance(spec, Mapping):
        raise ValueError(f"initial_value_probe は dict です: {type(spec).__name__}")
    return _ProbeRequest(ProbeConfig.from_dict(spec) if spec else ProbeConfig(), prober)


def _run_probe(payload: dict, request: "_ProbeRequest | None") -> object | None:
    """保存した gpx から ±δ のプローブを回し、結果を ``initial_value_probe`` に載せる。

    gpx を保存しなかった呼び出しでは回さず理由を載せる (回さなかった値は基底状態のまま)。
    例外にしない (プローブの失敗は「戻った」と数えないだけ)。
    """
    if request is None:
        return None
    from ..autorietveld.probe import run_initial_value_probe

    outcome = run_initial_value_probe(
        str(payload.get("gpx_path") or ""), request.config,  # type: ignore[arg-type]
        prober=request.prober,
        clamped=tuple(payload.get("clamped_parameters") or ()),  # type: ignore[arg-type]
    )
    payload["initial_value_probe"] = outcome.to_dict()
    return outcome


def _template_derivation(candidate: object) -> "Mapping[str, object] | None":
    """採用候補がテンプレートならその判断 (``derivation``)、それ以外は None。"""
    return getattr(candidate, "derivation", None)


def _mark_template_specs(payload: dict, derivation: "Mapping[str, object] | None") -> None:
    """テンプレートの結果の ``specs`` の相に版の目印を付ける (`_build_input` が再利用を断る)。"""
    if not derivation:
        return
    version = derivation.get("template_version")
    for ph in (payload.get("specs") or {}).get("phases", []):
        ph["template_version"] = version
    payload["template_version"] = version
    payload["template_derivation"] = dict(derivation)


def _attach_claims(
    payload: dict, result: AutoRietveldResult, phases: "Sequence[object]",
    multistart: object | None = None,
    *,
    derivation: "Mapping[str, object] | None" = None,
    probe: object | None = None,
) -> None:
    """② の結果に出版状態を**足す** (fit-then-judge 1A。既存キーは変えない)。

    - ``claims_version`` / ``claims`` (値ごとの `Claim`) / ``judgment_requests`` (決まらなかったこと・
      検査できなかったこと。D の既定回答付き) / ``publishable_values`` (出版してよい値だけ)
    - ``claims_sidecar``: 精密化済み gpx の隣に書いた ``<stem>.claims.json`` (``""`` = 書いていない。
      理由は ``claims_sidecar_reason`` — ``warnings`` は成果物の退避理由の行に使うので混ぜない)
    - 単発・探索・`refine_with_revisions` は収束確認が無いので ``determined`` は付かない。収束確認経路は
      ``multistart`` (Phase B) を渡し、全開始点で一致した値にだけ証人を付ける
    - **例外にしない**: 組み立てに失敗したら ``claims: null``・``publishable_values: {}`` (= 何も出版
      できない側) にし、理由を ``warnings`` に載せる (フィット結果は落とさない)
    """
    # 計算と記録はワークベンチと共通の 1 つの関数 (`claims.publication`) — 規則を片方だけずらさない (P1c)
    from ..claims.publication import publication_state

    warnings = payload.setdefault("warnings", [])
    state = publication_state(
        result, phases, gpx_path=str(payload.get("gpx_path") or ""), multistart=multistart,
        derivation=derivation, probe=probe,
    )
    error = state.pop("error", None)
    payload.update(state)
    if error is not None:
        warnings.append(f"出版状態 (claims) を作れませんでした: {error}")


def _result_from_dict(result: Mapping[str, object]) -> AutoRietveldResult:
    """propose_next_actions が使う最小フィールドで AutoRietveldResult を復元する。"""
    v = result.get("validity") or {}
    validity = ValidityReport(
        passed=bool(v.get("passed", True)),
        checks=tuple(
            (str(name), bool(ok), str(detail)) for name, ok, detail in v.get("checks", ())
        ),
        warnings=tuple(str(w) for w in v.get("warnings", ())),
    )
    cells = {
        name: tuple(float(x) for x in cell)
        for name, cell in (result.get("refined_cells") or {}).items()
    }
    rwp = result.get("final_rwp")
    return AutoRietveldResult(
        stage_results=(),
        final_rwp=float(rwp) if rwp is not None else float("inf"),
        final_gof=float(result.get("final_gof") or 0.0),
        refined_cells=cells,
        validity=validity,
        n_obs=int(result.get("n_obs") or 0),
        atom_occupancy=_atom_scalars_from_dict(  # type: ignore[arg-type]
            result.get("atom_occupancy"), missing=float("nan")),
        atom_occupancy_esd=_atom_scalars_from_dict(result.get("atom_occupancy_esd"), missing=None),
        atom_uiso=_atom_scalars_from_dict(  # type: ignore[arg-type]
            result.get("atom_uiso"), missing=float("nan")),
        atom_uiso_esd=_atom_scalars_from_dict(result.get("atom_uiso_esd"), missing=None),
    )


def _build_input(
    histograms: Sequence[Mapping[str, object]],
    phases: Sequence[Mapping[str, object]],
    background_coeffs: int,
    extra_stages: Sequence[Mapping[str, object]] | None = None,
) -> AnalysisInput:
    """spec (JSON) を `AnalysisInput` へ変換する。

    :param extra_stages: 段階解放レシピの追加段階 spec (Issue #101: ``AnalysisInput.extra_stages``
        への到達口)。不正な段階 spec は `stages_from_dicts` が ``ValueError`` を送出する
        (呼び出し側が error dict へ縮退する)。
    """
    # テンプレートがコンパイルした相の指定 (目印 template_version) は `PhaseSpec.from_dict` が断る (全 ② ツール共通)
    return AnalysisInput(
        histograms=tuple(HistogramSpec.from_dict(h) for h in histograms),
        phases=tuple(PhaseSpec.from_dict(p) for p in phases),
        background_coeffs=background_coeffs,
        extra_stages=stages_from_dicts(extra_stages),
    )


def _run_search(
    inp: AnalysisInput,
    names: Sequence[str],
    search_config: Mapping[str, object] | None,
    max_cyc: int,
    opts: StabilityOptions,
    search_runner: "SearchRunner | None",
    *,
    gpx_dir: str | None,
    save_gpx: bool,
    template: object | None = None,
    template_pass1_runner: object | None = None,
    probe: "_ProbeRequest | None" = None,
) -> dict:
    """レシピ探索を実行し「採用候補の結果 + 候補表」を返す (REQ-SAR-500/501)。

    返り値は**通常の `auto_rietveld` と同じ形**に ``search`` キーを足したものにする。③ が
    「探索したときだけ別の読み方をする」必要が無いようにするためで、``specs`` は**採用候補の
    入力** (適応層が変えたレンジ/背景を含む) を返すので、そのまま `refine_with_revisions` へ
    持ち回れる。
    """
    from dataclasses import replace as _replace

    if inp.extra_stages and "template" in names:
        # テンプレートは段列をコンパイルする — 追加段階を足すと「テンプレートの結果」ではなくなる。
        raise ValueError(
            "stages (追加段階) と候補 'template' は同時に指定できません "
            "(テンプレートは段列そのものをコンパイルする)"
        )
    summary = run_recipe_search(
        inp.histograms,
        inp.phases,
        names=names,
        background_coeffs=inp.background_coeffs,
        config=SearchConfig.from_dict(search_config),
        runner=search_runner,
        # ③ が渡した追加段階は**全候補の末尾**に足す (どの候補で試したかで意味が変わらない)。
        candidates=None if not inp.extra_stages else _with_extra_stages(inp, names),
        max_cyc=max_cyc,
        stability=opts,
        # 【成果物の指定は ① へ明示的に運ぶ】: 探索は `_default_gsas_runner` を通らないので、
        #   ここで落とすと ``save_gpx=False`` (唯一の opt-out) も明示 ``gpx_dir`` も**黙って
        #   無視され**、全候補が既定 (env → データ隣接) へ書かれる。Rwp には現れない。
        gpx_dir=gpx_dir,
        save_gpx=save_gpx,
        template_declarations=template,  # type: ignore[arg-type]
        template_pass1_runner=template_pass1_runner,  # type: ignore[arg-type]
    )
    selected = summary.selected
    if selected is None or selected.result is None:
        failed: dict = {
            "error": "探索の全候補が失敗しました: " + " / ".join(summary.warnings),
            "error_type": "RecipeSearchFailed",
            "search": summary.to_dict(),
        }
        # 失敗した候補の成果物もこの run に残る — 置き場所が一時領域なら error でも言う。
        _lift_fallback_warnings(failed, summary.warnings)
        return failed
    chosen = _replace(
        inp,
        histograms=selected.candidate.histograms,
        background_coeffs=selected.candidate.background_coeffs,
        # テンプレートは相の指定もコンパイルしている (非対象相の構造凍結・Uiso の組)
        phases=selected.candidate.phases or inp.phases,
    )
    payload = _result_to_dict(selected.result, chosen)
    derivation = _template_derivation(selected.candidate)
    _mark_template_specs(payload, derivation)
    _attach_claims(
        payload, selected.result, chosen.phases, derivation=derivation,
        probe=_run_probe(payload, probe),
    )
    payload["search"] = summary.to_dict()
    _lift_fallback_warnings(payload, summary.warnings)
    return payload


#: `multistart` spec が受け付けるキー (閉じた語彙 — 未知キーは大声で落とす)。
_MULTISTART_KEYS = frozenset(
    {"n_starts", "lattice_frac", "coord_jitter_ang", "jitter_seed", "jobs"}
)


def _run_convergence(
    inp: AnalysisInput,
    names: "Sequence[str]",
    search_config: "Mapping[str, object] | None",
    multistart: "Mapping[str, object]",
    max_cyc: int,
    opts: StabilityOptions,
    search_runner: "SearchRunner | None",
    *,
    gpx_dir: str | None,
    save_gpx: bool,
    template: object | None = None,
    template_pass1_runner: object | None = None,
    probe: "_ProbeRequest | None" = None,
    multistart_runner: object | None = None,
) -> dict:
    """規定の標準経路 (手順最適化 → 収束確認) を実行する。

    返り値は**通常の `auto_rietveld` と同じ形**に ``search`` と ``convergence`` を足したもの。
    ③ が「収束確認したときだけ別の読み方をする」必要が無いようにする (探索と同じ規律)。

    ⚠ ``final_rwp`` 以下は**収束確認の最良フィット**である (単発ではなく)。同じ手順で複数点
    走らせた最良は単発と同等以上なので、単発を返すと確認のために回した計算を捨てることになる。
    """
    from dataclasses import replace as _replace

    from ..autorietveld.confirm import optimize_then_confirm

    unknown = set(multistart) - _MULTISTART_KEYS
    if unknown:
        raise ValueError(
            f"multistart に未知のキー {sorted(unknown)} があります "
            f"(許容キー: {sorted(_MULTISTART_KEYS)})"
        )
    if inp.extra_stages:
        # 【黙って落とさない】: `optimize_then_confirm` は候補を**名前**で受けるので、③ が
        #   渡した追加段階を運ぶ口が無い。黙って無視すると「追加段階つきで収束確認した」と
        #   読まれる — 実際には確認していない手順の傍証になる。
        raise ValueError(
            "extra_stages と multistart は同時に指定できません "
            "(収束確認は候補名で手順を固定するため追加段階を運べない)。"
            "追加段階を試すなら search 単独で、収束確認するなら extra_stages なしで呼ぶ"
        )
    kwargs = {k: multistart[k] for k in _MULTISTART_KEYS if k in multistart}
    report = optimize_then_confirm(
        inp.histograms,
        inp.phases,
        candidates=tuple(names),
        search_config=SearchConfig.from_dict(search_config),
        background_coeffs=inp.background_coeffs,
        max_cyc=max_cyc,
        stability=opts,
        search_runner=search_runner,
        multistart_runner=multistart_runner,
        template_declarations=template,
        template_pass1_runner=template_pass1_runner,
        # 探索と同じ理由で明示的に運ぶ (Phase A の候補と Phase B の開始点の両方へ届く)。
        gpx_dir=gpx_dir,
        save_gpx=save_gpx,
        **kwargs,  # type: ignore[arg-type]
    )
    if report.best is None:
        failed: dict = {
            "error": "手順が 1 つも立たなかったため収束確認へ進めませんでした: "
            + " / ".join(report.warnings),
            "error_type": "ConvergenceNotAttempted",
            "convergence": report.to_dict(),
        }
        _lift_fallback_warnings(failed, report.warnings)
        return failed
    selected = report.search.selected if report.search is not None else None
    chosen = inp
    derivation = None
    if selected is not None:
        chosen = _replace(
            inp,
            histograms=selected.candidate.histograms,
            background_coeffs=selected.candidate.background_coeffs,
            phases=selected.candidate.phases or inp.phases,
        )
        derivation = _template_derivation(selected.candidate)
    payload = _result_to_dict(report.best, chosen)
    _mark_template_specs(payload, derivation)
    _attach_claims(
        payload, report.best, chosen.phases, report.multistart, derivation=derivation,
        probe=_run_probe(payload, probe),
    )
    if report.search is not None:
        payload["search"] = report.search.to_dict()
    payload["convergence"] = report.to_dict()
    _lift_fallback_warnings(payload, report.warnings)
    return payload


def _lift_fallback_warnings(payload: dict, nested: Sequence[str]) -> None:
    """探索/収束確認の警告にある**成果物の退避理由**を最上位の ``warnings`` へ拾い上げる。

    退避は run ディレクトリ単位 (= 入口 1 回で 1 行) なので理由は ``search.warnings`` /
    ``convergence.warnings`` に載る。最上位に無いと、単発経路の読み方 (``warnings`` を見る) を
    した ③ が「警告なし = 頼んだ場所にある」と読む。順序依存などの他の警告は拾わない
    (それは探索の所見であって、返した fit の成果物の話ではない)。全候補が失敗した error dict
    にも付ける (失敗した候補の成果物も同じ run に残る)。

    ⚠ 拾えるのは `gpxstore.fallback_warning` の形のまま入れ子に載った行だけ — 入れ子の警告に
    接頭辞を足して積み直す (確認の ``収束確認: …`` のような) 経路を退避の行に使わないこと。
    """
    lifted = [w for w in nested if is_fallback_warning(w)]
    payload["warnings"] = [*payload.get("warnings", []), *lifted]


def _with_extra_stages(inp: AnalysisInput, names: Sequence[str]) -> tuple[RecipeCandidate, ...]:
    """全候補のレシピ末尾に ``AnalysisInput.extra_stages`` を足した候補列を組む。"""
    from dataclasses import replace as _replace

    from ..autorietveld.search import build_candidates

    base = build_candidates(
        inp.histograms, inp.phases, background_coeffs=inp.background_coeffs, names=names
    )
    return tuple(_replace(c, stages=(*c.stages, *inp.extra_stages)) for c in base)


def _search_names(search: "bool | Sequence[str]") -> tuple[str, ...]:
    """``search`` 引数を候補名の列へ正規化する。

    ``True`` は**実測で選んだ既定集合** `DEFAULT_CANDIDATES` (``CANDIDATE_NAMES`` 全部では
    ない — 測定で支配された ``serious`` を含まない)、名前の列は ``CANDIDATE_NAMES`` の
    **部分集合**を意味する。名前を 1 つだけ渡す使い方
    (``["serious"]``) は「そのレシピ 1 本で回す」に等しく、**探索で勝ったレシピを次の反復でも
    使い続ける唯一の JSON 経路**である (② には既定レシピを丸ごと差し替える引数が無い)。

    **空列 (``[]``/``""``) は ``ValueError``** (レビュー LOW-5): 空は「探索しない」ではなく
    「探索したい候補が 1 つも残らなかった」であり、両者を同一視すると**候補名をフィルタして空に
    なった呼び手が黙って別経路 (探索なし) を踏む** — 返り値から ``search`` キーが消えるだけで、
    ③ には「探索したが全滅した」との区別が付かない。PR #129 で塞いだ ``instrument.recipe: []``
    のサイレント失敗と同型なので、同じ規律 (② は error dict へ縮退) を適用する。
    明示的に探索しないときは ``search`` を省略するか ``false``/``null`` を渡す。
    """
    if search is True:
        # ★``true`` は**実測で選んだ既定集合**を回す。`CANDIDATE_NAMES` は「選べる名前」の
        #   集合であり、測定で支配された候補 (後方互換のために残してある `serious` 2 周) を
        #   含む — それを既定で回すと ③ は毎回 1.4 倍の時間を払って何も得ない。
        return DEFAULT_CANDIDATES
    if isinstance(search, str):  # "serious" のような単一名を親切に受ける
        if not search:
            raise ValueError(
                "search が空文字です。探索しないなら search を省略 (または false) してください "
                f"(候補名: {list(CANDIDATE_NAMES)})"
            )
        return (search,)
    names = tuple(str(n) for n in search)
    if not names:
        raise ValueError(
            "search が空列です。空は「探索しない」ではなく「候補が 1 つも残らなかった」なので "
            "黙って探索なし経路へは落としません。探索しないなら search を省略 (または false)、"
            f"探索するなら候補名を 1 つ以上指定してください (候補名: {list(CANDIDATE_NAMES)})"
        )
    return names


@degrade_oserror
def auto_rietveld(
    histograms: Sequence[Mapping[str, object]],
    phases: Sequence[Mapping[str, object]],
    *,
    background_coeffs: int = 6,
    stages: Sequence[Mapping[str, object]] | None = None,
    max_cyc: int = 12,
    stability: Mapping[str, object] | None = None,
    search: "bool | Sequence[str] | None" = None,
    search_config: Mapping[str, object] | None = None,
    multistart: Mapping[str, object] | None = None,
    seed: int = 0,
    backend: str = "gsasii",
    seed_profile: bool | None = None,
    final_checks: bool | None = None,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
    template: Mapping[str, object] | None = None,
    initial_value_probe: Mapping[str, object] | None = None,
    runner: Runner | None = None,
    search_runner: SearchRunner | None = None,
    template_pass1_runner: "object | None" = None,
    multistart_runner: "object | None" = None,
    prober: "Callable[..., AutoRietveldResult] | None" = None,
) -> dict:
    """spec (JSON) を精密化エンジンで実行し段階別/最終メトリクスを構造化して返す (計器)。

    :param histograms: HistogramSpec.to_dict の列
    :param phases: PhaseSpec.to_dict の列
    :param background_coeffs: 初期背景係数数
    :param stages: **段階解放レシピの追加段階** (Issue #101)。``build_recipe`` が生成する既定
        レシピの末尾に追加される (``AnalysisInput.extra_stages`` と同じ意味論)。各要素は
        ``{"label": str, "flags": {GSAS 語彙}, "note": str (省略可)}``
        (語彙は ``autorietveld.recipe`` docstring 参照: ``profile_lorentzian``/``tof_profile``/
        ``size_strain``/``preferred_orientation``/``absorption`` 等)。不正なキー/型は
        ``{"error","error_type"}`` へ縮退する (黙って無視しない)。既定 None (追加段階なし・非回帰)。
    :param backend: 精密化エンジン。``"gsasii"`` (既定) / ``"topas"`` (M12, Bruker TOPAS)。
        **先に ``list_refinement_backends`` で可用性を確認すること**。未知の名前は
        ``{"error","error_type"}`` へ縮退する (綴り間違いを既定へ黙って落とすと、意図と違う
        エンジンで回った結果に気づけない)。**仮説やフレームを跨いで切り替えないこと** —
        Rwp/BIC の比較が成り立たなくなる。返り値の ``backend`` キーで出所を確認できる。
        **系列で固定する量 (#249, TOPAS 専用)**: ``histograms[]`` の ``background_peaks`` /
        ``fixed_zero_deg``・``phases[]`` の ``fixed_preferred_orientation`` / ``fixed_crystallite_size_nm``
        は TOPAS だけが実装する (GSAS は精密化の前に ``UnsupportedHistogramSpecError`` /
        ``InvalidPhaseSpecError``)。値を決める代表フレームの結果は返り値の ``hist_profile[i].Zero`` /
        ``preferred_orientation`` (相名 → ``"h<索引>"`` → ``{order, coefficients}``) /
        ``crystallite_size_nm`` (同じ配置, nm) — そのまま固定値へ渡せる形 (TOPAS だけが埋める)。
        **電池セルの層補正 (TOPAS 専用)**: ``histograms[]`` の ``cell_layers`` (`CellLayerStack.to_dict`
        形: ``layers`` [{name, thickness_mm, phases, areal_loading_mg_cm2 | packing_fraction | material |
        mu_cm, pore_fill, additives}] をビーム入射側から順に・``radius_mm`` (必須)・``incidence_deg``・
        ``entry_displacement_mm`` [透過は D8 (R = 280 mm・ω = 90°) で ±10 mm (R・ω で変わる; 式は設計 topas-cell-layer-corrections §5.1、外れるとエラーが箱を示す) / 反射 ±2 mm]・``refine_displacement``・``terms``)。
        **全相をどれか 1 つの層に置く**。
        既定レシピに ``cell_displacement`` 段 (入射面の変位 s₀) が入る。既知格子の集電体 1 相を
        ``refine_cell: false`` にして内部標準にすること (s₀ は全相共通の格子のずれと縮退する)。返り値の
        ``hist_cell_displacement_mm`` / ``hist_cell_layer_mu`` を系列の固定値に使う。雛形は skills/insitu。
    :param seed_profile: **``backend="topas"`` 専用**。装置ファイルの Caglioti 係数を TCHZ の
        初期値へ換算して渡す (TOPAS は装置ファイルのプロファイルを読まないため)。
        **放射光では効果が大きい** (実測 T4 32.74 → 20.13%)。CW 中性子・ラボ X 線では
        ほぼ変わらない (T2 garnet 5.557 → 5.557% / T1 10.454 → 10.452%)。
        **既定 null = バックエンドの既定に従う** — TOPAS は種付けあり (#221)。外したいときだけ
        ``false`` を渡す。``backend="gsasii"`` に ``true``/``false`` を渡すと黙って無視せず
        ``{"error","error_type"}`` を返す (GSAS は常に装置ファイルの U,V,W から始めるので
        種付けする/しないを選べない)。
        ⚠ **``specs`` ハンドルには載らない** (`AnalysisInput` の項目ではないため)。明示値
        (特に ``false``) で精密化した結果へ改訂を回すときは ``refine_with_revisions`` に
        **同じ値を渡すこと** — 渡し忘れると既定 (種付けあり) のフィットになり、Rwp の変化が
        改訂の効果に見えてしまう。
    :param final_checks: **``backend="topas"`` 専用**。段列の後に、偽極小の検査
        (ピーク形状を狭い値へ戻して解き直し、Rwp が下がれば採用) と、途中で戻した段の再試験を回し、
        到達可能な Rwp を測る (``final_checks.pawley``: 構造の代わりに反射ごとの自由な強度で
        合わせた値。``gap`` = 構造モデルの足りない分、``rwp`` = 形状・背景・雑音の分)。
        **既定 null = 回す** (tc.exe が 1 回以上増える)。``false`` で省く。結果は返り値の
        ``final_checks`` と ``stage_results`` の ``F1``/``F2`` の行。系列ツールでは回さない
        (フレームごとに段が増えないように)。``backend="gsasii"`` に渡すとエラー。
    :param max_cyc: 各段階の最大精密化サイクル (エンジンへ転送。既定 12 は非回帰)。
        ``runner`` を明示注入した場合はそちらの責務になり本引数は無視される。
    :param gpx_dir: **精密化成果物の保存先の根** (2026-08-20 規定「全解析で保存する」)。
        省略すると環境変数 ``TSUMUGIN_GPX_DIR`` → **観測データ隣接**
        ``<data_dir>/tsumugin_gpx/run-<日時>/`` の順で決まり、その run ディレクトリに
        ``manifest.jsonl`` (役割/相/Rwp の索引) と成果物が並ぶ。返り値の ``gpx_path``
        (GSAS) / ``project_path`` (TOPAS) が実際の保存先。
        **これが MEM 系ツール (`mem_density` / `mem_rietveld_iterate`) の入力の出所**
        — 以前は ② から gpx を作る経路が無く、③ は MEM を呼べなかった (§4.5 到達可能性)。
        ``search`` / ``multistart`` を渡した呼び出しでは**全候補 (``candidate_<名前>.gpx``)・
        全開始点 (``f<開始点番号 4 桁>_multistart.gpx``) が 1 つの run ディレクトリ**に並び、
        本引数も ``save_gpx`` もそれら全部に効く。``gpx_path`` は返した fit (探索なら採用候補・
        収束確認なら最良の開始点) を指し、各候補/各開始点のパスは
        ``search.candidates[].gpx_path`` / ``convergence.multistart.starts[].gpx_path`` に出る。
        保存先に書けず一時領域へ退避したときは返り値の ``warnings`` に
        ``成果物の保存先: <理由>`` の行が出る (退避が無ければ空リスト。探索/収束確認でも同じ行が
        最上位に出る — 元の在処は ``search.warnings`` / ``convergence.warnings``)。
        この行があったら ``gpx_path`` は一時領域の中である (頼んだ場所ではない)。
    :param save_gpx: 保存の opt-out (既定 True = 保存する)。フレーム数が多く容量が問題に
        なるときだけ False にする。⚠ **保存しなかった精密化は検算できない** — 段の無言
        no-op も、MEM も、再プロットも、精密化済みの成果物そのものを要求する。
        opt-out は**明示の ``false`` だけ** (``null`` は既定 = 保存、bool 以外は error dict)。
    :param stability: **安定性診断ゲート + 箱拘束** (stable-auto-rietveld)。
        診断 (WS-1): ``{"require_convergence": true, "max_shift_esd": 1.0, "extra_cycles": 1,
        "detect_noop_stages": true, "record_weak_vars": true, "report_undetermined": true,
        "record_correlations": true}``。
        収束判定 (未収束段を追加サイクル → 駄目なら revert) / no-op 段の警告 / 弱い変数
        (``esd >= |値|``) の観測と報告 / 高相関ペアの記録を opt-in で有効化する。
        **弱い変数の扱いはタイミングで分かれる** (REQ-SAR-103。軸は「凍結は判断、記録は観測」):
        ``record_weak_vars`` = 各段で ledger に記録するだけ (凍結しない) /
        ``report_undetermined`` = 最終収束後に残ったものを ``undetermined_parameters`` へ
        **所見として報告** /
        ``polish_frozen_undetermined`` = それを凍結して 1 回精密化し直す (opt-in。有効時
        ``final_rwp`` は**一部を凍結した fit** の値になり ``final_polish`` で判別できる) /
        ``rescue_freeze_on_failure`` = 段が収束しない/``SVD0>0`` のときだけ最弱を凍結して再試行 /
        ``prune_weak_vars_each_stage`` = **旧挙動** (受理された段のたびに永続凍結)。母数が
        不可逆に痩せる (実測 ``n_params`` が S2 で 7→4) ため既定 OFF の逃げ道。
        拘束 (WS-2): ``{"bound_cell": 0.05, "bound_displacement": 5000.0,
        "bound_size_strain": true, "enable_restraints": true}``。**装置・幾何パラメータだけ**に
        箱拘束 (格子 ±X% / 試料変位 µm / Size・Mustrain の正値性) を張り、境界に到達したら
        所見にする (握り潰さない)。⚠ **占有率・Uiso・座標には箱を張らない** — 異常値はモデル
        誤りの診断信号であり、握り潰すと NaCuHCF model5/model6 のような判別ができなくなる
        (そのためのキーは存在しない)。``enable_restraints`` は登録済み restraint
        (``bond_restraints``/``chem_comp_restraints``) を χ² に入れる (既定 OFF — GSAS-II は
        headless では penalty を目的関数から外すため、有効にしない限り拘束は効かない)。
        ⚠ **``report_undetermined`` との併用が必須**で、単独指定は error dict になる
        (拘束は実質的に母数を増やすので、何が決まらなかったかを見ないまま回させない)。
        有効時、``final_rwp`` / ``stages[*].rwp`` は **penalty を除いたデータ項のみの Rwp**
        (段の受理/revert もこの値で判定する — 拘束は「引く力」であって適合の悪化ではない)。
        penalty 込みの GSAS 生値は ``final_rwp_penalized`` / ``stages[*].rwp_penalized``、
        penalty の絶対量は ``final_restraint_penalty`` に別キーで出る (拘束なしなら ``null``)。
        ⚠ **これら 3 つは「採用状態」(段が revert されたなら revert 後) の値**で揃えてある。
        拘束が**捨てられた試行の中で**どう振る舞ったか (誤ったターゲットなら段は正しく
        revert されるので、そこにしか痕跡が残らない) は ledger
        ``m7_stage_restraint_split`` の ``trial_*`` を見ること — ② の戻り値には**載せない**
        (出版される fit を説明する数字と混ぜないため)。
        判定結果は返り値の ``undetermined_parameters`` / ``undetermined_exempt`` /
        ``frozen_parameters`` / ``final_polish`` と、ledger (``m7_stage_unconverged``/
        ``m7_stage_noop``/``m7_stage_weak_vars``/``m7_stage_rescue``/``m7_stage_prune``/
        ``m7_undetermined``/``m7_final_polish``/``m7_stage_correlation``/``m7_box_bounds``/
        ``m7_stage_bound_hit``) と ``stages[*].note``
        (``unconverged``/``noop``/``rescue_frozen=N``/``pruned=N``/``bound_hits=N``) に出る。
        **未知キーは error dict へ縮退**する (黙って無視しない)。
        既定 None = 現行と同一挙動 (共分散も Controls も触らない)。``runner`` 注入時は無視される。
    :param search: **レシピ探索** (REQ-SAR-500)。``true`` で**実測で選んだ既定集合**
        (``["default", "sizestrain_last", "polish", "serious1", "adaptive"]`` =
        `DEFAULT_CANDIDATES`。``CANDIDATE_NAMES`` 全部ではない — 測定で支配された
        ``serious`` は既定から外し、名指しでのみ選べる)、名前の列で ``CANDIDATE_NAMES`` の
        部分集合を実行し、**「収束したものの中で最良」**を採る。単一レシピは全データで勝てない
        (実測 2026-07-30: T1・CaTeO3 は ``polish`` / T2 は ``serious1`` / T3 は
        ``sizestrain_last`` が勝つ) ので、本気の単一フレーム解析では探索を既定の一手に
        する。返り値に ``search`` (候補ごとの Rwp/収束/tier/採否と警告) が
        付き、``final_rwp`` 以下は**採用候補の結果**になる。``specs`` も採用候補の入力を返すので
        持ち回れば同じ土俵で継続できる。⚠ **operando (`sequential_rietveld`) では使わない**
        — フレーム数 × 候補数の積は時間予算に収まらない (REQ-SAR-502)。既定 None (探索なし・
        現行と同一)。``false``/``null`` は明示的に「探索しない」。**空列 ``[]`` は error dict**
        (「探索しない」ではなく「候補が 1 つも残らなかった」なので黙って別経路へ落とさない)。
    :param search_config: 探索の判定閾値 ``{"rwp_tie_eps": 0.1, "disagreement_rwp_eps": 0.5,
        "cell_rel_tol": 0.001, "fraction_abs_tol": 0.02, "require_convergence": true}``。
        ``rwp_tie_eps`` 以内の同点は **BIC** で裁定し (母数の違う候補を Rwp だけで比べない)、
        ``disagreement_rwp_eps`` 以内で答えが割れたら**順序依存の警告**を出す (REQ-SAR-501)。
        未知キーは error dict へ縮退する。既定 None (既定値)。
    :param multistart: **収束確認** (規定の標準経路)。``{"n_starts": 5, "lattice_frac": 0.007,
        "coord_jitter_ang": 0.05, "jitter_seed": 0, "jobs": 5}``。渡すと手順最適化 (Phase A) の
        あと、採用手順を固定したまま初期値を振って (Phase B) **何が収束し何が初期値依存か**を
        返す。返り値の ``convergence.structure_is_corroborated`` が解の採用可否、
        ``convergence.undetermined_by_initial_values`` が**出版してはならない値**である。
        引数はすべてスカラなので他ツールの出力を要しない (§4.5 到達可能性)
    :param template: **テンプレートの入力宣言** (fit-then-judge 1B)。``search`` に ``"template"`` を
        含めたときだけ意味を持つ (含めずに渡したら error dict)。``{"instrument_calibrated": bool,
        "internal_standard": 相名, "target_phase": 相名, "zero_calibrated": bool}`` (すべて省略可 =
        宣言なし)。宣言は fit の設定を変えるが**判断要求を閉じない** (例: 対象相を宣言しても強度が
        僅差なら ``target_phase_ambiguous`` が出る)。テンプレートは**範囲外 (中性子・TOF・joint・
        TOPAS) では呼び出し全体が error dict** (``error_type: "TemplateScopeError"``)。
        テンプレート候補が採用されると返り値に ``template_version``・``template_derivation``
        (pass 1 が何を見てどう決めたか) が付き、``specs.phases`` は**テンプレートがコンパイルした
        相の指定** (目印 ``template_version`` 付き — `refine_with_revisions` や再度の
        `auto_rietveld` には渡せない。改訂するなら元の phases で回し直す)
    :param initial_value_probe: **初期値プローブ** (fit-then-judge 1B)。``{"cell_frac": 0.001,
        "coord_jitter_ang": 0.05, "seed": 0, "max_cyc": 12}`` (``{}`` で既定値。``coord_jitter_ang`` は
        一致の許容幅 0.02 Å より大きくないと座標の証人にならないので、0 < 値 ≤ 0.02 は error dict)。返した fit の
        保存済み gpx から ±δ の 2 開始点で精密化し直し、両方で kσ 以内に戻った値に
        ``locally_stable`` の証人を付ける (割れたら ``initial_value_dependent``)。結果は返り値の
        ``initial_value_probe``。gpx を保存しない呼び出し (``save_gpx: false``) では回さず
        ``initial_value_probe.reason`` に理由。既定 None (回さない)
    :param seed: 既定 GSAS runner 用乱数種
    :param runner: 注入 runner (None なら GSAS 駆動)。テスト用の内部シーム
    :param search_runner: 探索用の候補ランナー注入 (テスト用の内部シーム)。``search`` 指定時に
        ``runner`` ではなくこちらが使われる — 候補はレシピもレンジも変えるため
        ``AnalysisInput`` では表現できない
    :param template_pass1_runner: テンプレートの pass 1 の注入 (テスト用の内部シーム)
    :param multistart_runner: 収束確認 (Phase B) の注入 (テスト用の内部シーム)
    :param prober: 初期値プローブの注入 (テスト用の内部シーム)
    """
    try:
        # 【保存指定の型を先に検査】: 型違いは黙って別の意味になる (`_gpx_spec` 参照)。
        gpx_dir, save_gpx = gpx_args(gpx_dir, save_gpx)
        inp = _build_input(histograms, phases, background_coeffs, stages)
        opts = StabilityOptions.from_dict(stability)
        probe = _probe_request(initial_value_probe, prober)
        template_decl = None
        if template is not None:
            from ..template.declarations import TemplateDeclarations

            template_decl = TemplateDeclarations.from_dict(template)
            requested = (
                () if search in (None, False) else
                (DEFAULT_CANDIDATES if search is True else _search_names(search))
            )
            if "template" not in requested:
                raise ValueError(
                    "template (宣言) は search に 'template' を含めたときだけ意味を持ちます "
                    "— 黙って無視しません"
                )
        # 【探索経路は backend を運べない】: `_run_search`/`_run_convergence` は候補ごとに
        #   GSAS 駆動 runner を組むため、ここで backend を黙って落とすと**頼んだのと違う
        #   エンジンで回った結果**が `backend` キーだけ正しく見えてしまう。明示的に断る。
        # 【比較は正規化を通す】: 解決系が `(name or DEFAULT).strip().lower()` している以上、
        #   ここで生文字列比較すると `None` (JSON の null) や "GSASII" が既定でないと判定され、
        #   既定のまま探索したいだけの呼び出しが誤って拒否される。
        searching = search not in (None, False) or multistart is not None
        if normalize_backend(backend) != DEFAULT_BACKEND and searching:
            return {
                "error": (
                    f"backend={backend!r} と search/multistart の併用は未対応です "
                    f"(レシピ探索・収束確認は現状 GSAS-II 経路のみ)。どちらか一方にしてください。"
                ),
                "error_type": "UnsupportedBackendCombination",
            }
        # 【探索経路は seed_profile も運べない】: 探索は候補ごとに runner を組むので、ここで
        #   黙って落とすと**種付けなしで探索した結果**が返る。単独経路では同じ引数が
        #   ValueError になるのに探索経路だけ沈黙する、という非対称を作らない。
        if final_checks and searching:
            return {
                "error": (
                    "final_checks と search/multistart の併用は未対応です (探索は GSAS-II 経路で回り、"
                    "偽極小は multistart 自身が確かめます)。どちらか一方にしてください。"
                ),
                "error_type": "UnsupportedBackendCombination",
            }
        if seed_profile and searching:
            return {
                "error": (
                    "seed_profile と search/multistart の併用は未対応です "
                    "(探索は候補ごとに runner を組むため種付けを運べません)。"
                    "どちらか一方にしてください。"
                ),
                "error_type": "UnsupportedBackendCombination",
            }
        # 【`if search:` にしない】: 空列 `[]` は falsy なので**黙って探索なし経路**へ落ちる。
        #   「探索しない」(None/false) と「候補が空」(=[]) を区別し、後者は _search_names が
        #   ValueError → error dict へ縮退させる (LOW-5)。
        if multistart is not None:
            # 【収束確認は探索を含む】: 規定の標準経路は「手順最適化 → 収束確認」なので、
            #   `multistart` を渡したら Phase A も回す (`search` 未指定なら既定候補集合)。
            #   分けて渡させると「探索せずに収束確認」= 決めていない手順を確認する、という
            #   意味を成さない呼び方が可能になる。
            names = _search_names(search) if search not in (None, False) else DEFAULT_CANDIDATES
            return _run_convergence(
                inp, names, search_config, multistart, max_cyc, opts, search_runner,
                gpx_dir=gpx_dir, save_gpx=save_gpx, template=template_decl,
                template_pass1_runner=template_pass1_runner, probe=probe,
                multistart_runner=multistart_runner,
            )
        if search is not None and search is not False:
            return _run_search(
                inp, _search_names(search), search_config, max_cyc, opts, search_runner,
                gpx_dir=gpx_dir, save_gpx=save_gpx, template=template_decl,
                template_pass1_runner=template_pass1_runner, probe=probe,
            )
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        return {"error": str(exc), "error_type": type(exc).__name__}
    try:
        run = runner or _default_gsas_runner(
            seed, max_cyc=max_cyc, stability=opts, backend=backend,
            seed_profile=seed_profile, gpx_dir=gpx_dir, save_gpx=save_gpx,
            final_checks=final_checks,
        )
    except (TsumuginError, ValueError) as exc:
        # 未知バックエンド名 / エンジン未導入 / バックエンド専用引数の誤用。
        # **② は例外を送出しない** (③ は LLM なので例外は回復不能なハード失敗になる)。
        return {"error": str(exc), "error_type": type(exc).__name__}
    return _run_degrading_domain_errors(run, inp, probe)


def _specs_of_result(result: Mapping[str, object]) -> Mapping[str, object]:
    """結果の ``specs`` ハンドル (それを出した入力)。無ければ空。"""
    specs = result.get("specs")
    return specs if isinstance(specs, Mapping) else {}


def _phases_of_result(result: Mapping[str, object]) -> "tuple[tuple[PhaseSpec, ...] | None, str]":
    """結果の ``specs`` から相の指定を読む → ``(相, 読めない理由)``。"""
    raw = _specs_of_result(result).get("phases")
    if not raw:
        return None, "結果に specs.phases がありません"
    try:
        return tuple(PhaseSpec.from_dict(p) for p in raw), ""  # type: ignore[attr-defined]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return None, f"specs.phases を読めません ({type(exc).__name__}: {exc})"


def _is_reflection(histogram: object) -> bool:
    """反射光学系か。円筒の吸収補正が効かない (GSAS は読まず、TOPAS は断る)。"""
    return (
        isinstance(histogram, Mapping)
        and histogram.get("geometry") == Geometry.BRAGG_BRENTANO.value
    )


def _absorption_release_blocked(result: Mapping[str, object]) -> str:
    """吸収の解放を提案できない理由 (提案できるなら空)。"""
    specs = _specs_of_result(result)
    histograms, stages = specs.get("histograms"), specs.get("stages")
    if isinstance(histograms, (list, tuple)) and any(map(_is_reflection, histograms)):
        return "反射光学系のヒストグラムが混ざる"
    if isinstance(stages, (list, tuple)) and any(
        isinstance(s, Mapping)
        and isinstance(s.get("flags"), Mapping)
        and "absorption" in s["flags"]
        for s in stages
    ):
        return "この結果は既に吸収を解放している (specs.stages)"
    return ""


def _declared_absorption(result: Mapping[str, object]) -> tuple[float, ...]:
    """``specs`` に書いてある吸収 (利用者が入れた物理値)。「この値で固定」の候補になる。

    精密化した吸収は結果に出ないので復元できない。負値・読めない値は候補にしない (0)。
    """
    histograms = _specs_of_result(result).get("histograms")
    if not isinstance(histograms, (list, tuple)):
        return ()
    values = [h.get("absorption") if isinstance(h, Mapping) else None for h in histograms]
    return tuple(
        float(v) if isinstance(v, (int, float)) and 0.0 < v < float("inf") else 0.0
        for v in values
    )


def _defaults_from_specs(
    specs: Mapping[str, object], feature: Mapping[str, object]
) -> dict[str, object]:
    """残差シグネチャが省略した値のうち、``specs`` から分かるもの。"""
    out: dict[str, object] = {}
    if specs.get("background_coeffs") is not None:
        out["n_background_coeffs"] = specs["background_coeffs"]
    histograms = specs.get("histograms")
    if isinstance(histograms, (list, tuple)):
        index = read_hist_id(feature["hist_id"], "hist_id")
        spec = histograms[index] if index < len(histograms) else None
        if isinstance(spec, Mapping) and spec.get("radiation") is not None:
            radiation = Radiation(spec["radiation"])
            out["radiation_is_tof"] = radiation.is_tof
            out["radiation_is_neutron"] = radiation.is_neutron
    return out


def _features_with_specs(
    result: Mapping[str, object], features: Sequence[Mapping[str, object]]
) -> "tuple[tuple[ResidualFeatures, ...], list[str]]":
    """features を読み、結果の ``specs`` と突き合わせる → ``(features, 使えなかった入力)``。

    :raises ValueError: 無いヒストグラムを指すとき (適用できない提案を作らない)
    """
    specs = _specs_of_result(result)
    # 省略した値は実際の入力で補う — 背景項数を既定の 6 にすると 12 項の解に「6→9 へ増項」と言い、
    # 線種を X 線にすると中性子では効かない X 線専用の段を安全手として返す。
    features = [{**_defaults_from_specs(specs, f), **f} for f in features]
    feats = list(features_from_dicts(features))
    warnings: list[str] = []
    unknown = unknown_feature_keys(features)
    if unknown:
        warnings.append(f"features の知らないキーを使っていません: {list(unknown)}")
    histograms = specs.get("histograms")
    if not isinstance(histograms, (list, tuple)):
        return tuple(feats), warnings
    for i, f in enumerate(feats):
        if f.hist_id >= len(histograms):
            raise ValueError(
                f"features の hist_id={f.hist_id} が範囲外です (ヒストグラムは {len(histograms)} 本)"
            )
        if f.absorption_uncertain and _is_reflection(histograms[f.hist_id]):
            feats[i] = replace(f, absorption_uncertain=False)
            warnings.append(
                f"hist{f.hist_id}: 反射光学系には円筒の吸収補正が効かないので、"
                "absorption_uncertain への提案はしていません"
            )
    return tuple(feats), warnings


def _ignored_restrict_labels(action: RestrictUiso, inp: AnalysisInput) -> list[str]:
    """限定の labels のうち、対象のどの相でも解放されないもの (綴り違いか、元から固定)。

    解放集合を明示していない相 (全原子) に無いラベルはここでは分からない — エンジンが検査する。
    """
    kept = {
        lab for p in inp.phases if action.phase in (None, p.phase_name) for lab in action.kept_in(p)
    }
    return [lab for lab in action.labels if lab not in kept]


def _check_absorption_geometry(action: SetAbsorption, inp: AnalysisInput) -> None:
    """吸収の手が反射光学系に掛かるなら断る。解放段は全ヒストグラム共通なので全部を見る。

    :raises ValueError: 効かない (GSAS は値を読まず、TOPAS は段を断る)
    """
    if action.refine:
        touched = range(len(inp.histograms))
    elif action.value != 0.0:
        touched = range(action.hist_id, action.hist_id + 1)
    else:
        return
    bad = [i for i in touched if inp.histograms[i].geometry is Geometry.BRAGG_BRENTANO]
    if bad:
        raise ValueError(
            f"SetAbsorption: ヒストグラム {bad} は反射光学系で、円筒の吸収補正は効きません "
            "(GSAS は値を読まず、TOPAS は段を断る。解放段は全ヒストグラムに掛かる)"
        )


def _unanswered_divergence(
    f: ResidualFeatures, proposals: "Sequence[ActionProposal]"
) -> "list[str]":
    """Uiso 発散の指定のうち、どの限定の提案にも入らなかった原子。"""
    answered = {
        (str(p.evidence["phase"]), lab)
        for p in proposals
        if p.evidence.get("signal") == "uiso_diverged" and p.evidence["hist_id"] == f.hist_id
        for lab in p.evidence["diverged"]  # type: ignore[attr-defined]
    }
    if f.diverged_uiso_atoms:
        return [f"{ph}/{lab}" for ph, lab in f.diverged_uiso_atoms if (ph, lab) not in answered]
    return [lab for lab in f.diverged_uiso_labels if lab not in {x for _, x in answered}]


def propose_next_actions(
    result: Mapping[str, object], features: Sequence[Mapping[str, object]]
) -> dict:
    """直前結果 + 残差シグネチャから次手候補を返す (計器・提案のみ)。

    :param result: auto_rietveld / refine_with_revisions の出力。**``specs`` ごと渡す** —
        Uiso の解放の限定 (`RestrictUiso`) は相の指定 (凍結など) の内側に組むので、
        ``specs.phases`` が無いと提案できない (そのときは ``warnings`` に出る)
    :param features: `ResidualFeatures` と同じキーの dict 列 (③ or 別ツールが供給)。
        ``hist_id`` だけ必須。``n_background_coeffs`` は省略すると ``specs`` の値。
        知らないキーは使わず ``warnings`` に出す

    返り値は ``{"proposals": [...]}``。使えなかった入力があれば ``warnings``、JSON へ写せなかった
    提案があれば ``failed_proposals`` が加わる。
    ``result`` / ``features`` の形が壊れていれば ``{"error", "error_type"}`` を返す。
    """
    try:
        reconstructed = replace(
            _result_from_dict(result), hist_absorption=_declared_absorption(result)
        )
        feats, warnings = _features_with_specs(result, features)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return {"error": str(exc), "error_type": type(exc).__name__}
    diverged = [f for f in feats if f.diverged_uiso_labels]
    # 相の指定を読むのは要るときだけ — 読めない specs が無関係な提案を巻き添えにしない。
    phases, why = _phases_of_result(result) if diverged else (None, "")
    proposals = _propose(reconstructed, feats, phases=phases)
    blocked = _absorption_release_blocked(result)
    if blocked:
        usable = tuple(
            p for p in proposals if not (isinstance(p.action, SetAbsorption) and p.action.refine)
        )
        if len(usable) < len(proposals):
            warnings.append(
                f"吸収の解放 (全ヒストグラム共通の段) は提案していません — {blocked}"
            )
        proposals = usable
    for f in diverged:
        rest = _unanswered_divergence(f, proposals)
        if rest:
            reason = why or (
                "specs の相で解放されていないか、相名・ラベルが specs / 結果の atom_uiso に"
                "見つかりません"
            )
            warnings.append(
                f"hist{f.hist_id}: Uiso の発散 {rest} に対する解放の限定を提案していません — {reason}"
            )
    payload = proposals_payload(proposals)
    if warnings:
        payload["warnings"] = warnings
    return payload


@degrade_oserror
def refine_with_revisions(
    histograms: Sequence[Mapping[str, object]],
    phases: Sequence[Mapping[str, object]],
    actions: Sequence[Mapping[str, object]],
    *,
    background_coeffs: int = 6,
    stages: Sequence[Mapping[str, object]] | None = None,
    max_cyc: int = 12,
    stability: Mapping[str, object] | None = None,
    seed: int = 0,
    backend: str = "gsasii",
    seed_profile: bool | None = None,
    final_checks: bool | None = None,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
    runner: Runner | None = None,
) -> dict:
    """③ が決めた AnalysisAction[] を spec に適用して再実行する (アクチュエータ)。

    ⚠ ``seed_profile`` は ``auto_rietveld`` と**同じ意味** (既定 null = バックエンドの既定;
    TOPAS は種付けあり, #221) で、``specs`` ハンドルには載らない (`AnalysisInput` の項目では
    ないため)。``auto_rietveld`` に明示値 (特に ``false``) を渡して得た結果へ改訂を掛けるときは
    **ここでも同じ値を渡すこと** — 渡し忘れると既定のフィットになり、Rwp の変化が改訂の
    効果に見えてしまう。

    SafeAction (背景/パラメータ) も ModelAction (リミット/相追加/構造改訂) も適用できる。
    採否の判断は ③ が済ませた前提 (このツールは適用+再実行のみ)。

    :param stages: `auto_rietveld` と同じ意味論の追加段階 spec (Issue #101)。``ReleaseParams``
        action が足す段階 (`AnalysisAction.apply` 経由) と共存する。合成順は
        **``stages`` が先 (既定レシピ直後) → action 由来の段階が末尾**
        (`_build_input` が stages を extra_stages に置いた後、actions ループが apply で末尾に足す)。
        不正な段階 spec は error dict へ縮退する。
    :param max_cyc: `auto_rietveld` と同じ (既定 GSAS runner への転送)。
    :param stability: `auto_rietveld` と同じ安定性診断ゲート + 箱拘束 spec (既定 None = 非回帰)。
        箱拘束 (``bound_cell``/``bound_displacement``/``bound_size_strain``) と restraint 有効化
        (``enable_restraints``, 要 ``report_undetermined``) も同じキーで到達できる。
    :param gpx_dir: `auto_rietveld` と同じ成果物の保存先の**根** (2026-08-20 規定「全解析で保存」)。
        **改訂 1 回 = 成果物 1 つ**。② の呼び出しは 1 回ごとに独立した ``run-<日時>/`` を作るので、
        同じ ``gpx_dir`` を渡し続けると**同じ根の下に改訂ごとの run ディレクトリが時刻順に並ぶ**
        (1 つの run ディレクトリにまとまるのは系列解析 `sequential_rietveld` の方)。
        どの改訂がどれかは各 run の ``manifest.jsonl`` (Rwp・相) と返り値の ``gpx_path`` で辿る。
        保存先に書けず一時領域へ退避したときは返り値の ``warnings`` に
        ``成果物の保存先: <理由>`` の行が出る (`auto_rietveld` の単発経路と同じ)。
    :param save_gpx: 保存の opt-out (既定 True = 保存する)。
        opt-out は**明示の ``false`` だけ** (``null`` は既定 = 保存、bool 以外は error dict)。
    """
    try:
        # 【保存指定の型を先に検査】: 型違いは黙って別の意味になる (`_gpx_spec` 参照)。
        gpx_dir, save_gpx = gpx_args(gpx_dir, save_gpx)
        inp = _build_input(histograms, phases, background_coeffs, stages)
        notes: list[str] = []
        absorption_modes: set[bool] = set()
        for a in actions:
            if isinstance(a, Mapping) and a.get("type") == "ReleaseParams":
                # `ReleaseParams` の flags は段フラグそのもの — `stages` と同じ検証 (語彙・値) を
                #   通す。通さないと `freeze_others: ["zero"]` のような綴りが黙って Zero を凍らせる。
                stage_from_dict({"label": str(a.get("label", "release")),
                                 "flags": a.get("flags", {})})
            action = action_from_dict(a)
            if isinstance(action, RestrictUiso):
                ignored = _ignored_restrict_labels(action, inp)
                if ignored:
                    notes.append(
                        f"RestrictUiso の labels {ignored} は解放集合に無いので使っていません"
                    )
            if isinstance(action, ReleaseParams) and "absorption" in action.flags:
                absorption_modes.add(True)
            if isinstance(action, SetAbsorption):
                absorption_modes.add(action.refine)
            if len(absorption_modes) > 1:
                raise ValueError(
                    "吸収の解放 (SetAbsorption refine=true / ReleaseParams absorption) と固定 "
                    "(refine=false) は 1 回に混ぜられません — 解放段は全ヒストグラム共通なので、"
                    "後の手が前の手を打ち消します"
                )
            if isinstance(action, SetAbsorption):
                if (
                    not action.refine
                    and len(inp.histograms) > 1
                    and releases_absorption(inp.extra_stages)
                ):
                    notes.append(
                        f"SetAbsorption(hist_id={action.hist_id}) の固定で吸収の解放段を外しました — "
                        "段は全ヒストグラム共通なので、他のヒストグラムの吸収も精密化されません"
                    )
            inp = action.apply(inp)
            if isinstance(action, SetAbsorption):
                _check_absorption_geometry(action, inp)
        opts = StabilityOptions.from_dict(stability)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        return {"error": str(exc), "error_type": type(exc).__name__}
    try:
        run = runner or _default_gsas_runner(
            seed, max_cyc=max_cyc, stability=opts, backend=backend,
            seed_profile=seed_profile, gpx_dir=gpx_dir, save_gpx=save_gpx,
            final_checks=final_checks,
        )
    except (TsumuginError, ValueError) as exc:
        # 未知バックエンド名 / エンジン未導入 / バックエンド専用引数の誤用。
        return {"error": str(exc), "error_type": type(exc).__name__}
    payload = _run_degrading_domain_errors(run, inp)
    if notes and "error" not in payload:
        payload["warnings"] = [*(payload.get("warnings") or ()), *notes]
    return payload


# ===========================================================================
# データ前処理の提案 (REQ-SAR-401/402/403) — ① `autorietveld.autorange` の ② 露出
# ===========================================================================


def _explained_positions(
    phases: Sequence[Mapping[str, object]],
    wavelength: float | None,
    two_theta_range: "tuple[float, float]",
) -> "tuple[tuple[float, ...], str]":
    """相 spec (CIF) から「相が説明する反射位置」を立てる → ``(位置, 出所)``。

    ``propose_excluded_regions(explained_two_theta=)`` の**到達可能性**を作るための層である
    (§4.5: 各引数について「どの ② ツールの出力から来るのか」を言えること)。② に反射位置を返す
    ツールは無いので、③ が既に持っている **`PhaseSpec` (+ `refined_cells`)** から
    サーバ側で立てる — `identify_and_add_phase(known_phases=)` と同じ入力の形にしてある。

    **波長を知らない (`None`) なら立てない**: hkl→2θ は波長に直接効くため、λ=0.7996 の放射光を
    Cu Kα1 として扱うと 2θ が数度ずれ、「説明済み」判定が丸ごと誤る。推測するより
    「未確認」と答える方が安全である (③ には ``explained_source`` で見える)。

    :returns: ``(2θ 位置の昇順タプル, 出所)``。出所は ``"phases"`` / ``"none"`` (相未指定) /
        ``"unavailable"`` (pymatgen 不在 or CIF 読込失敗) / ``"wavelength_unknown"``
    """
    if not phases:
        return (), "none"
    if wavelength is None:
        return (), "wavelength_unknown"

    from ..insitu.phaseid import phasespec_to_reference
    from .insitu_tools import _parse_known_phases

    positions: list[float] = []
    converted = 0
    for spec, cell in _parse_known_phases(phases):
        ref = phasespec_to_reference(
            spec,
            refined_cell=cell,
            wavelength=float(wavelength),
            two_theta_range=two_theta_range,
        )
        if ref is None:  # pymatgen 不在 / CIF 読込失敗 → 安全側 (未確認) へ縮退
            continue
        converted += 1
        positions.extend(float(p.position) for p in ref.peaks)
    if converted == 0:
        return (), "unavailable"
    return tuple(sorted(positions)), "phases"


@degrade_oserror
def propose_data_preprocessing(
    path: str,
    *,
    data_format: str | None = None,
    excluded_regions: Sequence[Sequence[float]] | None = None,
    phases: Sequence[Mapping[str, object]] = (),
    wavelength: float | None = _CU_KA1,
    explained_two_theta: Sequence[float] | None = None,
    background_ladder: Sequence[int] | None = None,
    snr_min: float = 5.0,
    min_fraction_kept: float = 0.15,
    reason: str = "",
) -> dict:
    """観測ファイル → **データレンジ / 背景項数 / 除外領域候補**を提案する (計器・提案のみ)。

    ① `autorietveld.autorange` (REQ-SAR-401/402/403) の ② 露出。**人が手で決めていた前処理**を
    関数にしたもので、返り値は `auto_rietveld` / `sequential_rietveld` の入力へそのまま貼れる:

    | 返り値 | 貼り先 |
    |---|---|
    | ``two_theta_range.two_theta_limits`` | ``HistogramSpec.two_theta_limits`` / ``FrameSpec`` 同名 |
    | ``background_terms.recommended`` (or ``candidates``) | ``auto_rietveld(background_coeffs=)`` |
    | ``excluded_region_candidates.candidates[].{lower,upper}`` | ``HistogramSpec.excluded_regions`` |

    **⛔ 除外領域は自動適用しない** (P-SAR-3)。除外は解析の解釈を変える操作であり、未知相の
    ピークをアーチファクトとして消せば相同定を殺す。``requires_human_approval`` は常に true で、
    **本ツール自身も提案候補を自分のレンジ判定へ流し込まない** — 承認済みの区間だけを
    ``excluded_regions`` 引数で明示的に渡すこと (提案を内部で自己適用したら「提案のみ」が嘘になる)。

    `assess_data_quality` との違い: あちらは operando の**背景減算検出 + 上限 1 値**の助言
    (esd 非対応・切り詰めガードなし)。本ツールは **下限/上限の組**を返し esd を noise 推定に使い、
    切り詰め量にガードを掛ける。契約が違うので統合していない (同じ信号終端域を指すことは
    ``test_range_upper_is_consistent_with_dataquality_single_limit`` が縛っている)。

    :param path: 観測データファイルパス (``HistogramSpec.data_path`` と同じもの)
    :param data_format: 形式名。語彙は `assess_data_quality` / ``reference.io.load_pattern`` と共通
        ("XY"/"XYE"/"XRDML"/"FXYE"/"GSAS"/"INT"/"IGOR"/"BRML"; BRML は 1 フレームのみ)。None は "XY"。
        esd を持つ形式 (全行 3 列の "XY"/"XYE"・"FXYE"・"IGOR") は esd を noise 推定に使う
        (GSAS 形式の TOF FXYE は GSAS-II と同じくビン幅で割った密度と σ になる)
    :param excluded_regions: **既に承認済み**の除外区間 ``[lo, hi]`` の列。上限判定から外す
        (寄生ピークを混ぜると上限がそこまで押し出される)
    :param phases: 相 spec の列 (``PhaseSpec.to_dict()`` + 任意の ``refined_cell`` [a,b,c,α,β,γ])。
        除外候補の「どの相でも説明できない」判定に使う反射位置を CIF から立てる。
        ``auto_rietveld`` に渡した ``phases`` と ``refined_cells`` をそのまま貼れる。
        **渡さないと偽陽性が増える** (``note`` に警告が出る)
    :param wavelength: 反射位置生成の線源波長 (Å)。既定 Cu Kα1。**放射光/中性子では実波長を必ず
        渡す**。判らないときは ``None`` — 推測せず反射位置生成を止める (``explained_source``)
    :param explained_two_theta: 反射位置を**既に手元に持つ**呼び手のための明示入力
        (``phases`` より優先)。算出元は問わない
    :param background_ladder: 背景項数の梯子 (既定 ``[6, 12, 18, 24, 36]``)
    :param snr_min: レンジ判定の窓内 S/N 閾値
    :param min_fraction_kept: 残さなければならない点数比の下限 (これを割る提案は中心を保って広げる)
    :returns: ``two_theta_range`` / ``background_terms`` / ``excluded_region_candidates`` /
        ``explained_source`` / ``reason``。読み込み失敗・引数不正は ``{"error", "error_type"}``
    """
    from dataclasses import asdict

    from ..autorietveld.autorange import (
        propose_excluded_regions,
        suggest_background_terms,
        suggest_two_theta_range,
    )
    from .operando_diag_tools import _load_pattern_with_esd, _parse_excluded_regions

    try:
        regions = _parse_excluded_regions(excluded_regions)
        x, y, esd = _load_pattern_with_esd(path, data_format)
        if x.size == 0:
            raise ValueError(
                f"観測データが空です: {path!r}。空パターンを「切り詰め不要」とは答えません。"
            )
        tt_range = (float(x.min()), float(x.max()))
        explained: "tuple[float, ...] | None" = None
        if explained_two_theta is not None:
            explicit = tuple(float(v) for v in explained_two_theta)
            # 【空を「供給された」と扱わない】: 空列で判定できることは何も無いのに、
            #   `propose_excluded_regions` は supplied=True と読んで note の警告を落とす。
            #   ③ は「未説明を確認済み」と誤読するので、空は未供給へ正規化する。
            explained, source = (explicit, "explicit") if explicit else (None, "none")
        else:
            found, source = _explained_positions(phases, wavelength, tt_range)
            if source == "phases":
                explained = found
        ladder = (
            tuple(int(v) for v in background_ladder)
            if background_ladder is not None
            else (6, 12, 18, 24, 36)
        )
        rng = suggest_two_theta_range(
            x, y, esd,
            snr_min=snr_min,
            min_fraction_kept=min_fraction_kept,
            excluded_regions=regions,
        )
        bg = suggest_background_terms(x, y, ladder=ladder)
        excl = propose_excluded_regions(x, y, explained_two_theta=explained)
    # OSError は**捕まえない** — `@degrade_oserror` が実クラス名 (FileNotFoundError 等) を
    # error_type に入れて縮退させるので、③ は「入力ファイルが無い」と「別の失敗」を区別できる。
    except (ValueError, TypeError, IndexError, KeyError, AttributeError) as exc:
        return {"error": str(exc), "error_type": type(exc).__name__}

    range_out = {k: finite_or_none(v) if isinstance(v, float) else v
                 for k, v in asdict(rng).items()}
    range_out["two_theta_limits"] = [finite_or_none(rng.lower), finite_or_none(rng.upper)]
    return {
        "two_theta_range": range_out,
        "background_terms": {
            "candidates": list(bg.candidates),
            "recommended": bg.recommended,
            "n_inflections": bg.n_inflections,
            "noise_level": finite_or_none(bg.noise_level),
            "misfits": [[t, finite_or_none(r)] for t, r in bg.misfits],
            "reason": bg.reason,
        },
        "excluded_region_candidates": {
            "candidates": [
                {
                    "center": finite_or_none(c.center),
                    "lower": finite_or_none(c.lower),
                    "upper": finite_or_none(c.upper),
                    "height": finite_or_none(c.height),
                    "snr": finite_or_none(c.snr),
                    "fwhm": finite_or_none(c.fwhm),
                    "sharpness": finite_or_none(c.sharpness),
                    "nearest_explained": finite_or_none(c.nearest_explained)
                    if c.nearest_explained is not None
                    else None,
                    "reason": c.reason,
                }
                for c in excl.candidates
            ],
            "requires_human_approval": excl.requires_human_approval,
            "note": excl.note,
            "n_peaks_examined": excl.n_peaks_examined,
            "median_fwhm": finite_or_none(excl.median_fwhm),
            "noise_level": finite_or_none(excl.noise_level),
        },
        "explained_source": source,
        "reason": reason,
    }


# 【ツールレジストリ断片】: tools.py の MCP_TOOLS へ合流する 5 ツール
#   (要素3 + REQ-SAR-40x + M12 `list_refinement_backends`)。
def list_refinement_backends() -> dict:
    """利用可能な精密化エンジンとその可用性を返す (計器・**副作用なし**)。

    ③ が「今この環境でどのエンジンを ``backend`` 引数に渡せるか」を問える唯一の窓口。
    ``auto_rietveld`` / ``refine_with_revisions`` / ``discriminate`` に ``backend`` を渡す
    **前に**呼ぶこと。
    operando 経路 (``sequential_rietveld`` / ``anchored_sequential`` / ``repair_frames``) は
    引数 ``backend`` を**持たず**、``instrument`` spec の ``"backend"`` キーで選ぶ (#249)。
    吸収層 ``absorber_layers`` は GSAS-II 専用 (TOPAS では error)。FR-318 の ``charge_constraint`` は
    両エンジンで効く (TOPAS の lock_fractions は scale × 胞体積で単位胞の数の比を張る)。
    ヒストグラムの ``absorption`` (0 以外の初期値) / ``profile_bounds`` / ``bank`` (2 以降) も TOPAS は
    読まないので、精密化の前に ``TopasInputError`` の error dict になる。``instrument_profile``
    (実測の装置分解能) は両エンジンで効く (CW のみ。TOF に与えると TOPAS は error)。

    返り値: ``{"backends": {"gsasii": {"available": bool, "hint": str},
    "topas": {"available": bool, "tc_path": str|null, "home": str|null, "hint": str}},
    "default": "gsasii"}``

    ``available`` が false のエンジンを ``backend`` に指定すると、精密化ツール側が
    ``{"error","error_type"}`` を返す (例外は投げない)。
    """
    from ..autorietveld.backends import describe_backends

    try:
        return {"backends": describe_backends(), "default": DEFAULT_BACKEND}
    except Exception as exc:  # noqa: BLE001 — ② は例外を送出しない
        return {"error": str(exc), "error_type": type(exc).__name__}


def export_claims_csv(gpx_path: str, path: str) -> dict:
    """精密化済み gpx の出版状態を、値ごとに状態の列付きで CSV に書く (fit-then-judge 1A)。

    出版状態は**gpx の隣の sidecar (内容ハッシュ照合済み) から読む** — ③ が手で渡した ``claims`` は
    受けない (書き換えた ``gate``/``checks`` で「出版可」の行を作れてしまうため)。

    :param gpx_path: ``auto_rietveld`` / ``refine_with_revisions`` の出力の ``gpx_path`` そのもの
        (§4.5 到達可能性)。sidecar が無い・gpx の中身と一致しない (上書きされた) ときは error dict
        (= 出版状態が不明。``save_gpx=false`` で回した結果は gpx も sidecar も無いので出せない)
    :param path: 出力先の**絶対パス** (相対パスはサーバの作業ディレクトリに化けるので受けない)。
        既存ファイルは上書きしない (error dict)。置き場所の目安は ``claims_sidecar`` と同じ run ディレクトリ
    :returns: ``{"path", "n_rows", "n_publishable", "sidecar"}`` (``sidecar`` = 読んだ sidecar)。全行が ``publishable``・
        ``determinacy``・``provenance``・``scope``・``checks``・``gate`` の列を持つ — 出版不可の行も
        消さずに状態で示す
    """
    from pathlib import Path

    from ..claims.export import write_claims_csv
    from ..claims.model import Claim
    from ..claims.sidecar import find_claims_sidecar

    if not isinstance(gpx_path, str) or not gpx_path or not isinstance(path, str):
        return {
            "error": "gpx_path と path は文字列で指定してください (gpx_path は auto_rietveld の出力の"
                     "gpx_path そのもの)",
            "error_type": "ValueError",
        }
    if not Path(path).is_absolute():
        return {
            "error": f"出力先は絶対パスで指定してください: {path!r} (相対パスはサーバの作業"
                     "ディレクトリに解決され、意図しない場所に書かれます)",
            "error_type": "ValueError",
        }
    found = find_claims_sidecar(gpx_path)
    claims = found[1].get("claims") if found else None
    if not isinstance(claims, Mapping) or not claims:
        return {
            "error": f"{gpx_path!r} の出版状態 (sidecar) が見つからないか、gpx の中身と一致しません "
                     "(状態不明 — 出版できる値はありません)。結果の claims_sidecar / "
                     "claims_sidecar_reason を確かめてください",
            "error_type": "FileNotFoundError",
        }
    try:
        parsed = {str(k): Claim.from_dict(v) for k, v in claims.items()}
        out = write_claims_csv(parsed, path)
    except (OSError, TypeError, ValueError, KeyError) as exc:
        return {"error": str(exc), "error_type": type(exc).__name__}
    return {
        "path": str(out),
        "n_rows": len(parsed),
        "n_publishable": sum(1 for c in parsed.values() if c.publishable),
        # どの sidecar から作ったか — ③ が結果の claims_sidecar と突き合わせられる
        "sidecar": found[0] if found else "",
    }


RIETVELD_TOOLS: Mapping[str, object] = {
    "auto_rietveld": auto_rietveld,
    "export_claims_csv": export_claims_csv,
    "list_refinement_backends": list_refinement_backends,
    "propose_next_actions": propose_next_actions,
    "propose_data_preprocessing": propose_data_preprocessing,
    "refine_with_revisions": refine_with_revisions,
}
