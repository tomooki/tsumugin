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
from typing import Mapping, Sequence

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
from .admissibility import diverged_uiso, frame_inadmissibility
from .equalize import equalize_fewer_phase_side
from .extract import AnchorRunner, Identifier, extract_anchors
from .model import Anchor, AnchorConfig, AnchorSeed
from .segment import build_segments, refine_segment_backward, refine_segment_forward
from .select import assemble_path, select_crossover

__all__ = ["run_anchored_sequential"]


def _anchor_frame_result(anchor: Anchor, frame: FrameSpec) -> FrameRietveldResult:
    """確定アンカーの段階 B 結果を FrameRietveldResult に写す。

    ``frame`` はアンカーの入力フレーム。`Anchor` はデータのパスを持たないので、区間内のフレームと
    同じく入力から写す (#264: 空にするとパスで引く処理がアンカーだけを黙って取りこぼす)。
    """
    return FrameRietveldResult(
        frame_index=anchor.frame_index, axis_value=anchor.axis_value,
        data_path=frame.data_path, rwp=anchor.rwp, gof=anchor.gof,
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
        exported_cifs=dict(anchor.exported_cifs),
        fit_pattern_paths=tuple(anchor.fit_pattern_paths),
        crystallite_size_nm=dict(anchor.crystallite_size_nm),
        n_params=anchor.n_params, phase_n_params=dict(anchor.phase_n_params),
        phase_n_clamped=dict(anchor.phase_n_clamped),
        atom_occupancy=anchor.atom_occupancy, atom_occupancy_esd=anchor.atom_occupancy_esd,
        atom_uiso=anchor.atom_uiso, atom_uiso_esd=anchor.atom_uiso_esd,
        clamped_atom_params=anchor.clamped_atom_params,
        validity_failures=anchor.validity_failures, rwp_included=anchor.rwp_included,
    )


#: アンカーの Rwp に対する、隣のフレームの Rwp の比。これより良い隣があれば知らせる (#195)。
_NEIGHBOUR_RWP_RATIO = 0.9


def _anchors_worse_than_neighbours(
    anchors: "Sequence[Anchor]", frames: "Sequence[FrameRietveldResult]"
) -> "list[str]":
    """同じ相集合の隣のフレームより明らかに悪いアンカーを知らせる (#195)。採否には使わない。

    アンカーは区間の基準点なので、隣より悪い解に落ちていれば区間全体がそこへ引かれる。
    """
    out: list[str] = []
    for a in anchors:
        near = [
            frames[j] for j in (a.frame_index - 1, a.frame_index + 1)
            if 0 <= j < len(frames) and set(frames[j].phase_names) == set(a.phase_names)
        ]
        best = min(near, key=lambda f: f.rwp, default=None)
        if best is not None and best.rwp < _NEIGHBOUR_RWP_RATIO * a.rwp:
            out.append(
                f"anchor@{a.frame_index}: Rwp {a.rwp:.2f}% が、同じ相集合の隣のフレーム {best.frame_index} の"
                f" {best.rwp:.2f}% より明らかに悪い (#195) — アンカーが別の解に落ちている疑い。そのフレームの"
                " refined_cells と phase_fractions を anchor_seeds に渡して回し直してください"
            )
    return out


def _same_fit(a: FrameRietveldResult, b: "FrameRietveldResult | None") -> bool:
    """採用した結果が、その方向のパスの結果か (採用時に印が足されるので、同一の物体とは限らない)。"""
    return b is not None and (a.phase_names, a.rwp, a.gof) == (b.phase_names, b.rwp, b.gof)


def _candidate_validity(
    seg, fwd, bwd, path: "dict[int, FrameRietveldResult]", max_abs_uiso: float
) -> "tuple[list[dict[str, object]], list[int], list[str]]":
    """区間の候補 (前方・後方) が落ちた妥当性検査と、発散した側が健全な側に勝ったフレーム (#210)。

    :returns: (落ちた検査のある候補の記録, 勝ったフレーム, その発散の理由)。採否は変えない
    """
    rows: list[dict[str, object]] = []
    won: list[int] = []
    reasons: list[str] = []
    for j in seg.frame_indices:
        sides = {"forward": fwd.results.get(j), "backward": bwd.results.get(j)}
        adopted = next((d for d, fr in sides.items() if j in path and _same_fit(path[j], fr)), None)
        for direction, fr in sides.items():
            if fr is not None and fr.validity_failures:
                rows.append({
                    "frame": j, "direction": direction, "adopted": direction == adopted,
                    "phases": list(fr.phase_names), "failed": list(fr.validity_failures),
                })
        other = sides["backward" if adopted == "forward" else "forward"]
        if adopted is None or other is None or other.refine_failed:
            continue
        sick = diverged_uiso(sides[adopted], max_abs_uiso)
        if sick and not diverged_uiso(other, max_abs_uiso):
            won.append(j)
            reasons.extend(r for r in sick if r not in reasons)
    return rows, won, reasons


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
    anchor_seeds: "Mapping[int, AnchorSeed] | None" = None,
) -> SequentialRietveldResult:
    """アンカー基準双方向解析 (成果物文脈を張る公開入口)。詳細は `_run_anchored_sequential`。

    ``anchor_seeds`` (#195) はアンカーのフレーム番号 → 出発値 (`AnchorSeed`)。省略すると構造ファイルの格子から
    始める。格子が系列の中で大きく動く系では、アンカーだけ別の解に落ちることがある。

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
            anchor_seeds=anchor_seeds,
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
    anchor_seeds: "Mapping[int, AnchorSeed] | None" = None,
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
        anchor_seeds=anchor_seeds,
    )
    for a in anchors:
        ledger.append("m10_anchor", {
            "frame": a.frame_index, "phases": list(a.phase_names), "rwp": a.rwp,
            "confidence": a.confidence, "fallback": a.fallback, "seeded": a.seeded,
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
                x_val = next(
                    (a.ab_check[k] for k in ("x_refined", "x_clamped", "x_model") if k in a.ab_check),
                    None,
                )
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
                elif "x_clamped" in a.ab_check:
                    warnings.append(
                        f"anchor@{a.frame_index}: 制約有無の ΔRwp={delta:+.2f}%pt が閾値"
                        f" {charge_constraint.anchor_ab_threshold} を超過 (echem x={x_ech} vs "
                        f"占有率が上下限で止まった x={x_val})。**この x は境界値で精密化値ではない**ため"
                        " x₀ 校正の提案はしません — 構造モデル (混合占有・Uiso・多重度) を見直してください"
                    )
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
    assembled: dict[int, FrameRietveldResult] = {
        a.frame_index: _anchor_frame_result(a, frames[a.frame_index]) for a in anchors
    }
    # #290 (admissibility ON): アンカーフレーム自身もサイズと Uiso (と opt-in の validity) を検める —
    #   ゴーストがアンカーの相集合に入ると区間側の検査では見えない
    if cfg.admissibility:
        for a in anchors:
            specs = {sp.phase_name: sp for sp in a.phase_specs}
            reasons = frame_inadmissibility(
                assembled[a.frame_index], {}, cfg, specs, anchor_frame=True
            )
            if not reasons:
                continue
            assembled[a.frame_index] = dataclasses.replace(
                assembled[a.frame_index], inadmissible=reasons
            )
            ledger.append("m10_anchor_inadmissible", {"frame": a.frame_index, "reasons": list(reasons)})
            warnings.append(
                f"anchor@{a.frame_index}: admissibility (#290) — アンカーの fit が条件を満たしません"
                f" ({', '.join(reasons)})。「収束せず」として印を付けました (frames[].inadmissible)。"
                "アンカーの相集合は区間の出発値なので、anchor_table か相の同定を見直してください"
            )
    onsets: dict[str, int] = {}  # 新相 → onset フレーム (crossover 由来)

    def run_pass(task: "tuple[object, str]") -> "tuple[dict, list[str]]":
        seg_, direction = task
        sink: list[str] = []  # タスクごとに集めて入力の順で合流する (警告の順を逐次と同じにする)
        refine = refine_segment_forward if direction == "forward" else refine_segment_backward
        return refine(seg_, frames, runner, charge_constraint, sink), sink

    # 区間の前方/後方パスはそれぞれアンカーから出発する独立な逐次 → 区間 × 方向で並列にできる。
    tasks = [(seg, direction) for seg in segments for direction in ("forward", "backward")]
    passes = ordered_map(run_pass, tasks, max_workers=workers)

    def run_equalize(k: int):
        """#262: 少ない相数の側を多相解の終状態から磨き直す (区間どうしは独立)。"""
        (fwd_, _), (bwd_, _) = passes[2 * k], passes[2 * k + 1]
        if not cfg.equalize_starts:
            return fwd_, bwd_, (), []
        sink: list[str] = []
        return (*equalize_fewer_phase_side(
            segments[k], fwd_, bwd_, frames, runner, cfg, charge_constraint, sink
        ), sink)

    equalized = ordered_map(run_equalize, range(len(segments)), max_workers=workers)
    for k, seg in enumerate(segments):
        fwd, bwd, polish, polish_warnings = equalized[k]
        warnings.extend((*passes[2 * k][1], *passes[2 * k + 1][1], *polish_warnings))
        choice = select_crossover(seg, fwd, bwd, cfg)
        path = assemble_path(seg, fwd, bwd, choice)
        assembled.update(path)
        validity_rows, diverged_won, diverged_reasons = _candidate_validity(
            seg, fwd, bwd, path, cfg.max_abs_uiso
        )
        ledger.append("m10_segment_choice", {
            "left": seg.left.frame_index if seg.left else None,
            "right": seg.right.frame_index if seg.right else None,
            "inner": list(seg.frame_indices), "reason": choice.reason,
            "crossover_frame": choice.crossover_frame, "total_bic": choice.total_bic,
            "onset_frame": choice.onset_frame, "monotonic": choice.monotonic,
            "bond_gate": choice.bond_gate,
            # #262: 選択に使った母数の数え方・両方の ΔBIC (後方 − 前方)・追い込みをそろえた記録
            "bic_basis": choice.bic_basis,
            "delta_bic": [dict(d) for d in choice.delta_bic],
            "equalized": [dict(e) for e in polish],
            # #210: 候補ごとに落ちた妥当性検査 (採られなかった側も)。採否には使っていない
            "validity_failures": validity_rows,
            # #290 (ON のときだけ — OFF の台帳は旧版と同じ): 非許容だった候補フレームと理由
            #   (採られなかった側を含む) と、採用経路に残った「収束せず」のフレーム
            **({
                "admissibility": choice.admissibility,
                "rejected": [
                    {"frame": r["frame"], "direction": r["direction"], "reasons": list(r["reasons"])}
                    for r in choice.rejected
                ],
                "unconverged_frames": sorted(choice.unconverged),
            } if cfg.admissibility else {}),
        })
        if diverged_won:
            warnings.append(
                f"segment[{seg.frame_indices[0]}..{seg.frame_indices[-1]}]: フレーム {diverged_won} で、Uiso が発散した側"
                f" ({', '.join(diverged_reasons[:5])}) が発散していない側に勝っています (#210) — bic は物理的に"
                "ありえない解でも自由度だけで良くなります。この相集合を結論に使わず、"
                'anchor_config の {"admissibility": true} で回し直すか相集合を見直してください'
            )
        if choice.unconverged:
            warnings.append(
                f"segment[{seg.frame_indices[0]}..{seg.frame_indices[-1]}]: admissibility (#290) —"
                f" 採用経路のフレーム {sorted(choice.unconverged)} は条件を満たさず「収束せず」です"
                " (frames[].inadmissible; 理由は crossovers[].rejected)。相集合・相分率を結論に使わず、"
                "相集合/アンカーを見直してください"
            )
        if choice.delta_bic and choice.bic_basis != cfg.bic_params:
            warnings.append(
                f"segment[{seg.frame_indices[0]}..{seg.frame_indices[-1]}]: "
                f"bic_params={cfg.bic_params!r} ですが、精密化した変数の数 (n_params か phase_n_params) が分からない fit があるため"
                " 固定母数で相集合を選びました (#262) — 少数相の検出が鈍くなります"
            )
        split = [
            d["frame"] for d in choice.delta_bic
            if choice.bic_basis == "refined" and d["refined"] is not None
            and (d["refined"] < 0) != (d["refined_uncorrected"] < 0)
        ]
        if split:
            warnings.append(
                f"segment[{seg.frame_indices[0]}..{seg.frame_indices[-1]}]: フレーム {split} は、前方と後方で"
                "受理された段が違い、共通の変数の数え方で相の採否が変わります (#262) — 相の有無を断定せず、"
                "delta_bic の refined と refined_uncorrected を並べて報告してください"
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
        if choice.onset_frame is not None and seg.right is not None:
            for p in frozenset(seg.right.phase_names) - frozenset(
                seg.left.phase_names if seg.left else ()
            ):
                onsets[p] = min(onsets.get(p, choice.onset_frame), choice.onset_frame)

    # frame 順に組み立て (欠測は失敗フレーム)
    frame_results = tuple(
        assembled[i] if i in assembled else _failed_frame(frames[i], i) for i in range(n)
    )

    warnings.extend(_anchors_worse_than_neighbours(anchors, frame_results))

    # 新相 appearances: 最終経路で非 base 相が初めて現れるフレーム (crossover onset を優先)
    appearances = _collect_appearances(frame_results, anchors, base_names, onsets)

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
) -> "list[PhaseAppearance]":
    """非 base 相ごとに、最終経路で初めて有意分率で現れるフレームを onset として記録する。"""
    appearances: list[PhaseAppearance] = []
    seen: set[str] = set()
    for fr in frame_results:
        for nm in fr.phase_names:
            if nm in base_names or nm in seen:
                continue
            if float(fr.phase_fractions.get(nm, 0.0)) <= 0.0:
                continue
            seen.add(nm)
            onset = onsets.get(nm, fr.frame_index)
            onset_fr = frame_results[onset] if 0 <= onset < len(frame_results) else fr
            appearances.append(PhaseAppearance(
                phase_name=nm, frame_index=onset, axis_value=onset_fr.axis_value,
                structure_path=_structure_path_of(anchors, nm), source="anchor",
                rwp_before=onset_fr.rwp, rwp_after=onset_fr.rwp,
                evidence={"onset_from_crossover": nm in onsets},
            ))
    return appearances
