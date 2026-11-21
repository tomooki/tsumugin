"""相集合の完全性チェック (第2層 → 第3層への提案, Issue #84)。

**計量が近い相は互いの強度を吸収し合う**。ある領域で 1 相を相集合から外すと、残った相
(格子・対称性が近い相) がその強度を肩代わりし、**Rwp は良好なまま物理的に誤った描像**を生む。
実測 (K₂Mn[Fe(CN)₆] operando, mono/cubic/tetra はいずれも cubic 派生で計量が近い) で確認:

- 充電域を cubic+tetra の 2 相に限定 (「充電時に mono は存在しない」という仮定) すると、
  転移端で残留 monoclinic 強度を tetragonal が肩代わりし、tetra 分率が
  ``0.42 → 0.17 → 0.70 → 0.04 → 0.63`` と非物理的に振動した。**この間 Rwp は終始 ~8% で良好**
  — どの適合統計量からも検出できない。
- 全 3 相を同時投入すると、転移端は mono (frac→0)・深充電のみ tetra という**単一ドーム**
  (``0 → 0.58 → 0``) に収束した。これが正しい物理描像。
- 発見したのは人間の物理的直感であり、自動指標では拾えなかった。本モジュールはこの種の
  誤りを**規則で機械的に検出し、第3層 (人間/エージェント) へ再フィットの提案として上げる**。

本モジュールは numpy-only の純粋ロジック層 (GSAS 非依存)。**提案のみ (提案≠適用)**:
`SequentialRietveldResult` を読み取り専用で解析し、`SequentialConfig`/相集合や既存の精密化
結果を一切変更しない。採否の判断は第3層に委ねる。

信頼性: 🔵 Issue #84 (K₂Mn[Fe(CN)₆] 実データで実測された振動パターンを回帰テストとして固定)。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping

from .model import FrameRietveldResult, SequentialRietveldResult


@dataclass(frozen=True)
class PhaseSetCompletionReport:
    """系列全体での相集合の完全性チェック結果。

    :param union: 系列全体で 1 度でも使われた相名の和集合 (フレーム順の初出順、安定)
    :param frames_with_missing: 相集合が `union` の**真部分集合**だったフレームの
        (フレーム番号, 欠けていた相名の列) のタプル。フレーム番号昇順
    :param is_complete: 全フレームが `union` と同じ相集合を使っていたか (`frames_with_missing` が空)。
        **例外**: 全フレームが「収束せず」(#290) で検査できるフレームが 1 つも無いときは False
        (`frames_with_missing` も空) — 再フィットの対象ではなく相集合/アンカーの見直しが要るので
        「完全」とは言わない。`recommendation` がその旨を言う
    :param recommendation: 第3層への提案文。`is_complete=False` の場合、欠落フレームを
        `union` の全相で再フィットし分率を比較するよう促す (Rwp では検出できない旨を明記)
    """

    union: tuple[str, ...]
    frames_with_missing: tuple[tuple[int, tuple[str, ...]], ...]
    is_complete: bool
    recommendation: str


@dataclass(frozen=True)
class NonMonotonicReport:
    """相分率系列の非単調性 (振動) チェック結果。

    :param phase_name: 対象の相名
    :param turning_points: 振幅フィルタ後の方向転換 (turning point) 数
    :param flagged: `turning_points > max_turning_points` で振動疑いとして発火したか。
        **「Scale 振幅が閾値を超えた」の意味であって「相量が動いた/動いていない」ではない**
        (`flag_nonmonotonic_fraction` の basis 注意を参照)
    :param fractions: フレーム順の分率系列 (**Scale**; 欠測相は 0.0)。**判定に使った系列そのもの**
        であり、閾値際の `flagged` を呼び出し側が見直すための根拠として必ず伝播させること
    :param reason: 判定理由の説明文 (人間可読)
    """

    phase_name: str
    turning_points: int
    flagged: bool
    fractions: tuple[float, ...]
    reason: str


@dataclass(frozen=True)
class SeedPinnedFrame:
    """相分率が初期 seed に張り付いたまま動かなかったフレーム 1 つの記録。

    :param frame_index: 0 始まりのフレーム番号
    :param axis_value: 軸値 (温度/時間, None 可)
    :param rwp: そのフレームの Rwp (%)。**平凡な値である**ことが本欠陥の質の悪さ (実測 8.4-8.5%)
    :param n_phases: そのフレームの相数 (2 以上のみ判定対象)
    :param seed_value: 等分 seed の値 (= 1/n_phases)
    :param phase_fractions: そのフレームの相名→相分率 (全て seed_value に一致している)
    """

    frame_index: int
    axis_value: float | None
    rwp: float
    n_phases: int
    seed_value: float
    phase_fractions: Mapping[str, float]


@dataclass(frozen=True)
class SeedPinningReport:
    """系列全体の seed 張り付き検査結果 (**提案のみ**: 該当フレームを落としも直しもしない)。

    :param frames: 張り付きと判定されたフレーム (フレーム番号昇順)
    :param flagged: 1 つ以上該当したか
    :param recommendation: 第3層への提案文 (`flagged` 時は原因と再フィット手順を促す)
    """

    frames: tuple[SeedPinnedFrame, ...] = ()
    flagged: bool = False
    recommendation: str = ""


@dataclass(frozen=True)
class FrozenFractionFrame:
    """相分率が**直前フレームの値**のまま動かなかったフレーム 1 つの記録 (Issue #96 レビュー)。

    :param frame_index: 0 始まりのフレーム番号
    :param previous_frame_index: 比較した直前の**成功**フレーム番号 (warm-start の種の出所)
    :param axis_value: 軸値 (温度/時間, None 可)
    :param rwp: そのフレームの Rwp (%)。**平凡な値である**ことが本欠陥の質の悪さ
    :param n_phases: そのフレームの相数 (2 以上のみ判定対象)
    :param phase_fractions: そのフレームの相名→相分率 (直前フレームと厳密一致している)
    """

    frame_index: int
    previous_frame_index: int
    axis_value: float | None
    rwp: float
    n_phases: int
    phase_fractions: Mapping[str, float]


@dataclass(frozen=True)
class FrozenFractionReport:
    """系列全体の分率凍結検査結果 (**提案のみ**: 該当フレームを落としも直しもしない)。

    :param frames: 凍結と判定されたフレーム (フレーム番号昇順)
    :param flagged: 1 つ以上該当したか
    :param recommendation: 第3層への提案文
    """

    frames: tuple[FrozenFractionFrame, ...] = ()
    flagged: bool = False
    recommendation: str = ""


def is_seed_pinned(fractions: Mapping[str, float], *, tol: float = 1e-6) -> bool:
    """相分率が**厳密に**等分 seed (1/n) のままか判定する (= 分率精密化が一度も動いていない)。

    GSAS は多相の HAP Scale を等分 (和=1 制約下で 1/n) から始める。精密化が局所的に動かなかった
    フレームは分率が seed 値のまま返り、**Rwp は平凡なので統計量からは検出できない**
    (実測 K₂Mn[Fe(CN)₆]: 張り付き 9 フレームの Rwp は 8.4-8.5%、系列平均 7.29%)。
    「厳密に seed と一致する」ことだけが指紋である。

    - **単相 (n=1) は判定しない**: 1.0 は seed ではなく和=1 の物理的必然であり、偽陽性にしない。
    - **非有限が混じる分率は判定しない** (精密化失敗の別経路で可視化される)。
    - 許容差は既定 1e-6 = 「厳密一致」。実際に動いた分率が偶然この幅で 1/n に一致する確率は
      無視できる (逆に緩めると正常な等分近傍のフレームを偽陽性にする)。

    :param fractions: 相名→相分率 (和=1 正規化済みの HAP Scale)
    :param tol: seed との一致とみなす許容差
    :returns: 全相が |w − 1/n| < tol なら True
    """
    n = len(fractions)
    if n < 2:
        return False
    values = [float(v) for v in fractions.values()]
    if not all(math.isfinite(v) for v in values):
        return False
    seed = 1.0 / n
    return all(abs(v - seed) < tol for v in values)


def flag_seed_pinned_frames(
    result: SequentialRietveldResult, *, tol: float = 1e-6
) -> SeedPinningReport:
    """系列から相分率が seed に張り付いたフレームを検出する (**提案のみ・自動修正しない**)。

    実測動機 (Issue #96): K₂Mn[Fe(CN)₆] の M10 実行 (247 フレーム) で 9 フレーム
    (`[34, 35, 125, 126, 127, 128, 129, 130, 206]`) が 2 相の seed 値 50/50 に張り付いた。
    **うち 125-130 の 6 連続が tetragonal ドーム頂点の直前**にあり、報告した頂点の位置と高さが
    信用できなくなった。原因は相分率ウォームスタート (Issue #82) が M10 双方向パス/repair に
    配線されておらず、分率が毎フレーム seed から再出発していたこと。

    **黙って落とさない** (提案≠適用): 張り付きフレームは「精密化が動かなかった」証拠であって
    データが悪いとは限らない。可視化して第3層 (人間/エージェント) の判断に委ねる。

    :param result: 検査対象の逐次精密化結果 (変更しない)
    :param tol: `is_seed_pinned` の許容差
    :returns: `SeedPinningReport`
    """
    pinned: list[SeedPinnedFrame] = []
    for f in result.frames:
        # 失敗フレームは refine_failed で既に可視 (張り付きとして二重に報告しない)。「収束せず」(#290)
        #   は報告する — その印は相集合の問題を指し、seed 張り付き (修復の手掛かり) を言わないため
        if f.refine_failed:
            continue
        if not is_seed_pinned(f.phase_fractions, tol=tol):
            continue
        n = len(f.phase_fractions)
        pinned.append(
            SeedPinnedFrame(
                frame_index=f.frame_index,
                axis_value=f.axis_value,
                rwp=f.rwp,
                n_phases=n,
                seed_value=1.0 / n,
                phase_fractions=dict(f.phase_fractions),
            )
        )

    if not pinned:
        return SeedPinningReport(
            frames=(),
            flagged=False,
            recommendation="相分率が初期 seed に張り付いたフレームはありません。",
        )

    indices = [f.frame_index for f in pinned]
    recommendation = (
        f"{len(pinned)} フレームの相分率が等分 seed (1/相数) に**厳密に**一致しています "
        f"(フレーム {indices})。これは分率精密化がそのフレームで一度も動かなかった (局所解/"
        "ウォームスタート欠落) 徴候であり、**Rwp は平凡なままなので統計量からは検出できません** "
        "(実測 K2Mn[Fe(CN)6]: 張り付き 9 フレームの Rwp は 8.4-8.5%、うち 6 連続が転移ドーム頂点の"
        "直前にあり頂点の位置と高さを信用できなくした)。該当フレームの分率は**採用せず**、"
        "近傍の良好フレームからウォームスタートして再フィットしてください: `repair_frames` の "
        "`target_frames` にこのフレーム番号を渡す (**張り付きは「平坦」なので自動検出では"
        "拾えません** — `target_frames` を省くと「不連続なし」が返ります。系列を精密化したのと"
        "同じ `two_theta_limits` も必ず渡すこと)、または相分率ウォームスタート "
        "(`warm_start_fractions=True`) を有効にした系列の再実行。**疑わしいフレームは 1 回の"
        "呼び出しで全て渡すこと** (1 つずつ呼ぶと両隣も張り付いた区間で欠陥を持つ隣から"
        "warm-start します)。"
    )
    return SeedPinningReport(frames=tuple(pinned), flagged=True, recommendation=recommendation)


def _fractions_identical(
    a: Mapping[str, float], b: Mapping[str, float], tol: float
) -> bool:
    """2 フレームの相分率が**厳密一致**か (相集合が違う/非有限が混じる場合は False)。"""
    if set(a) != set(b):
        return False  # 相集合が変わった = 新相追加等。凍結の話ではない
    values = [float(v) for v in a.values()] + [float(v) for v in b.values()]
    if not all(math.isfinite(v) for v in values):
        return False
    return all(abs(float(a[k]) - float(b[k])) < tol for k in a)


def flag_frozen_fraction_frames(
    result: SequentialRietveldResult, *, tol: float = 1e-6
) -> FrozenFractionReport:
    """相分率が**直前フレームの値のまま**動かなかったフレームを検出する (**提案のみ**)。

    **`is_seed_pinned` (1/n 一致) との役割分担** (Issue #96 レビュー MEDIUM-3):

    - `is_seed_pinned` = 「**分率ウォームスタートが効いていない**」canary。分率が GSAS の等分
      seed (1/相数) のままなら、そのフレームは種を受け取っていないか、受け取った上で 1 度も
      動いていない。
    - **本関数** = 「**ウォームスタート下で分率精密化が死んでいる**」検出器。分率 warm-start を
      配線した後 (本 PR)、フレーム >=1 は**直前フレームの精密化値**から出発する。したがって分率
      精密化が動かなかったフレームは 1/n ではなく**直前フレームの値**に張り付き、**1/n 検査の
      視野の外に出る**。同じ欠陥が warm-start の有無で別の指紋を残すため、両方が要る。

    **なぜ「厳密一致」だけを指紋にするか (偽陽性の回避)**: 実データには**本当に分率が動かない
    静止プラトー**が存在する (二相共存域など)。これを欠陥と report するのは物理を欠陥と呼ぶこと
    であり、③ に誤った改訂を促す。しかし**精密化された**分率は計数統計ゆえ必ず 1e-3〜1e-4 の
    揺らぎを持ち、全相が `tol=1e-6` 以内で直前フレームと一致することは実質起こらない。一方
    **精密化が動かなかった**フレームは種の値を**そのまま**返す。「動いていない」ではなく
    「**ビット一致で動いていない**」ことだけが凍結の指紋である (`is_seed_pinned` の 1e-6 と同じ規律)。

    **`seed_pinned` との重複は意図的**: 連続張り付き (実測 125-130) では 2 フレーム目以降が
    「1/n のまま」かつ「直前と同じ」の両方に該当し、両リストに載る。どちらの主張も真であり、
    片方を抑制すると**どちらの指紋で引っかかったのかが ③ から見えなくなる** (原因が違えば次の手も
    違う: 前者は warm-start 設定、後者はそのフレームの精密化)。③ には両者を union して
    `repair_frames(target_frames=)` へ渡すよう指示してある (二重修復は起きない)。

    判定から除くもの (いずれも偽陽性源):

    - **単相 (n<2)**: 1.0 は毎フレーム同一で当然 (和=1 の必然)。
    - **精密化失敗フレーム**: `refine_failed` で既に可視。報告もせず、比較の種にもしない。
      これは**エンジンの種選びと一致させている**: `engine.run_sequential_rietveld` は
      ``if not refine_failed: prev_fractions = ...`` で**直近の成功フレーム**だけを次の種にする。
      比較相手がエンジンの実際の種と食い違うと、この検出器は嘘をつく (失敗フレームを挟んだ
      健全フレームを凍結と誤報する)。
    - **相集合が変わったフレーム**: 新相追加/消失は凍結ではない。
    - **非有限が混じる分率**: 別経路で可視化される。

    :param result: 検査対象の逐次精密化結果 (変更しない)
    :param tol: 直前フレームとの一致とみなす許容差 (既定 1e-6 = 「厳密一致」)
    :returns: `FrozenFractionReport`
    """
    frozen: list[FrozenFractionFrame] = []
    prev: FrameRietveldResult | None = None  # 直近の **成功** フレーム (失敗フレームは種にならない)
    for f in result.frames:
        if f.refine_failed:
            # 失敗だけを飛ばす (「収束せず」(#290) は飛ばさない — admissibility は fit を変えないので
            #   「収束せず」のフレームも次のフレームの実際の種であり、凍結はその値と比べて初めて見える)
            continue
        if (
            prev is not None
            and len(f.phase_fractions) >= 2
            and _fractions_identical(f.phase_fractions, prev.phase_fractions, tol)
        ):
            frozen.append(
                FrozenFractionFrame(
                    frame_index=f.frame_index,
                    previous_frame_index=prev.frame_index,
                    axis_value=f.axis_value,
                    rwp=f.rwp,
                    n_phases=len(f.phase_fractions),
                    phase_fractions=dict(f.phase_fractions),
                )
            )
        prev = f

    if not frozen:
        return FrozenFractionReport(
            frames=(),
            flagged=False,
            recommendation="相分率が直前フレームの値のまま凍結したフレームはありません。",
        )

    indices = [f.frame_index for f in frozen]
    recommendation = (
        f"{len(frozen)} フレームの相分率が**直前フレームの値と厳密に一致**しています "
        f"(フレーム {indices})。相分率ウォームスタート下でそのフレームの分率精密化が一度も"
        "動かなかった徴候です (種の値をそのまま返している)。**Rwp は平凡なままなので統計量からは"
        "検出できず**、値が seed (1/相数) ではないため `seed_pinned` にも出ません。"
        "該当フレームの分率は**採用せず**、`repair_frames` の `target_frames` に渡して近傍から"
        "再フィットしてください (**系列を精密化したのと同じ `two_theta_limits` を必ず渡すこと** — "
        "異なるデータ域の Rwp を比較すると採否の判断が無効になります)。"
        "**疑わしいフレームは 1 回の呼び出しで全て渡すこと** — "
        "1 フレームずつ呼ぶと、両隣も凍結している区間では欠陥を持つ隣から warm-start して"
        "欠陥をそのまま引き継ぎます。"
    )
    return FrozenFractionReport(frames=tuple(frozen), flagged=True, recommendation=recommendation)


def suggest_phase_set_completion(result: SequentialRietveldResult) -> PhaseSetCompletionReport:
    """系列全体でフレーム毎の相集合が統一されているか調べ、非統一なら再フィットを提案する。

    ある領域だけ相集合が狭められている (例: 「充電時に mono は存在しない」という仮定で mono を
    除外) 解析は、除外相の強度を計量の近い残存相が肩代わりするリスクパターンである。系列全体の
    相名の**和集合** (`union`) を基準に、各フレームが `union` の真部分集合しか使っていないかを
    調べ、欠けていた相名を報告する。**提案のみ**: どのフレームも変更しない。

    :param result: 検査対象の逐次精密化結果
    :returns: `PhaseSetCompletionReport`
    """
    union: list[str] = []
    seen: set[str] = set()
    # 「収束せず」(#290) のフレームは外す — ゴースト相を含みうるので和集合に入れると全フレームに
    #   ゴーストを足す再フィットを勧めてしまう。精密化の失敗の扱いは M9 と同じ (変えない)。
    checked = [f for f in result.frames if f.admissible]  # 失敗の扱いは M9 のまま (`usable` ではない)
    for f in checked:
        for name in f.phase_names:
            if name not in seen:
                seen.add(name)
                union.append(name)
    union_t = tuple(union)

    frames_with_missing: list[tuple[int, tuple[str, ...]]] = []
    for f in checked:
        present = set(f.phase_names)
        missing = tuple(name for name in union_t if name not in present)
        if missing:
            frames_with_missing.append((f.frame_index, missing))

    # 検査できたフレームが無いのに「完全」とは言わない
    is_complete = not frames_with_missing and (bool(checked) or not result.frames)
    excluded = [f.frame_index for f in result.frames if not f.admissible]
    excluded_note = (
        f" (フレーム {excluded} は「収束せず」(#290) のため検査していません —"
        " frames[].inadmissible を見て相集合/アンカーを見直してください)"
        if excluded else ""
    )

    if not checked and result.frames:
        recommendation = "検査できるフレームがありません。" + excluded_note
    elif is_complete:
        recommendation = (
            ("検査した全フレームが" if excluded else "全フレームが")
            + "同じ相集合を使用しています。追加の再フィットは不要です。" + excluded_note
        )
    else:
        n_affected = len(frames_with_missing)
        recommendation = (
            f"{n_affected} フレームが相集合 {union_t} の真部分集合でフィットされています。"
            "計量が近い相は互いの強度を吸収し合い、除外相の強度が残存相に肩代わりされても"
            "Rwp は良好なまま変化しないため検出できません (Issue #84 実測: K2Mn[Fe(CN)6] で"
            "Rwp ~8% のまま tetra 分率が非物理的に振動)。該当フレームを union の全相で再フィットし、"
            "分率の変化を比較することを推奨します。" + excluded_note
        )

    return PhaseSetCompletionReport(
        union=union_t,
        frames_with_missing=tuple(frames_with_missing),
        is_complete=is_complete,
        recommendation=recommendation,
    )


def _count_turning_points(values: tuple[float, ...], min_amplitude: float) -> int:
    """振幅フィルタ付き turning point (方向転換) 数を数える (zigzag 方式)。

    **振幅フィルタの規則**: 直近の確定極値から `min_amplitude` 未満しか戻っていない反転は
    ノイズとみなし方向転換にカウントしない。具体的には、現在の進行方向 (上昇/下降) の間は
    その方向での極値 (最大/最小) を追跡し続け、逆方向への戻りが `min_amplitude` 以上になった
    時点で初めて 1 回の turning point として確定し、その戻り値を新しい極値として反対方向の
    追跡を再開する (株価チャートの zigzag インジケータと同じ考え方)。系列全体が
    `min_amplitude` 未満のノイズ帯に留まる間は方向未確定のまま進む。

    単純なドーム型 (単調増加 → 単調減少) は turning point = 1、appear-then-disappear の
    物理的に単純な過程はこれに相当する。振動 (肩代わり) パターンは turning point が
    多くなる。

    :param values: フレーム順の値系列
    :param min_amplitude: 方向転換とみなす最小の戻り幅 (ピーク-トラフ振幅)
    :returns: turning point 数
    """
    n = len(values)
    if n < 3:
        return 0

    direction = 0  # 0=未確定, 1=上昇追跡中, -1=下降追跡中
    extreme = values[0]
    count = 0

    for i in range(1, n):
        v = values[i]
        if direction == 0:
            diff = v - extreme
            if diff >= min_amplitude:
                direction = 1
                extreme = v
            elif -diff >= min_amplitude:
                direction = -1
                extreme = v
            # else: まだノイズ帯 (方向未確定のまま次へ)
        elif direction == 1:
            if v > extreme:
                extreme = v
            elif extreme - v >= min_amplitude:
                count += 1
                direction = -1
                extreme = v
            # else: 振幅未満の戻り (ノイズ) は無視、extreme は保持
        else:  # direction == -1
            if v < extreme:
                extreme = v
            elif v - extreme >= min_amplitude:
                count += 1
                direction = 1
                extreme = v
            # else: 振幅未満の戻り (ノイズ) は無視

    return count


def flag_nonmonotonic_fraction(
    result: SequentialRietveldResult,
    phase_name: str,
    *,
    min_amplitude: float = 0.1,
    max_turning_points: int = 2,
) -> NonMonotonicReport:
    """相分率系列の非単調性 (振動) を検出し、物理的妥当性の確認を第3層へ促す。

    ある相の分率が系列を通じて振動 (増減を繰り返す) するのは、多くの場合「出現して消える」
    という物理的に単純な過程 (単一ドーム = 単調増加 + 単調減少の 2 区間 = turning point 1) から
    外れている。ノイズによる小刻みな増減を `min_amplitude` の振幅フィルタで無視した上で
    turning point 数を数え、`max_turning_points` を超えたら `flagged=True` とする。

    **判定は `phase_fractions` (Scale) 基準** (Issue #96 レビュー第4巡 HIGH)。**意図的**である:
    J7 で検出したい病理は「計量の近い相が互いの**強度**を吸収し合う」ことであり、振動するのは
    その相へ割り付けられた散乱寄与 = Scale そのものである。wt% は Scale × 単位胞質量の**派生量**
    であって検出対象ではない (加えて重量分率は共分散の無い精密化では空であり判定不能になる)。

    ⚠ **`min_amplitude` は Scale 単位の絶対閾値であり、等価な wt% 感度は相の単位胞質量と分率
    レベルで変わる**。Scale→wt% は単調写像なので turning point の**位置**は basis に依らないが、
    **振幅フィルタの通過可否は依る**。重い相が低 Scale 域にあるとき wt% 側の振幅は最大で質量比倍に
    拡大する (実測 K₂Mn[Fe(CN)₆]: cubic 1103.4 / tetra 517.8 amu = 質量比 2.13。cubic Scale
    0.02↔0.11 の振幅 0.09 は既定 `min_amplitude=0.1` を通らず `flagged=False` になるが、同じ系列の
    wt% は 0.042↔0.209 = 振幅 0.167 で **turning point 5 = flagged**)。逆に重い相が高 Scale 域に
    あれば wt% 側は圧縮され、Scale で flag された振動が wt% では閾値未満になる。

    したがって **`flagged=False` は「Scale 振幅が閾値未満」であって「相量が動いていない」では
    ない**。呼び出し側 (② `check_phase_set`) は `NonMonotonicReport.fractions` (判定した系列
    そのもの) を ③ へ返し、閾値際の判定を人間/エージェントが見直せるようにすること。少数相・
    重い相の微小振動を疑うときは `min_amplitude` を下げて再実行する。

    :param result: 検査対象の逐次精密化結果
    :param phase_name: 対象の相名 (存在しないフレームは分率 0.0 として扱う)
    :param min_amplitude: ノイズ抑制用の振幅フィルタ閾値 (ピーク-トラフ振幅)。既定 0.1。
        **Scale 単位の絶対値** (上記 basis 注意)
    :param max_turning_points: これを超える turning point 数で発火。既定 2
        (単一ドーム = 1 turning point までは正常とみなす)
    :returns: `NonMonotonicReport` (`fractions` に判定した Scale 系列を含む)
    """
    fractions = tuple(float(f.phase_fractions.get(phase_name, 0.0)) for f in result.frames)
    # 「収束せず」(#290) のフレームの分率 (ゴースト相を含みうる) は turning point に数えない。それで
    #   切れた**連続区間ごと**に数えて足す (除いた区間をまたいで遠いフレームを隣同士にしない)。
    #   `fractions` はフレームと 1:1 のまま返す (③ が値をフレームへ対応付ける契約)。精密化の失敗の
    #   扱いは M9 と同じ (変えない)。
    runs: list[list[float]] = [[]]
    for v, f in zip(fractions, result.frames):
        if not f.admissible:
            if runs[-1]:
                runs.append([])
        else:
            runs[-1].append(v)
    judged = [v for run in runs for v in run]
    n_excluded = len(fractions) - len(judged)

    if len(judged) < 3:
        return NonMonotonicReport(
            phase_name=phase_name,
            turning_points=0,
            flagged=False,
            fractions=fractions,
            reason=(
                f"判定できるフレーム (「収束せず」の {n_excluded} 枚を除く) が 3 未満のため振動判定を"
                "行いません。" if n_excluded else "フレーム数が 3 未満のため振動判定を行いません。"
            ),
        )

    turning_points = sum(_count_turning_points(tuple(run), min_amplitude) for run in runs if run)
    flagged = turning_points > max_turning_points
    split_note = (
        f" ⚠ 「収束せず」(#290) の {n_excluded} 枚を除き {sum(1 for r in runs if r)} 区間に切って数えました"
        " — 除いた所をまたぐ振動は数えていません (frames[].inadmissible を見てください)。"
        if n_excluded else ""
    )

    if flagged:
        reason = (
            f"turning point 数 {turning_points} が上限 {max_turning_points} を超えました"
            f" (振幅フィルタ {min_amplitude})。計量が近い相が互いの強度を肩代わりしている"
            "非物理的な振動の可能性があります。相集合の完全性 (除外相がないか) と"
            "物理的妥当性を確認してください。" + split_note
        )
    else:
        reason = (
            f"turning point 数 {turning_points} は上限 {max_turning_points} 以内です"
            f" (振幅フィルタ {min_amplitude})。" + split_note
        )

    return NonMonotonicReport(
        phase_name=phase_name,
        turning_points=turning_points,
        flagged=flagged,
        fractions=fractions,
        reason=reason,
    )
