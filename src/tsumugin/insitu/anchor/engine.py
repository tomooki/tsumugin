"""M10 アンカー基準双方向逐次解析のオーケストレーション (FR-337)。

`extract_anchors` → `build_segments` → 各区間 `refine_segment_forward/backward` → `select_crossover`
→ `assemble_path` を束ね、M9 と互換の `SequentialRietveldResult` を返す。両パスと選定理由を ledger に
追記し (提案≠適用・P2)、採用経路を組み立てる。numpy-only コア (runner は GSAS を内部で駆動)。

`_consolidate_phase_cells` (M9) はこの方式に包含される (支配フレームのアンカー = 新相アンカー、その
相集合/セルが後方パスの warm-start 種)。決定論 (NFR-102): 乱数を用いず同一入力でビット同一経路。

信頼性: 🔵 architecture.md §7 / REQ-1014〜1019。
"""

from __future__ import annotations

import dataclasses

from ...autorietveld.model import PhaseSpec
from ...gpxstore import GpxContext, gpx_context
from ...store.ledger import Ledger
from ..model import (
    ChargeConstraintConfig,
    FrameRietveldResult,
    FrameSpec,
    PhaseAppearance,
    SequentialRietveldResult,
)
from .admissibility import frame_inadmissibility, nano_at_every_anchor
from .extract import AnchorRunner, Identifier, extract_anchors
from .model import Anchor, AnchorConfig
from .segment import build_segments, refine_segment_backward, refine_segment_forward
from .select import assemble_path, select_crossover

__all__ = ["run_anchored_sequential"]


def _anchor_frame_result(anchor: Anchor) -> FrameRietveldResult:
    """確定アンカーの段階 B 結果を FrameRietveldResult に写す。"""
    return FrameRietveldResult(
        frame_index=anchor.frame_index, axis_value=anchor.axis_value,
        data_path="", rwp=anchor.rwp, gof=anchor.gof,
        refined_cells=dict(anchor.refined_cells),
        phase_fractions=dict(anchor.phase_fractions), phase_names=anchor.phase_names,
        validity_passed=anchor.validity_passed,
        refine_failed=not (anchor.rwp < float("inf")), n_obs=anchor.n_obs,
        phase_weight_fractions=dict(anchor.phase_weight_fractions),
        phase_weight_fraction_esd=dict(anchor.phase_weight_fraction_esd),
        cell_esd={k: tuple(v) for k, v in anchor.cell_esd.items()},
        # FR-318: 段階 B で事前計算した alkali 診断を展開 (機能無効なら空 = 既定値)。
        **dict(anchor.alkali),  # type: ignore[arg-type]
        gpx_path=anchor.gpx_path,
        project_path=anchor.project_path,
        backend=anchor.backend,
        crystallite_size_nm=dict(anchor.crystallite_size_nm),
    )


def _anchor_inadmissibility(
    anchor: Anchor, frame: FrameRietveldResult, cfg: AnchorConfig,
) -> tuple[str, ...]:
    """アンカーフレーム自身の admissibility (#290)。結晶子サイズ (と opt-in の validity) だけ。

    アンカーは区間の出発値であり、ゴースト相がアンカーの相集合に入っていると区間ではなく
    **アンカーフレームそのもの**に残る (区間側の検査だけでは素通りする)。格子はアンカー自身が
    基準なので検めない。有意性も検めない — アンカーの相集合は確定 (同定 or `anchor_table`) の
    判断であり、系列を通じて 1 wt% 未満の不純物を有意性で落とすと全アンカーが「収束せず」になる。
    """
    specs = anchor.specs_by_name
    return frame_inadmissibility(frame, {}, cfg, specs, anchor_frame=True)


def _failed_frame(frame: FrameSpec, i: int) -> FrameRietveldResult:
    return FrameRietveldResult(
        frame_index=i, axis_value=frame.axis_value, data_path=frame.data_path,
        rwp=float("inf"), gof=float("inf"), refined_cells={}, phase_fractions={},
        phase_names=(), refine_failed=True,
    )


def _structure_path_of(anchors: "tuple[Anchor, ...]", phase_name: str) -> str:
    """相 phase_name の構造ファイルをアンカー群から引く (appearance 記録用)。"""
    for a in anchors:
        for spec in a.phase_specs:
            if spec.phase_name == phase_name:
                return spec.structure_path
    return ""


def run_anchored_sequential(
    frames: "list[FrameSpec] | tuple[FrameSpec, ...]",
    base_phases: "list[PhaseSpec] | tuple[PhaseSpec, ...]",
    *,
    runner: AnchorRunner,
    identifier: Identifier | None = None,
    cfg: AnchorConfig = AnchorConfig(),
    ledger: Ledger | None = None,
    charge_constraint: "ChargeConstraintConfig | None" = None,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
) -> SequentialRietveldResult:
    """アンカー基準双方向解析 (成果物文脈を張る公開入口)。詳細は `_run_anchored_sequential`。

    ここで系列 1 つ分の run ディレクトリを決め、内側の全精密化 (アンカー確定・A/B 検証・
    前方/後方パス) がその下に成果物を残す (2026-08-20 規定「全解析で保存する」)。
    """
    # 遅延 import (重い engine を import 時に引かない)
    from ..engine import _series_context, _with_series_warnings

    ledger = ledger if ledger is not None else Ledger()
    series_warnings: list[str] = []
    series_ctx = _series_context(
        list(frames), gpx_dir=gpx_dir, save_gpx=save_gpx, ledger=ledger,
        warn_sink=series_warnings, kind="m10",
    )
    with gpx_context(series_ctx):
        result = _run_anchored_sequential(
            frames, base_phases, runner=runner, identifier=identifier, cfg=cfg,
            ledger=ledger, charge_constraint=charge_constraint, series_ctx=series_ctx,
        )
    # 退避理由は台帳 (`m10_gpx_fallback`) だけでなく結果の警告にも載せる — ② は台帳を返さない。
    return _with_series_warnings(result, series_warnings)


def _run_anchored_sequential(
    frames: "list[FrameSpec] | tuple[FrameSpec, ...]",
    base_phases: "list[PhaseSpec] | tuple[PhaseSpec, ...]",
    *,
    runner: AnchorRunner,
    identifier: Identifier | None = None,
    cfg: AnchorConfig = AnchorConfig(),
    ledger: Ledger | None = None,
    charge_constraint: "ChargeConstraintConfig | None" = None,
    series_ctx: GpxContext = GpxContext(enabled=False),
) -> SequentialRietveldResult:
    """アンカー基準双方向解析を実行し `SequentialRietveldResult` を返す。

    1. `extract_anchors` で確定アンカー (2 段ゲート)。
    2. `build_segments` で区間列。
    3. 各区間で前方/後方パス → `select_crossover` (bic) → `assemble_path`。
    4. アンカー + 採用内側フレームを frame 順に組み立て、新相 onset を `PhaseAppearance` に記録。

    ``charge_constraint`` (FR-318): 有効なら (1) アンカーで制約有無 A/B を実施し ΔRwp が
    ``anchor_ab_threshold`` 超のアンカーに**不可逆容量疑いの警告 + x₀ 校正の提案** (提案≠適用,
    ledger 追記のみ — 採用判断は第3層)、(2) 内側フレームに alkali 診断を付す。

    ``gpx_dir`` / ``save_gpx`` (2026-08-20 規定「全解析で保存する」): 系列全体で run
    ディレクトリを 1 つ共有し、**アンカー確定 (`anchor`) / A-B 検証 (`anchor_ab`) /
    前方パス (`forward`) / 後方パス (`backward`) を別々の成果物**として残す。
    同じフレームを 2 回以上精密化する経路なので、採られなかった側が残っていないと
    bic crossover の判断 (相集合が違う経路の比較) を後から検算できない。
    """
    frames = list(frames)
    base = tuple(base_phases)
    ledger = ledger if ledger is not None else Ledger()
    n = len(frames)
    if n == 0:
        return SequentialRietveldResult(frames=())

    base_names = frozenset(p.phase_name for p in base)
    warnings: list[str] = []
    # FR-318 (H1): runner が charge_constraint を消費する保証の照合 (不一致は 1 回警告)。
    from ..engine import _warn_runner_constraint_mismatch

    _warn_runner_constraint_mismatch(runner, charge_constraint, warnings)
    # 【フレーム並列 (#249)】: 互いの結果を使わない精密化 (アンカーの確定・区間の前方/後方) だけを
    #   並列にする。並列にしてよいと申告した runner (TOPAS) だけ — 他は逐次に落として警告する。
    from .._parallel import effective_workers, ordered_map

    workers = effective_workers(cfg.max_workers, runner, warnings)

    anchors = extract_anchors(
        frames, base, runner=runner, identifier=identifier, cfg=cfg,
        charge_constraint=charge_constraint, warn_sink=warnings, max_workers=workers,
    )
    for a in anchors:
        ledger.append("m10_anchor", {
            "frame": a.frame_index, "phases": list(a.phase_names), "rwp": a.rwp,
            "confidence": a.confidence, "fallback": a.fallback,
            # FR-318 (最終レビュー F1): alkali 診断をアンカー要約へ貫通させる — ③ の
            # per_phase_content 導出手順 (skills/insitu 3″) が anchors[].alkali を参照するため、
            # ここに載せないと手順書が実行不能になる (②に無い機能を手順書に書かない)。
            "alkali": dict(a.alkali),
        })
        if a.fallback:
            warnings.append(f"fallback_anchor@{a.frame_index}")
        # FR-318 REQ-318-006: アンカー A/B の ΔRwp 検証 → 不可逆容量疑いの警告 + x₀ 校正提案。
        if a.ab_check is not None and charge_constraint is not None:
            ledger.append("fr318_anchor_ab", {"frame": a.frame_index, **dict(a.ab_check)})
            delta = float(a.ab_check.get("delta_rwp", 0.0))
            if abs(delta) > charge_constraint.anchor_ab_threshold:
                # x の由来 (レビュー M2): "x_refined" = A の占有率が実際に精密化された (esd 付き)
                # 場合のみ。既定 (占有率固定) は "x_model" = CIF 由来のモデル値であり、
                # **x₀ 校正の根拠にはならない** — 提案は精密化済みのときだけ出す。
                refined = "x_refined" in a.ab_check
                x_val = a.ab_check.get("x_refined", a.ab_check.get("x_model"))
                x_ech = a.ab_check.get("x_echem")
                if refined:
                    warnings.append(
                        f"anchor@{a.frame_index}: 制約有無の ΔRwp={delta:+.2f}%pt が閾値"
                        f" {charge_constraint.anchor_ab_threshold} を超過 — 不可逆容量/副反応で"
                        f" echem 由来組成 (x={x_ech}) が回折 (精密化 x={x_val}) とずれている疑い。"
                        "x₀ を精密化値で校正する提案を ledger (fr318_x0_calibration_proposal) に"
                        "記録しました (提案≠適用 — 採用は第3層判断)"
                    )
                    ledger.append("fr318_x0_calibration_proposal", {
                        "frame": a.frame_index,
                        "x_echem": x_ech,
                        "x_refined": x_val,
                        "delta_rwp": delta,
                        "applied": False,  # 提案のみ (P2 非破壊)
                    })
                else:
                    warnings.append(
                        f"anchor@{a.frame_index}: 制約有無の ΔRwp={delta:+.2f}%pt が閾値"
                        f" {charge_constraint.anchor_ab_threshold} を超過 (echem x={x_ech} vs "
                        f"モデル固定値 x={x_val})。**この x は精密化値ではない** (占有率固定) ため"
                        " x₀ 校正の提案はしません — 校正するにはアンカー相の PhaseSpec に"
                        " free_occupancy_labels を設定して占有率を精密化してください"
                    )

    segments = build_segments(anchors, n)

    # frame_index → FrameRietveldResult (アンカー + 採用内側フレーム)
    assembled: dict[int, FrameRietveldResult] = {a.frame_index: _anchor_frame_result(a) for a in anchors}
    # #290: アンカーフレーム自身も検める (ゴーストがアンカーの相集合に入ると区間側では見えない)
    # どのアンカーでも下限未満の相: 真のナノ相か系統的なゴーストかはデータから区別できないので判定は
    #   免除しない (Issue #290 の規則どおり全相 ≥ 下限)。代わりに対処を 1 行で知らせる。
    nano = nano_at_every_anchor(anchors, cfg) if cfg.admissibility else frozenset()
    if nano:
        warnings.append(
            f"admissibility (#290): 相 {sorted(nano)} は全アンカーで結晶子サイズが"
            f" {cfg.min_crystallite_size_nm:g} nm 未満で、それを含むフレームは「収束せず」になります。"
            "背景を吸う幅広い山 (ゴースト) でなく**真のナノ相**なら、anchor_config.min_crystallite_size_nm"
            " を下げるか (GSAS-II/TOPAS 共通)、TOPAS なら PhaseSpec.fixed_crystallite_size_nm で固定し"
            " (GSAS-II はこの固定を受け付けない)、その根拠を報告に書いてください"
        )
    for a in anchors:
        reasons = _anchor_inadmissibility(a, assembled[a.frame_index], cfg)
        if not reasons:
            continue
        assembled[a.frame_index] = dataclasses.replace(
            assembled[a.frame_index], inadmissible=reasons
        )
        ledger.append("m10_anchor_inadmissible", {"frame": a.frame_index, "reasons": list(reasons)})
        warnings.append(
            f"anchor@{a.frame_index}: admissibility (#290) — アンカーの fit が条件を満たしません"
            f" ({', '.join(reasons)})。「収束せず」として印を付けました (frames[].inadmissible)。"
            "このアンカーの相集合/格子は区間の出発値なので、anchor_table (指定したとき) か相の同定"
            " (identifier/phases の catalog) を見直してください"
        )
    onsets: dict[str, int] = {}  # 新相 → bic が選んだ crossover の onset

    def run_pass(task: "tuple[object, str]") -> "tuple[dict, list[str]]":
        seg_, direction = task
        sink: list[str] = []  # タスクごとに集めて入力の順で合流する (警告の順を逐次と同じにする)
        refine = refine_segment_forward if direction == "forward" else refine_segment_backward
        return refine(seg_, frames, runner, charge_constraint, sink), sink

    # 区間の前方/後方パスはそれぞれアンカーから出発する独立な逐次 → 区間 × 方向で並列にできる。
    tasks = [(seg, direction) for seg in segments for direction in ("forward", "backward")]
    passes = iter(ordered_map(run_pass, tasks, max_workers=workers))
    for seg in segments:
        (fwd, fwd_warnings), (bwd, bwd_warnings) = next(passes), next(passes)
        warnings.extend((*fwd_warnings, *bwd_warnings))
        choice = select_crossover(seg, fwd, bwd, cfg)
        path = assemble_path(seg, fwd, bwd, choice)
        assembled.update(path)
        # 新相の出現として記録する onset は選定が決める (`CrossoverChoice.phase_onset_frame`; 規則は
        #   select の 1 か所)。admissibility=False では crossover の onset と同じ (旧挙動)。
        onset = choice.phase_onset_frame
        phase_onsets = dict(choice.phase_onset_frames)
        ledger.append("m10_segment_choice", {
            "left": seg.left.frame_index if seg.left else None,
            "right": seg.right.frame_index if seg.right else None,
            "inner": list(seg.frame_indices), "reason": choice.reason,
            "crossover_frame": choice.crossover_frame, "total_bic": choice.total_bic,
            "onset_frame": choice.onset_frame, "monotonic": choice.monotonic,
            # 新相の出現として記録した onset (相ごとと、その最小)。crossover の onset が「収束せず」なら
            #   次の使えるフレームへ送られるので onset_frame と別に残す。appearances は系列全体の最初の
            #   出現なので、先の区間で現れた相ではこれより早いことがある
            "phase_onset_frame": onset,
            "phase_onset_frames": phase_onsets,
            "bond_gate": choice.bond_gate,
            # #290: 相ごとの admissibility — 採られなかった側を含む非許容フレームと理由、
            #   採用経路に残った「収束せず」のフレーム。③ が「なぜその相集合を採らなかったか」を
            #   検算する根拠なので、選定の記録と同じ行に残す。
            "admissibility": choice.admissibility,
            "rejected": [
                {"frame": r["frame"], "direction": r["direction"], "reasons": list(r["reasons"])}
                for r in choice.rejected
            ],
            "unconverged_frames": sorted(choice.unconverged),
            "moved_frames": list(choice.moved_frames),
            "forced_frames": list(choice.forced_frames),
        })
        span = f"segment[{seg.frame_indices[0]}..{seg.frame_indices[-1]}]"
        if choice.moved_frames:
            warnings.append(
                f"{span}: admissibility (#290) が BIC/Rwp 最良の経路を棄却し、フレーム"
                f" {list(choice.moved_frames)} の採用方向を変えました (結晶子サイズ/格子のずれ/"
                "有意性)。理由は crossovers[].rejected"
            )
        if choice.unconverged:
            neither, forced = list(choice.nofit_frames), sorted(choice.forced_frames)
            detail = []
            if neither:
                detail.append(f"条件を満たす fit が無い: {neither}")
            if forced:
                detail.append(
                    f"crossover が 1 回しか許されないため許容な側を採れなかった: {forced}"
                )
            warnings.append(
                f"{span}: admissibility (#290) — 採用経路のフレーム {sorted(choice.unconverged)} は"
                f"条件を満たさず「収束せず」です ({'; '.join(detail)}; frames[].inadmissible)。"
                "相集合・相分率を結論に使わず、相集合/アンカーを見直してください"
            )
        # FR-335: 結合ゲートが経路を動かした/動かせなかったことは ③ に見えないと意味が無い
        if choice.bond_gate == "moved":
            warnings.append(
                f"segment[{seg.frame_indices[0]}..{seg.frame_indices[-1]}]: 結合距離ゲート "
                f"(FR-335) が bic 最良経路を棄却し crossover を frame {choice.crossover_frame} へ"
                f" 移しました (onset={choice.onset_frame}) — bic 僅差帯で新相のセルが崩壊していた"
                " ため。偽相の可能性を確認してください"
            )
        elif choice.bond_gate == "no_valid_candidate":
            warnings.append(
                f"segment[{seg.frame_indices[0]}..{seg.frame_indices[-1]}]: 結合距離ゲート "
                "(FR-335) の僅差帯で結合妥当な経路が 1 つもありません。bic 最良を保持しましたが、"
                "**採用経路の構造は物理的に疑わしい** — 相集合そのものを見直してください"
            )
        if seg.right is not None:
            for p in frozenset(seg.right.phase_names) - frozenset(
                seg.left.phase_names if seg.left else ()
            ):
                # bic が選んだ crossover の onset (admissibility で送る前)。admissibility=False は
                #   旧挙動どおり出現をこれにし、True では evidence.onset_from_crossover の比較にだけ使う
                #   (送った onset は相ごとに ledger/② の phase_onset_frames)
                if choice.onset_frame is not None:
                    onsets[p] = min(onsets.get(p, choice.onset_frame), choice.onset_frame)

    # frame 順に組み立て (欠測は失敗フレーム)
    frame_results = tuple(
        assembled[i] if i in assembled else _failed_frame(frames[i], i) for i in range(n)
    )

    # 新相 appearances: admissibility 下は使えるフレームで初めて分率 > 0 のフレーム (crossover の onset は
    #   evidence.onset_from_crossover にだけ使う)。admissibility=False は旧挙動 (crossover の onset を優先)
    appearances = _collect_appearances(
        frame_results, anchors, base_names, onsets, skip_unusable=cfg.admissibility,
    )

    all_names: list[str] = []
    for fr in frame_results:
        for nm in fr.phase_names:
            if nm not in all_names:
                all_names.append(nm)

    ledger.append("m10_anchored_done", {
        "anchors": [a.frame_index for a in anchors], "phases": all_names,
        "appearances": len(appearances),
    })

    return SequentialRietveldResult(
        frames=frame_results, appearances=tuple(appearances),
        phase_names=tuple(all_names), warnings=tuple(warnings), ledger=ledger,
        gpx_dir=series_ctx.run_dir if series_ctx.enabled else "",
    )


def _collect_appearances(
    frame_results: "tuple[FrameRietveldResult, ...]", anchors: "tuple[Anchor, ...]",
    base_names: "frozenset[str]", onsets: "dict[str, int]",
    skip_unusable: bool = True,
) -> "list[PhaseAppearance]":
    """非 base 相ごとに、最終経路で初めて有意分率で現れるフレームを onset として記録する。

    ``skip_unusable`` (= admissibility, #290): 出現は**使える (失敗でも「収束せず」でもない) フレームで
    その相の分率 > 0 の最初**。判定はフレーム単位 — 根拠の相分率は相間で正規化されるので別の相の
    違反でも汚れる。``evidence.onset_from_crossover`` = 出現が **bic の選んだ crossover の onset**
    (``onsets``; admissibility で送る前) と一致したか — 送られた onset は一致しない。使えるフレームに一度も現れない相も黙って
    落とさず、最初に分率 > 0 のフレームで ``evidence.unconverged=True`` を付けて記録する。
    ``skip_unusable=False`` は旧挙動 (crossover の onset を優先)。
    """
    appearances: list[PhaseAppearance] = []
    seen: set[str] = set()

    def _record(nm: str, fr: FrameRietveldResult, onset: int, evidence: dict) -> None:
        seen.add(nm)
        onset_fr = frame_results[onset] if 0 <= onset < len(frame_results) else fr
        appearances.append(PhaseAppearance(
            phase_name=nm, frame_index=onset, axis_value=onset_fr.axis_value,
            structure_path=_structure_path_of(anchors, nm), source="anchor",
            rwp_before=onset_fr.rwp, rwp_after=onset_fr.rwp, evidence=evidence,
        ))

    for fr in frame_results:
        if skip_unusable and not fr.usable:
            continue
        for nm in fr.phase_names:
            if nm in base_names or nm in seen:
                continue
            if float(fr.phase_fractions.get(nm, 0.0)) <= 0.0:
                continue
            if skip_unusable:
                _record(nm, fr, fr.frame_index,
                        {"onset_from_crossover": onsets.get(nm) == fr.frame_index})
            else:
                _record(nm, fr, onsets.get(nm, fr.frame_index), {"onset_from_crossover": nm in onsets})
    if skip_unusable:
        # 使えるフレームに一度も現れなかった相 (例: 区間の全フレームとアンカーが「収束せず」)
        for fr in frame_results:
            for nm in fr.phase_names:
                if nm in base_names or nm in seen or fr.refine_failed:
                    continue
                if float(fr.phase_fractions.get(nm, 0.0)) > 0.0:
                    _record(nm, fr, fr.frame_index, {"onset_from_crossover": False, "unconverged": True})
        appearances.sort(key=lambda a: a.frame_index)  # フレーム順 (2 周目の分を混ぜた後も)
    return appearances
