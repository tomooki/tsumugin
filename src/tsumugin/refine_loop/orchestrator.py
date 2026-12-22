"""M8: 決定論オーケストレータ — run_refinement_loop (観測→規則判断→適用→再実行)。

各反復で `run_auto_rietveld` を実行し、`propose_next_actions` で次手候補を得て `AnalysisPolicy`
(既定 RuleBasedPolicy) に判断させる。SafeAction は適用して再実行し、**受理基準 (Rwp 改善 ∧
ValidityReport.passed 維持)** を満たさなければ棄却して可逆に記録する (過剰適合ガード, §4.4)。
ModelAction は適用せず `open_proposals` に申し送る (③/人間へ)。全反復を ledger に追記する。

runner / diagnose は注入可能 (既定は GSAS 駆動)。純テストは決定論スタブを注入する (§12)。
RuleBasedPolicy + 同一入力でループはビット同一 (NFR-102)、ledger は verify() True (NFR-105)。

信頼性: 🔵 architecture.md §3.3, §4.4。コア numpy-only (GSAS は runner 内で遅延 import)。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

from tsumugin.autorietveld import AutoRietveldResult, HistogramSpec, PhaseSpec
from tsumugin.gpxstore import fallback_warning, gpx_context, group_context

from .action import AnalysisInput, Stop
from .diagnose_residual import diagnose_residual
from .diagnostics import ActionProposal, ResidualFeatures, propose_next_actions
from .policy import (
    AnalysisPolicy,
    AnalysisState,
    AnalysisStep,
    PolicyBudget,
    RuleBasedPolicy,
)

Runner = Callable[[AnalysisInput], AutoRietveldResult]
Diagnose = Callable[[AutoRietveldResult, AnalysisInput], Sequence[ResidualFeatures]]


@dataclass(frozen=True)
class RefinementLoopResult:
    """閉ループの結果。

    :param best: 最良の結果 = ベースライン or 受理された候補のうち最小 Rwp。受理候補は
        validity.passed が保証される (過剰適合ガード) が、**ベースラインが validity 不合格でも
        改善する safe 手が無ければ best はそのベースライン**になる。validity の修復は構造改訂等の
        ModelAction が要るため ``open_proposals`` として ③/人間に申し送られる (規則は担わない)。
    :param steps: 反復記録 (採用/棄却)
    :param open_proposals: 未適用の ModelAction 提案 (③/人間への申し送り)
    :param iterations: 実行反復数
    :param ledger: 追記された台帳 (None なら未使用)
    :param warnings: 呼び出し側への警告。成果物の run ディレクトリが一時領域へ退避したときの
        理由 (``成果物の保存先: …``) をここに載せる — 台帳は任意なので、台帳を渡さない
        呼び出しでも退避が消えないように (gpx-retention 設計 §5)
    """

    best: AutoRietveldResult
    steps: tuple[AnalysisStep, ...]
    open_proposals: tuple[ActionProposal, ...]
    iterations: int
    ledger: object | None = None
    warnings: tuple[str, ...] = ()


def _accept(prev: AutoRietveldResult, cand: AutoRietveldResult, eps: float) -> bool:
    """受理基準: Rwp 改善 ∧ validity 維持 (過剰適合ガード, §4.4)。"""
    if not cand.validity.passed:
        return False
    return cand.final_rwp < prev.final_rwp - eps


def run_refinement_loop(
    histograms: Sequence[HistogramSpec],
    phases: Sequence[PhaseSpec],
    *,
    policy: AnalysisPolicy | None = None,
    runner: Runner | None = None,
    diagnose: Diagnose | None = None,
    background_coeffs: int = 6,
    budget: PolicyBudget | None = None,
    ledger: object | None = None,
    accept_eps: float = 1e-6,
    seed: int = 0,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
) -> RefinementLoopResult:
    """観測→規則判断→適用→再実行の決定論ループを回す (§3.3)。

    :param histograms: 観測ヒストグラム仕様
    :param phases: 相仕様
    :param policy: 判断ポリシー (既定 RuleBasedPolicy)
    :param runner: (AnalysisInput)->結果。None なら GSAS 駆動 run_auto_rietveld
    :param diagnose: (結果, 入力)->残差シグネチャ。None なら結果ベースの粗診断
    :param background_coeffs: 初期背景係数数
    :param budget: 停止条件 (既定 PolicyBudget())
    :param ledger: 追記台帳 (None なら未使用)。成果物の run ディレクトリが一時領域へ退避したときは
        ``m7_gpx_fallback`` 行を足す (台帳が無くても `RefinementLoopResult.warnings` には載る)
    :param accept_eps: Rwp 改善判定の下限
    :param seed: GSAS runner 用の乱数種 (再現性)
    :param gpx_dir: 成果物の保存先の根 (2026-08-20 規定「全解析で保存する」)。**ループ 1 回で
        run ディレクトリ 1 つ**を共有し、反復ごとに ``f0000_iteration.gpx`` … が並ぶ
        (棄却された反復も残る — 「その手を採らなかった理由」は Rwp だけでは追えない)
    :param save_gpx: 保存の opt-out (既定 True = 保存する)
    """
    policy = policy or RuleBasedPolicy()
    budget = budget or PolicyBudget()
    if runner is None:
        runner = _default_gsas_runner(seed, gpx_dir=gpx_dir, save_gpx=save_gpx)
    # 【ループ 1 回 = run ディレクトリ 1 つ】: 反復ごとに別ディレクトリだと「何回目の手が
    #   どれか」を探せない。注入 runner でも文脈は張る (読まない runner は素通りする)。
    group, gpx_fallback = group_context(
        histograms[0].data_path if histograms else "", gpx_dir=gpx_dir, save=save_gpx
    )
    # 【退避を黙らない (gpx-retention 設計 §5)】: 根に書けず一時領域へ退避した理由は**ここでしか
    #   分からない** — runner (エンジン) は解決済みの文脈を受け取り、自前の台帳にしか書かない。
    #   台帳は任意なので、無いときも結果の警告には必ず載せる。
    warnings: tuple[str, ...] = ()
    if gpx_fallback:
        if ledger is not None:
            ledger.append("m7_gpx_fallback", {"run_dir": group.run_dir, "reason": gpx_fallback})
        warnings = (fallback_warning(gpx_fallback),)
    if diagnose is None:
        # 既定は残差解析診断 (REQ-002/TASK-0009)。背景のみの粗診断 _default_diagnose は
        # 後方互換の代替として残置 (明示注入で選択可)。
        diagnose = diagnose_residual

    inp = AnalysisInput(tuple(histograms), tuple(phases), background_coeffs)
    with gpx_context(group.child(role="iteration", index=0)):
        result = runner(inp)  # ベースライン (反復 0)
    best = result
    steps: list[AnalysisStep] = []
    open_proposals: tuple[ActionProposal, ...] = ()

    if ledger is not None:
        ledger.append(
            "refine_loop_baseline",
            {"rwp": result.final_rwp, "gof": result.final_gof, "validity": result.validity.passed},
        )

    iteration = 0
    while True:
        features = diagnose(result, inp)
        proposals = propose_next_actions(result, features, phases=inp.phases)
        state = AnalysisState(result, proposals, tuple(steps), iteration, budget)
        action = policy.decide(state)

        if isinstance(action, Stop):
            open_proposals = tuple(p for p in proposals if not p.safe)
            if ledger is not None:
                ledger.append("refine_loop_stop", {"reason": action.reason, "iteration": iteration})
            break

        candidate_inp = action.apply(inp)
        with gpx_context(group.child(role="iteration", index=iteration + 1)):
            candidate = runner(candidate_inp)
        accepted = _accept(result, candidate, accept_eps)
        steps.append(AnalysisStep(iteration, action, candidate.final_rwp, accepted))
        if ledger is not None:
            ledger.append(
                "refine_loop_step",
                {
                    "iteration": iteration,
                    "action": type(action).__name__,
                    "rwp": candidate.final_rwp,
                    "accepted": accepted,
                },
            )
        if accepted:
            inp = candidate_inp
            result = candidate
            # best は受理済み候補 (いずれも _accept で eps 超の改善済み) の生の最小 Rwp を追う。
            if candidate.final_rwp < best.final_rwp:
                best = candidate
        # 棄却時は inp/result を据え置き (revert)。policy が既試行 Action を再選択しないため終了する。
        iteration += 1

    return RefinementLoopResult(
        best=best,
        steps=tuple(steps),
        open_proposals=open_proposals,
        iterations=iteration,
        ledger=ledger,
        warnings=warnings,
    )


# ---------------- 既定の GSAS 駆動 runner / 粗診断 ----------------


def _default_gsas_runner(
    seed: int,
    max_cyc: int = 12,
    stability: object | None = None,
    backend: str = "gsasii",
    seed_profile: bool | None = None,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
    final_checks: bool | None = None,
) -> Runner:
    """AnalysisInput を精密化エンジンで実行する既定 runner (エンジンは遅延 import)。

    :param seed: 乱数種 (現状 runner 内では未使用 — 呼び出し側の再現性記録用に残置)
    :param max_cyc: 各段階の最大精密化サイクル (Issue #101: ② `auto_rietveld`/
        `refine_with_revisions` の ``max_cyc`` 引数から届く。既定 12 は
        ``run_auto_rietveld`` 自体の既定と同一で非回帰)
    :param stability: 安定性診断ゲート (`autorietveld.model.StabilityOptions`, WS-1
        stable-auto-rietveld)。② の ``stability`` spec から届く。**None は現行と同一挙動**
        (共分散を読まない)。型注釈が ``object`` なのは refine_loop コアを autorietveld の
        import から切り離しておくため (実体は `run_auto_rietveld` が受け取る)
    :param backend: 精密化エンジン (``"gsasii"`` 既定 / ``"topas"``, M12)。**フレームや仮説を
        跨いで切り替えない**こと — Rwp/BIC の比較が成り立たなくなる
    :param seed_profile: **TOPAS 経路のみ**。装置ファイルの Caglioti 係数を TCHZ の初期値へ
        換算して渡す。TOPAS は装置ファイルのプロファイルを読まないため、放射光のように
        汎用初期値から遠い系では効果が大きい (実測 T4 背景 6 項の 11BM 31.2% → 9.35%)。
        CW 中性子では効かない (T2 garnet 5.557 → 5.557%)。**None (既定) = バックエンドの
        既定に従う** (TOPAS は種付けあり, #221)。ここで False を既定にすると、TOPAS の既定を
        ② の経路だけが黙って上書きする。False/True は明示値として TOPAS へ届く。
        GSAS 経路は装置ファイルの U,V,W をそのまま読むので概念が無く、**True/False の
        どちらを指定しても黙って無視せずエラー**にする (None だけが通る —
        `run_auto_rietveld` はこの引数を受けない)。
    :param gpx_dir: 精密化成果物 (.gpx / TOPAS プロジェクト) の保存先の根。None なら
        ``TSUMUGIN_GPX_DIR`` → 観測データ隣接 ``<data_dir>/tsumugin_gpx/`` の順で決まる
        (2026-08-20 規定「全解析で保存する」)。両エンジンで**同じ引数名**
    :param save_gpx: 保存の opt-out (既定 True = 保存する)
    :param final_checks: **TOPAS 経路のみ**。段列の後の再試験と偽極小の検査
        (`topas.finalize`)。None (既定) = 回す — この runner は既定レシピを自分で組んで渡すので、
        エンジン側の「recipe が None のときだけ」に任せると ② からは一度も回らない。False で省く。
        GSAS 経路は未実装なので True/False のどちらもエラー (seed_profile と同じ扱い)
    """
    from tsumugin.autorietveld.backends import normalize_backend, resolve_backend

    # 【名前の検証はここで】: 綴り間違いは精密化を始める前に弾く (② が error dict へ縮退できる)。
    resolve_backend(backend)
    # 【明示値はどちらも止める】 (#221): 既定が None になったので false も「頼んだ」値である。
    #   GSAS は常に装置ファイルの U,V,W から始めるので「種付けしない」も実現できない。
    if seed_profile is not None and normalize_backend(backend) != "topas":
        raise ValueError(
            "seed_profile は TOPAS 経路の引数です (GSAS-II は常に装置ファイルの U,V,W から"
            "始めるので、種付けする/しないを選べません)。黙って無視すると「頼んだのに"
            "効いていない」が結果に現れないため停止します。指定を外してください。"
        )

    if final_checks is not None and normalize_backend(backend) != "topas":
        raise ValueError(
            "final_checks (戻した段の再試験・偽極小の検査) は TOPAS 経路の引数です。"
            "GSAS-II 経路では行われません — 指定を外してください (偽極小は multistart で確かめます)。"
        )

    def runner(inp: AnalysisInput) -> AutoRietveldResult:
        from tsumugin.autorietveld.backends import resolve_recipe_builder

        # 【解決自体は呼び出し時】: ファクトリ生成後に注入されたスタブも拾えるようにする
        #   (既存の注入経路は runner を作った後に monkeypatch する)。
        engine = resolve_backend(backend)
        # 【レシピもバックエンドごと】: エンジンだけ差し替えて GSAS 用の順序を渡すと、TOPAS では
        #   格子がピーク幅の不一致を吸収して悪化する (backends.resolve_recipe_builder 参照)。
        build = resolve_recipe_builder(backend)
        recipe = build(
            inp.histograms, inp.phases, background_coeffs=inp.background_coeffs
        )
        recipe = (*recipe, *inp.extra_stages)
        # 【明示されたときだけ・TOPAS にだけ渡す】: None はエンジン側の既定 (#221)。
        extra: dict[str, object] = (
            {"seed_profile": seed_profile}
            if seed_profile is not None and normalize_backend(backend) == "topas"
            else {}
        )
        if normalize_backend(backend) == "topas":
            extra["final_checks"] = True if final_checks is None else final_checks
        return engine(
            list(inp.histograms), list(inp.phases), recipe=recipe, max_cyc=max_cyc,
            stability=stability,  # type: ignore[arg-type]
            # 【成果物の保存は両エンジン共通の引数名】: `run_auto_rietveld` も
            #   `run_topas_rietveld` も同じ 2 つを受ける (② がバックエンドで呼び分けない)。
            gpx_dir=gpx_dir,
            save_gpx=save_gpx,
            **extra,
        )

    return runner


def _default_diagnose(
    result: AutoRietveldResult, inp: AnalysisInput
) -> Sequence[ResidualFeatures]:
    """結果ベースの粗診断 (残差配列非依存): Rwp が高く背景が上限未満なら背景増項を促す。

    残差配列を用いた精密な診断 (FWHM 比・未指数ピーク) は richer diagnose を注入して差し替える。
    既定は M7 教訓「背景項数不足で平坦」の自動化に足る最小ヒューリスティクス。背景は全域スカラー
    のため 1 特徴のみ返す。
    """
    bg_residual = 0.0
    if inp.background_coeffs < 12 and result.final_rwp > 8.0:
        bg_residual = min(1.0, (result.final_rwp - 8.0) / 30.0)
    return [
        ResidualFeatures(
            hist_id=0,
            low_freq_bg_residual=bg_residual,
            n_background_coeffs=inp.background_coeffs,
        )
    ]
