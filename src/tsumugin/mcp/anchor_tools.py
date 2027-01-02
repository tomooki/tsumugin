"""薄い MCP ツール (M10 要素) — アンカー基準双方向 operando 解析の計器 (Issue #97)。

M10 anchor (`insitu.anchor`, FR-330) は 715 行の ① 実装があるのに ② ツール 0・③ skill 言及 0
だったため、実 operando 解析 (K2Mn[Fe(CN)6]) で使われず、**M10 が設計上すでに解いている病理**
(偽 tetra が全域に湧く / 分率 0 近傍で esd 発散 / `check_phase_set` 全相 flagged) を ③ が
per-frame 独立 3 相固定 fit で再生産した。本ツールはその ②露出。

**なぜ前方単一パス (`sequential_rietveld`) でなく anchored か** (`anchor/select.py` 設計判断①):
> 相集合が異なる前方 (少数相) / 後方 (多相) の比較は **Rwp 生値でなく bic** で行う。Rwp は
> 自由パラメータ増で単調減少するため、相数の多い後方が必ず勝ち偽相を全域へ広げてしまう。

**runner/identifier は callable のため #93 と同型の JSON spec で到達可能にする**:
- runner → ``instrument`` spec。M9 と**同一の runner 契約** ((frame, phases, initial_cells)→
  AutoRietveldResult) なので ``insitu_tools._runner_from_instrument`` を**共有**する (二重実装しない)。
- identifier → ``anchor_table`` {frame_index: [phase_name]} (publication_m10.py の `_anchors.json`
  方式そのもの)。省略時は identifier=None で M9 単一アンカー fallback (相同定ベースの既定同定は
  M6 `identify_phases` が計量縮退系で機能しないため本ツールでは提供しない — anchor_table 必須)。

**SDK 非依存**: 素の型 dict のみ。GSAS は instrument 経由の runner 内で遅延 import。runner は
注入可能 (テストは決定論スタブ)。系列結果は M9 と同型なので ``seq_result_to_dict`` を流用し、
アンカー/crossover 要約 (per-segment bic を含む) を ledger から抽出して添える。

信頼性: 🔵 architecture.md §4.5 到達可能性④ / Issue #97 / FR-330。
"""

from __future__ import annotations

import dataclasses
from typing import Callable, Mapping, Sequence

from .._json import finite_or_none
from ..autorietveld import PhaseSpec
from .._config_spec import check_int, check_str, check_str_tuple
from ..insitu.anchor.detection import DetectionConfig
from ..insitu.anchor.model import AnchorConfig, AnchorSeed, check_anchor_seeds
from ..insitu.model import FrameSpec
from ._degrade import degrade_domain_errors, degrade_oserror
from ._gpx_spec import gpx_args
from .insitu_tools import (
    _apply_charge_constraint_spec,
    _parse_two_theta_limits,
    _runner_from_instrument,
    seq_result_to_dict,
)

__all__ = ["ANCHOR_TOOLS", "anchored_sequential", "measure_detection_limit"]


def _identifier_from_table(
    anchor_table: Mapping[str, Sequence[str]],
    frame_specs: Sequence[FrameSpec],
    catalog: Mapping[str, PhaseSpec],
    confidence: float,
):
    """anchor_table {frame_index: [phase_name]} から M10 identifier を組む。

    identifier は「フレーム → (信頼度, 相集合 specs) or None」。**frames リスト位置 (frame_index)**
    で引く — axis_value は実 operando では時間/温度であって index ではないため、位置キーが唯一
    頑健な指定である。

    **``id()`` を鍵にしない** (`_instrument_path_resolver` と同じ根治): 実運用では engine が同一
    ``FrameSpec`` オブジェクトを渡すため id ベースでも安全だが、``id()`` は GC 後に再利用される
    ため、テスト注入や再構築フレームでは stale ヒットの脆さがある。フレームの内容で解決する:
    data_path が一意なら data_path 索引、重複系列は ``FrameSpec`` 全体 (frozen dataclass =
    値ハッシュ/値等価) を鍵にした位置解決へ落ちる。

    アンカーフレームには ``confidence`` (既定 1.0, 段階 A スクリーニングを通す値) を返し、
    非アンカーフレームは None (信頼度 0 で段階 A を通らない)。相名が catalog に無ければ KeyError
    (呼び出し側が error dict へ縮退させる — ③ の typo を黙って無視しない)。
    """
    table = {int(k): tuple(v) for k, v in anchor_table.items()}
    by_frame: dict[FrameSpec, tuple[PhaseSpec, ...]] = {}
    data_paths: list[str] = []
    anchored_data: dict[str, tuple[PhaseSpec, ...]] = {}
    for idx, fs in enumerate(frame_specs):
        data_paths.append(fs.data_path)
        if idx not in table:
            continue
        specs = tuple(catalog[name] for name in table[idx])  # KeyError → 呼び出し側で縮退
        by_frame[fs] = specs
        anchored_data[fs.data_path] = specs
    # data_path が一意なときのみ data_path 索引を使う (重複時は最後のアンカーで上書きされ静かに
    # 誤るため無効化し、値キーの位置解決に委ねる)。
    by_data = anchored_data if len(set(data_paths)) == len(data_paths) else None

    def identify(frame: FrameSpec):
        specs = by_frame.get(frame)  # 完全一致 (最も特定的)
        if specs is None and by_data is not None:
            specs = by_data.get(frame.data_path)
        return (confidence, specs) if specs else None

    return identify


def _json_alkali(alkali: Mapping[str, object]) -> dict:
    """alkali_* dict を JSON 安全化する (float は finite_or_none, dict は再帰 1 段)。"""
    out: dict = {}
    for k, v in alkali.items():
        if isinstance(v, float):
            out[k] = finite_or_none(v)
        elif isinstance(v, Mapping):
            out[k] = {
                str(kk): (finite_or_none(vv) if isinstance(vv, float) else vv)
                for kk, vv in v.items()
            }
        else:
            out[k] = v
    return out


def _anchor_seeds(spec: "Mapping[str, object] | None") -> "dict[int, AnchorSeed] | None":
    """② の ``anchor_seeds`` (JSON; フレーム番号は文字列) を `AnchorSeed` の表にする (#195)。"""
    if spec is None:
        return None
    if not isinstance(spec, Mapping):
        raise ValueError(f"anchor_seeds はフレーム番号をキーにした辞書です: {spec!r}")
    seeds: dict[int, AnchorSeed] = {}
    for key, row in spec.items():
        index = int(key)
        if index in seeds:
            raise ValueError(f"anchor_seeds にフレーム {index} が 2 回あります")
        seeds[index] = AnchorSeed.from_dict(row)  # type: ignore[arg-type]
    return seeds


def _anchor_summary(ledger) -> tuple[list[dict], list[dict]]:
    """ledger の m10 エントリからアンカー/crossover 要約を抽出する (非有限は None 化)。

    ``run_anchored_sequential`` は ``m10_anchor`` / ``m10_segment_choice`` を追記する。生 payload の
    rwp/total_bic は inf を含みうるので finite_or_none で json 安全化する。**crossover の total_bic**
    が「BIC で相数抑制」の可視化点 = ③ が相数の増減を bic で追える (#97 の核心)。
    """
    anchors: list[dict] = []
    crossovers: list[dict] = []
    for e in ledger.entries:
        p = e.payload
        if e.kind == "m10_anchor":
            anchors.append({
                "frame": p["frame"],
                "phases": list(p["phases"]),
                "rwp": finite_or_none(p["rwp"]),
                "confidence": finite_or_none(p["confidence"]),
                "fallback": bool(p["fallback"]),
                # #195: 出発値を anchor_seeds で受けたか (false = 構造ファイルの格子から始めた)
                "seeded": bool(p.get("seeded", False)),
                # FR-318 (F1): 単相アンカーの alkali_x_xrd / alkali_per_phase が
                # `charge_constraint.per_phase_content` の出所 (§4.5 到達可能性)。
                "alkali": _json_alkali(p.get("alkali") or {}),
            })
        elif e.kind == "m10_segment_choice":
            crossovers.append({
                "left": p["left"],
                "right": p["right"],
                "inner": list(p["inner"]),
                "crossover_frame": p["crossover_frame"],
                "total_bic": finite_or_none(p["total_bic"]),
                "onset_frame": p["onset_frame"],
                "monotonic": bool(p["monotonic"]),
                "reason": p["reason"],
                # FR-335: 結合ゲートの効き ("" 未適用 / kept / moved / no_valid_candidate)。
                # "no_valid_candidate" は ③ が相集合を疑い直す手掛かりなので必ず出す。
                "bond_gate": str(p.get("bond_gate", "")),
                # #262: 選択に使った母数の数え方 ("refined" / "fixed")、両方の ΔBIC (後方 − 前方)、
                # 少ない相数の側を多相解から磨き直した記録。
                "bic_basis": str(p.get("bic_basis", "")),
                "delta_bic": [
                    {k: finite_or_none(v) if isinstance(v, float) else v for k, v in d.items()}
                    for d in p.get("delta_bic", ())
                ],
                "equalized": [dict(e_) for e_ in p.get("equalized", ())],
                # #210: 候補 (前方・後方) ごとに落ちた妥当性検査。採られなかった側も並ぶ。
                "validity_failures": [
                    {**r, "phases": list(r["phases"]), "failed": list(r["failed"])}
                    for r in p.get("validity_failures", ())
                ],
                # #290 相ごとの admissibility ("" 未適用 = 既定 OFF / kept / unconverged)・
                # 非許容だった候補フレームと理由 (採られなかった側を含む)・「収束せず」のフレーム。
                "admissibility": str(p.get("admissibility", "")),
                "rejected": [
                    {"frame": r["frame"], "direction": r["direction"],
                     "reasons": list(r["reasons"])}
                    for r in p.get("rejected", ())
                ],
                "unconverged_frames": list(p.get("unconverged_frames", ())),
            })
    return anchors, crossovers


@degrade_oserror
@degrade_domain_errors
def anchored_sequential(
    frames: Sequence[Mapping[str, object]],
    phases: Sequence[Mapping[str, object]],
    *,
    anchor_table: Mapping[str, Sequence[str]] | None = None,
    base_phases: Sequence[Mapping[str, object]] | None = None,
    anchor_confidence: float = 1.0,
    anchor_config: Mapping[str, object] | None = None,
    anchor_seeds: Mapping[str, object] | None = None,
    two_theta_limits: Sequence[float] | None = None,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
    instrument: Mapping[str, object] | None = None,
    charge_constraint: Mapping[str, object] | None = None,
    runner: Callable | None = None,
    reason: str = "",
) -> dict:
    """アンカー基準双方向 operando 解析を JSON spec で実行し系列結果を返す (M10 の ②露出)。

    転移を含む operando 系列では前方単一パス (``sequential_rietveld``) が初期フレーム依存 +
    転移域セル汚染で脆い。本ツールは信頼フレーム (アンカー) 起点の双方向精密化 + **区間の相集合が
    違うとき bic で経路選定** (相数を Rwp でなく bic で抑制) して頑健化する。

    :param frames: FrameSpec.to_dict の列 (系列; 位置 = frame_index)
    :param phases: PhaseSpec.to_dict の列。**anchor_table が参照する全相名の catalog** (union)。
        名前→PhaseSpec の索引に使う
    :param anchor_table: {frame_index (str): [phase_name, ...]} — どのフレームをアンカーにし、その
        相集合を何にするか (publication_m10.py の `_anchors.json` 方式)。**None は identifier 無効**
        → M9 単一アンカー fallback に縮退 (前方単一パス相当)。相名は phases catalog に在ること
    :param base_phases: 既定相集合 (アンカーが無い区間の warm-start 起点)。None なら phases 全体
    :param anchor_confidence: anchor_table のフレームに与える段階 A 信頼度 (既定 1.0)。
        ``anchor_config.anchor_confidence_min`` 以上であること (既定 0.5 なので 1.0 で通る)
    :param anchor_seeds: **アンカーの精密化を始める値** (#195)。``{"124": {"cells": {"cubic": [a,b,c,α,β,γ]},
        "fractions": {"cubic": 0.4, "tetra": 0.6}}}`` (片方だけでもよい。``fractions`` はそのアンカーの全相に書く)。値は
        ``auto_rietveld`` や前の系列の ``frames[]`` の ``refined_cells`` / ``phase_fractions`` (**Scale 基準、
        wt% ではない**) をそのまま渡す。省略するとアンカーは構造ファイルの格子から始まり、格子が系列の中で大きく
        動く系ではアンカーだけ別の解に落ちることがある (区間全体がそれを引き継ぐ)。その疑いは ``warnings`` に出る。
        アンカーでないフレームや、そのアンカーに無い相を書くと error dict
    :param anchor_config: AnchorConfig のフィールド dict (JSON)。``anchor_rwp_max`` /
        ``anchor_confidence_min`` 等。
        **相集合の比較 (#262)**: ``bic_params`` (既定 ``"refined"``) は bic の母数を実際に精密化した変数の
        数にする。``"fixed"`` は旧来の ``base_params + per_phase_params·相数``。``equalize_starts`` (既定
        true) は比較の前に少ない相数の側を多相解の格子・相分率から磨き直す (争点のフレームごとに精密化
        +1 回)。使った数え方は ``crossovers[].bic_basis``、両方の ΔBIC (後方 − 前方; 負 = 後方が良い) は
        ``crossovers[].delta_bic``、磨き直しは ``crossovers[].equalized``。
        **相ごとの admissibility (#290, 既定 OFF)**: ``admissibility: true`` で、bic の比較の前に
        結晶子サイズ ≥ ``min_crystallite_size_nm`` (既定 5 nm)・格子長が軸ごとに区間を挟むアンカーの
        値の範囲 ±``max_cell_drift`` (既定 0.05)・争点の相 (両アンカーに共通でない相) の重量分率 >
        ``min_weight_fraction`` (既定 0.01; **wt% 基準 = phase_weight_fractions、Scale ではない**) かつ
        > ``significance_sigma``·esd (既定 3)・原子の |Uiso| ≤ ``max_abs_uiso`` (既定 10 Å²; 発散だけを外す,
        #210) を検める (``require_frame_validity`` で validity も)。
        非許容な経路は許容な経路がある限り勝たず、理由は ``crossovers[].rejected``、採用経路で条件を
        満たさないフレームは ``frames[].inadmissible`` (非空 = 「収束せず」) と
        ``crossovers[].unconverged_frames`` に出る。OFF でも、候補ごとに落ちた妥当性検査は
        ``crossovers[].validity_failures`` に残り、Uiso の発散した側が選ばれたら ``warnings`` に出る (#210)。
        ``max_workers`` (int, 既定 1) で互いに独立な精密化 (アンカーの確定・区間の前方/後方パス) を並列に
        回す (#249) — **TOPAS の runner だけ** (結果は逐次とビット同一)。GSAS-II では逐次で回り ``warnings``
        に 1 行出る。未知キーは error dict。None は全既定 (`AnchorConfig.from_dict`)
    :param instrument: **実運用の runner を組む JSON spec** (#93 と共有; sequential_rietveld と同一キー
        path/paths/radiation/geometry/background_coeffs/max_cyc/auto_freeze_minor_cells/recipe/
        backend)。runner 未指定時のみ使う。None かつ runner も None なら engine 既定 GSAS runner
        (実験室 X 線)。``backend: "topas"`` でアンカーも区間も TOPAS で回す (#249; ``charge_constraint``
        も同じ意味で効く)。``cell_layers`` (電池セルの層補正, TOPAS 専用) は電極層の ``phases`` に
        ``phases`` の全相を書けば、相集合の違うアンカー/区間それぞれでその相集合だけに補正が掛かる (#289)。
        層に書いてよいのは ``phases`` ∪ ``base_phases`` の相、層に必須なのは ``anchor_table`` が参照する相と
        ``base_phases`` (``base_phases`` を省くと既定相集合 = catalog 全体なので全相が必須。catalog に未使用の
        候補相を置くなら ``base_phases`` を明示する)。外れはどちらも回す前に error dict
    :param charge_constraint: **FR-318 電気化学制約の JSON spec** (sequential_rietveld と同一形:
        ``config`` + ``targets`` [= ``alkali_budget`` 出力] + ``per_phase_content``)。有効時は
        (1) 単相アンカーで制約有無 A/B → ΔRwp 超過で不可逆容量疑いの警告 + **x₀ 校正の提案**
        (提案≠適用; ledger ``fr318_x0_calibration_proposal``)、(2) per-frame の alkali_* 診断。
        出力に ``anchors[].ab_check`` が付く。None で従来動作
    :param gpx_dir: **系列の精密化成果物の保存先の根** (2026-08-20 規定「全解析で保存する」)。
        本経路は**同じフレームを 2 回以上精密化する** — アンカー確定 (``f0000_anchor.gpx``)・
        FR-318 の A/B 検証 (``anchor_ab``)・前方パス (``f0005_forward_a0000.gpx``)・
        後方パス (``f0005_backward_a0012.gpx``) が別々に残る。**採られなかった側が残っていないと
        bic crossover の判断 (相集合が違う経路の比較) を後から検算できない**。
        省略時は ``TSUMUGIN_GPX_DIR`` → 先頭フレームのデータ隣接。実際の保存先は返り値の
        ``gpx_dir`` / ``frames[].gpx_path``。保存先に書けず一時領域へ退避したときは
        ``warnings`` の先頭に ``成果物の保存先: <理由>`` の行が出る (`sequential_rietveld` と同じ)
    :param save_gpx: 保存の opt-out (既定 True = 保存する)。⚠ 双方向は 1 フレームあたり
        2 回以上精密化するため容量は逐次の 2 倍前後 (0.5-1.5 MB × パス数)。
        opt-out は**明示の ``false`` だけ** (``null`` は既定 = 保存、bool 以外は error dict)。
    :param runner: **注入/テスト用** callable ((frame, phases, initial_cells)→AutoRietveldResult)。
        JSON 越しには渡せない。明示指定時は instrument より優先
    :returns: M9 と同型の系列結果 dict (frames/phase_names/appearances/warnings; per-frame に出版値
        重量分率±esd と、占有率・Uiso ``atom_occupancy`` / ``atom_uiso`` (± ``_esd``)・
        ``clamped_atom_params`` (null = 上下限で止まったか不明、TOPAS は常に null) を含む) + ``anchors`` (確定アンカー要約) + ``crossovers`` (区間選定の **total_bic**・
        ``bic_basis``・``delta_bic``・``equalized``・``admissibility``・``rejected``・
        ``unconverged_frames`` を含む経路要約) + ``ledger_verified``。spec 不正・未知相名・未知 config キーは
        ``{"error", "error_type"}`` (③ は LLM なので例外は回復不能)
    """
    from ..insitu.anchor.engine import run_anchored_sequential
    from ..store.ledger import Ledger

    try:
        # 【保存指定の型を先に検査】: 型違いは黙って別の意味になる (`_gpx_spec` 参照)。
        gpx_dir, save_gpx = gpx_args(gpx_dir, save_gpx)
        frame_specs = [FrameSpec.from_dict(f) for f in frames]
        catalog: dict[str, PhaseSpec] = {}
        for p in phases:
            spec = PhaseSpec.from_dict(p)
            catalog[spec.phase_name] = spec
        base = (
            tuple(PhaseSpec.from_dict(p) for p in base_phases)
            if base_phases is not None
            else tuple(catalog.values())
        )
        cfg = AnchorConfig.from_dict(anchor_config or {})
        seeds = _anchor_seeds(anchor_seeds)
        cc_cfg = None
        if charge_constraint is not None:
            cc_cfg, frame_specs = _apply_charge_constraint_spec(charge_constraint, frame_specs)
        limits = _parse_two_theta_limits(two_theta_limits)
        # anchor_table を先に検める: 層の必須相をこの表から作るので、表の綴り違いや裸の文字列の行を
        # cell_layers の誤り (「どの層にも属していません」) として報告しないように。
        identifier = (
            _identifier_from_table(anchor_table, frame_specs, catalog, anchor_confidence)
            if anchor_table is not None
            else None
        )
        # 精密化を始める前に種の書き間違いを返す (範囲外フレームの行はアンカーにならない)
        check_anchor_seeds(seeds, {0: [p.phase_name for p in base]} if anchor_table is None else {
            int(k): row for k, row in anchor_table.items() if 0 <= int(k) < len(frame_specs)
        })
        if runner is None and instrument is not None:
            names = sorted(set(catalog) | {p.phase_name for p in base})
            # 層に必須の相 = 実際に精密化されうる相 (anchor_table が参照する相 + base_phases)。catalog の
            # 未使用の候補相は層に無くてよい (repair_frames と同じ「許容/必須」の分け方; #289)。
            if anchor_table is None:
                used = {p.phase_name for p in base}  # identifier が無ければ精密化されるのは既定相集合だけ
            else:
                # 表は上で検めた (範囲内の行の catalog に無い名前は KeyError)。範囲外フレームの行は
                # 精密化されないので数えない。
                used = {p.phase_name for p in base} | {
                    n for k, row in anchor_table.items() if 0 <= int(k) < len(frame_specs) for n in row
                }
            runner = _runner_from_instrument(
                instrument, frame_specs, limits, cc_cfg,
                series_phase_names=names, layered_phase_names=sorted(used),
            )
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        # AttributeError も捕捉 (F-final-1 安全網): charge_constraint の深い入れ子のゴミは
        # AttributeError になる — ② は例外を送出しない。
        return {"error": str(exc), "error_type": type(exc).__name__}

    if runner is None:
        # `run_anchored_sequential` の runner は必須 (デフォルト無し)。instrument も runner も
        # 無いとき無音のラボ X 線既定へ落とすのは §4.5 が警告する zero-config の罠 (operando は
        # 放射光/中性子が主戦場) なので、明示的に error dict にして instrument を要求する。
        return {
            "error": (
                "anchored_sequential には instrument spec (instprm path を含む JSON) か、"
                "注入 runner が必要です。operando の装置は放射光/中性子が多く、既定のラボ X 線に"
                "黙って落とすと系統的に誤るため。instrument 例: "
                '{"path": "series.instprm", "radiation": "xray_synchrotron", '
                '"geometry": "debye_scherrer", "background_coeffs": 18}'
            ),
            "error_type": "MissingInstrumentError",
        }

    ledger = Ledger()
    result = run_anchored_sequential(
        frame_specs, base, runner=runner, identifier=identifier, cfg=cfg, ledger=ledger,
        charge_constraint=cc_cfg, gpx_dir=gpx_dir, save_gpx=save_gpx, anchor_seeds=seeds,
    )
    out = seq_result_to_dict(result)
    anchors, crossovers = _anchor_summary(ledger)
    _attach_ab_checks(anchors, ledger)
    out["anchors"] = anchors
    out["crossovers"] = crossovers
    out["ledger_verified"] = ledger.verify()
    out["reason"] = reason
    return out


def _attach_ab_checks(anchors: "list[dict]", ledger) -> None:
    """FR-318 アンカー A/B 検証 (fr318_anchor_ab) を anchors 要約へ付す (無ければ何もしない)。

    ``ab_check`` = {rwp_free, rwp_constrained, delta_rwp, ``x_refined``|``x_model``|``x_clamped``, x_echem}。
    **x のキーは由来で変わる**: ``x_refined`` = 占有率が実際に精密化された (esd 付き) /
    ``x_model`` = 占有率固定 (既定) の CIF 由来モデル値 / ``x_clamped`` = 占有率が上下限で
    止まった境界値。後の 2 つは **x₀ 校正の根拠にならない**。
    校正の**提案**は x_refined のときのみ ledger ``fr318_x0_calibration_proposal``
    (applied=False) と系列 warnings に出る (提案≠適用)。
    """
    by_frame: dict[int, dict] = {}
    for e in ledger.entries:
        if e.kind == "fr318_anchor_ab":
            p = dict(e.payload)
            frame = int(p.pop("frame"))
            by_frame[frame] = {k: finite_or_none(v) if isinstance(v, float) else v
                               for k, v in p.items()}
    for a in anchors:
        ab = by_frame.get(int(a["frame"]))
        if ab is not None:
            a["ab_check"] = ab


def _jsonable(value: object) -> object:
    """dict/列を辿り、非有限の float を None にする。"""
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return finite_or_none(value) if isinstance(value, float) else value


@degrade_oserror
@degrade_domain_errors
def measure_detection_limit(
    frames: Sequence[Mapping[str, object]],
    phases: Sequence[Mapping[str, object]],
    minority_phase: str,
    target_frames: Sequence[int],
    *,
    anchor_table: Mapping[str, Sequence[str]] | None = None,
    anchor_config: Mapping[str, object] | None = None,
    anchor_seeds: Mapping[str, object] | None = None,
    detection: Mapping[str, object] | None = None,
    two_theta_limits: Sequence[float] | None = None,
    instrument: Mapping[str, object] | None = None,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
    runner: Callable | None = None,
    injector: Callable | None = None,
    reason: str = "",
) -> dict:
    """**相選択の検出限界を測る陽性対照** (#262): 既知量の少数相を実測フレームへ足し、`anchored_sequential`
    と同じ手順に相を選ばせて、常に採用される最小の量を返す。

    「少数相は無い」と報告する前に呼ぶ。``anchored_sequential`` に渡したのと**同じ** ``frames`` /
    ``phases`` / ``anchor_table`` / ``anchor_seeds`` / ``anchor_config`` / ``two_theta_limits`` / ``instrument`` を渡すこと —
    設定が違えば検出限界も違う。``charge_constraint`` には未対応 (相分率を拘束した本番の限界は測れない)。

    :param minority_phase: 検出限界を測る相の名前 (``phases`` に在ること)
    :param target_frames: 量を足すフレーム番号の列。**その相が無いと見ている、アンカーでないフレーム**を
        2–5 枚。1 枚ごとに (1 + 3 × 量の数) 回ほど精密化する (アンカーは全体で 1 回ずつ)
    :param anchor_table: 本番と同じ表。対象の両隣のアンカーの差が ``minority_phase`` だけであること。両隣とも
        その相を含まなければ、在る側のアンカーを対象フレームから作る (``synthetic_anchors``)。省略すると両側とも
        対象フレームから作り、主相は ``phases`` の残り全部 (パターン 1 枚でも測れる)
    :param detection: ``{"doses": [0.01, 0.02, 0.05, 0.1, 0.15, 0.2], "reference_dose": 0.3, "noise_seed": 0,
        "injected_cell": null, "crystallite_size_um": null, "microstrain": null}`` (既定)。``doses`` は
        **重量分率の分数** (5 wt% = 0.05)。0 (陰性対照) は必ず測る。``injected_cell`` [a,b,c,α,β,γ] は足す相の格子
        (null = 在る側の実アンカーの精密化格子、実アンカーが無ければ構造ファイルの値)。
        線幅は null なら主相と同じ — **細かい粒子の相なら ``crystallite_size_um`` を渡す** (広い線は検出しにくい)
    :param instrument: `anchored_sequential` と同じ spec。**GSAS-II だけ** (``backend: "topas"`` と、フレームごとの
        ``paths`` は error dict)
    :param gpx_dir: 成果物の根。足したパターン (``injected_f*/*.xye``) と全精密化の .gpx を 1 つの run の下に残す
    :param save_gpx: 保存の opt-out (既定 True)
    :param runner: **注入/テスト用** callable (JSON では渡せない)
    :param injector: **注入/テスト用** callable (JSON では渡せない)
    :returns: ``detection_limit`` (重量分率; 決まらなければ null) と ``status``:
        ``bracketed`` = 1 つ下の量で落ちた / ``at_or_below_smallest_dose`` = 限界は最小の量以下 (より少ない量を
        足して測り直せる) / ``not_reached`` = 最大の量でも落ちた / ``detected_without_injection`` = 何も足さなくても
        採用された (その相が在るか、偽相を採る設定) / ``incomplete`` = 測れなかった点があり ``detection_limit`` は
        上限でしかない。``by_frame`` はフレームごとの同じ 2 値、
        ``injected_cells`` は足した相の格子 (null = 構造ファイルの値)、``outcomes[]`` は 1 点ごとの ``status``
        (``detected``/``not_detected``/``not_contested``/``failed``)・``delta_bic`` (**少数相あり − なし**、
        負 = ありを採る)・採用した fit の ``weight_fraction``±esd (足した量と比べる)・``ambiguous``・``inadmissible``。
        spec 不正は ``{"error", "error_type"}``
    """
    from ..insitu.anchor.detection import measure_detection_limit as measure

    try:
        gpx_dir, save_gpx = gpx_args(gpx_dir, save_gpx)
        frame_specs = [FrameSpec.from_dict(f) for f in frames]
        phase_specs = [PhaseSpec.from_dict(p) for p in phases]
        check_str("minority_phase", minority_phase)
        if isinstance(target_frames, (str, bytes)) or not isinstance(target_frames, Sequence):
            raise ValueError(f"target_frames はフレーム番号のリストです: {target_frames!r}")
        targets = [check_int("target_frames", t) for t in target_frames]
        table = None
        if anchor_table is not None:
            table = {
                int(k): check_str_tuple(f"anchor_table[{k!r}]", row, item="相名") for k, row in anchor_table.items()
            }
        cfg = AnchorConfig.from_dict(anchor_config or {})
        seeds = _anchor_seeds(anchor_seeds)
        det = DetectionConfig.from_dict(detection if detection is not None else {})
        limits = _parse_two_theta_limits(two_theta_limits)
        if runner is None:
            if instrument is None:
                return {
                    "error": "measure_detection_limit には anchored_sequential に渡したのと同じ instrument spec が"
                             "必要です",
                    "error_type": "MissingInstrumentError",
                }
            if instrument.get("paths") is not None:
                raise ValueError(
                    "measure_detection_limit は instrument.paths (フレームごとの装置ファイル) に未対応です。"
                    "対象フレームの装置ファイルを path に 1 つ渡してください")
            runner = _runner_from_instrument(
                instrument, frame_specs, limits, None,
                series_phase_names=[p.phase_name for p in phase_specs],
            )
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        return {"error": str(exc), "error_type": type(exc).__name__}
    try:
        result = measure(
            frame_specs, phase_specs, minority_phase, targets, runner=runner, anchor_table=table, cfg=cfg,
            detection=det, injector=injector, gpx_dir=gpx_dir, save_gpx=save_gpx, anchor_seeds=seeds,
        )
    except ValueError as exc:  # 組み合わせの誤り (対象がアンカー等)。それ以外の型は論理バグなので隠さない
        return {"error": str(exc), "error_type": type(exc).__name__}
    return _jsonable({  # type: ignore[return-value]
        "minority_phase": result.minority_phase,
        "detection_limit": result.limit.weight_fraction,
        "status": result.limit.status,
        "by_frame": {
            k: {"detection_limit": v.weight_fraction, "status": v.status} for k, v in result.by_frame.items()
        },
        "outcomes": [dataclasses.asdict(o) for o in result.outcomes],
        "injected_cells": result.injected_cells,
        "base_phases": result.base_phases,
        "synthetic_anchors": result.synthetic_anchors,
        "detection": dataclasses.asdict(det),
        "warnings": result.warnings,
        "gpx_dir": result.gpx_dir,
        "ledger_verified": result.ledger.verify(),
        "reason": reason,
    })


#: MCP_TOOLS へマージする M10 ツール (Issue #97: ①→② カバレッジ規則④)。
ANCHOR_TOOLS: Mapping[str, object] = {
    "anchored_sequential": anchored_sequential,
    "measure_detection_limit": measure_detection_limit,
}
