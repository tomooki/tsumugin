"""段の受理/revert/no-op 判定 (M12 T7 / Issue #175) — 純関数・エンジン非依存。

`run_auto_rietveld` (GSAS-II) と `run_topas_rietveld` (TOPAS) は**同じ方針**で段を受け取る:

1. バックエンドの失敗は例外でなく ``rwp=inf`` に変換され、ここで revert に落ちる (不変条件)。
2. 悪化した段は revert して**その段なしで続行**する (REQ-105 / FR-202)。
3. 何も動かなかった段 (指標がビット同一・母数も増えない) は **revert せず検出だけ**する
   (REQ-SAR-102)。「改善しなかった」と「無言で失敗した」を Rwp からは区別できないため、
   区別できる事実として残す。

**方針だけをここに置く**: スナップショット復元 (`.gpx` コピー / 文書の巻き戻し)・
ledger のキー・救済凍結といった**engine 固有の作用**は各 engine に残す。実測で積み上げた
振舞い (無言失敗検出・試料ジオメトリ整合・格子崩壊ガード) には触らない。

**なぜ共有するか**: 判定が別実装だと、片方で学んだ検出がもう片方に効かない。実害として、
no-op 検出は GSAS 側にしか無く、TOPAS の T4 では S3 phase_fractions / S5 occupancy が
「rwp・n_params ともビット同一で ``reverted`` も立たない」まま完走していた (2026-08-19 実測)。
"""

from __future__ import annotations

import math
import numbers
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .model import AutoRietveldResult, StageResult

__all__ = [
    "FAILED_STAGE_REASONS",
    "REVERT_CAUSES",
    "StageDecision",
    "StageMetrics",
    "accepted_n_params",
    "accepted_stage",
    "cell_failure_phase",
    "check_freeze_threshold",
    "decide_stage",
    "failed_stage_warnings",
    "failed_stages",
    "next_cell_hold",
    "reverted_after_clamp",
    "revert_reason",
    "should_refine_cell",
]

#: 悪化とみなす閾値 (数値ノイズで段を捨てないための余裕)。両エンジンの実測既定。
DEFAULT_WORSEN_EPS = 1e-6

#: engine が控える「rwp を inf にした原因」の語彙 (`revert_reason` の ``cause``)。
#: ``error`` = バックエンドの精密化失敗 (例外・無言失敗の例外化) / ``gate:cell`` = 格子崩壊 /
#: ``gate:profile`` = プロファイルの非物理化 / ``gate:size_clamp`` = GSAS が書き戻しで丸めた
#: Size を置き直して回し直しても丸めが残った (記録 Rwp の状態を保存できない)。
REVERT_CAUSES = frozenset({"error", "gate:cell", "gate:profile", "gate:size_clamp"})


#: 「改善しなかった」ではなく**計算が成り立たなかった**段の revert 理由 (#190)。``worse`` と
#: ``unconverged`` は解放を試した結果なので含めない。
FAILED_STAGE_REASONS = REVERT_CAUSES | {"non_finite"}

#: GSAS-II が格子の発散で返す失敗文。``metric tensor`` は逆格子計量の対角が負/NaN、``arccos`` は計量から
#: 角度を戻せない (``GSASIIlattice.acosd``)。後者は相を名指さない。
_CELL_FAILURE = re.compile(r"metric tensor(?: for phase #(\d+))?|\barccos\b")


@dataclass(frozen=True)
class StageMetrics:
    """段 1 つ分の指標。

    :param rwp: **データ項のみの Rwp** (拘束 penalty を含まない)。受理/revert の判定は
        必ずこちらで行う — penalty は「引く力」であって適合の悪化ではない。
    :param gof: goodness of fit。
    :param n_params: 精密化した変数の数 (母数)。
    """

    rwp: float
    gof: float
    n_params: int


@dataclass(frozen=True)
class StageDecision:
    """段をどう扱うかの判断 (**作用は持たない**)。

    :param reverted: 直前の受理状態へ戻すべきか。
    :param is_noop: 受理はするが「何も動いていない」段か (検出のみ・revert しない)。
    :param reason: revert の理由 (``""`` = 受理 / ``"unconverged"`` / ``"non_finite"`` /
        ``"worse"``)。**なぜ戻したか**を ledger に残せるようにする。
    """

    reverted: bool
    is_noop: bool
    reason: str


def decide_stage(
    previous: StageMetrics,
    trial: StageMetrics,
    *,
    worsen_eps: float = DEFAULT_WORSEN_EPS,
    unconverged: bool = False,
    detect_noop: bool = True,
) -> StageDecision:
    """段の試行結果を受理するか戻すかを決める。

    :param previous: 直前の**受理済み**状態の指標 (初段は ``rwp=inf``)。
    :param trial: この段を適用して精密化した結果の指標。
    :param worsen_eps: これを超える悪化を revert とみなす。
    :param unconverged: 収束判定に失敗した段か (GSAS の WS-1 ゲート)。Rwp が下がっていても
        受理しない — 収束していない値は「良くなった」証拠にならない。
    :param detect_noop: no-op 検出を行うか (GSAS 側は ``StabilityOptions.detect_noop_stages``
        で opt-in)。
    """
    if unconverged:
        return StageDecision(reverted=True, is_noop=False, reason="unconverged")
    if not math.isfinite(trial.rwp):
        return StageDecision(reverted=True, is_noop=False, reason="non_finite")
    if trial.rwp > previous.rwp + worsen_eps:
        return StageDecision(reverted=True, is_noop=False, reason="worse")
    return StageDecision(
        reverted=False, is_noop=_is_noop(previous, trial, detect_noop), reason=""
    )


def _is_noop(previous: StageMetrics, trial: StageMetrics, detect: bool) -> bool:
    """その段が「何もしていない」か (REQ-SAR-102)。

    条件は **``n_params`` が増えず、rwp と gof が直前段とビット同一**であること。GSAS-II の
    無言失敗 (`engine._capture_refine_status`)、実元素数を超えた固定ランクの段 (T1 実測)、
    プロファイル段が全ヒストグラムで除外される多相 TOF (T4 実測) がこのクラスに落ちる。

    非有限は判定しない — ``inf == inf`` を「ビット同一」と読むと初段の失敗を全部 no-op と
    誤報する (revert 経路が既に扱う別クラスの失敗である)。
    """
    if not detect:
        return False
    if not (math.isfinite(trial.rwp) and math.isfinite(previous.rwp)):
        return False
    return (
        trial.n_params <= previous.n_params
        and trial.rwp == previous.rwp
        and trial.gof == previous.gof
    )


def revert_reason(decision: StageDecision, *, cause: "str | None") -> "str | None":
    """段の revert 理由を返す (受理なら ``None``)。

    `decide_stage` は engine が rwp を inf に変換した**後**の指標しか見ないので、
    「バックエンドの失敗」と「物理ゲート違反」を ``non_finite`` 1 つに潰す。さらに収束判定は
    rwp より先に見られるので、ゲートが働いた段でも ``unconverged`` が返り得る。engine が inf 化の
    直前に控えた ``cause`` (`REVERT_CAUSES`) があれば**それを優先する** (rwp を inf にした直接の
    原因であり、テンプレートは相への帰属に使う)。原因を控えない経路 (``cause=None``) では
    `decide_stage` の理由をそのまま返し、理由を捏造しない。

    :param decision: `decide_stage` の判断。
    :param cause: engine が控えた inf 化の原因 (無ければ ``None``)。
    :raises ValueError: ``cause`` が語彙外 (理由で分岐する呼び手が別の手順に化けるのを防ぐ)。
    """
    if cause is not None and cause not in REVERT_CAUSES:
        raise ValueError(f"未知の revert 原因: {cause!r} (許容: {sorted(REVERT_CAUSES)})")
    if not decision.reverted:
        return None
    if cause is not None:
        return cause
    return decision.reason


def failed_stages(stage_results: "Sequence[StageResult]") -> "tuple[StageResult, ...]":
    """計算が成り立たずに revert された段 (`FAILED_STAGE_REASONS`)。「悪化した」段は含まない (#190)。"""
    return tuple(s for s in stage_results if s.revert_reason in FAILED_STAGE_REASONS)


def failed_stage_warnings(stage_results: "Sequence[StageResult]") -> "tuple[str, ...]":
    """失敗で revert した段の警告 (#190 / #292, 両エンジン共通)。

    失敗は不変条件どおり rwp=inf → revert に縮退するので、最終 Rwp からは「その段を入れたが
    効かなかった」としか見えない。系列・③ が見る ``validity.warnings`` に理由ごと載せる。
    """
    return tuple(
        f"段 '{s.label}' は失敗 ({s.revert_reason}) したため revert しました (この段の解放は結果に"
        "入っていません。error = バックエンドの失敗か段の組み立ての誤り・non_finite = Rwp が有限でない・"
        f"gate:* = 物理的でない状態): {s.note}"
        for s in failed_stages(stage_results)
    )


def cell_failure_phase(message: str) -> "tuple[bool, int | None]":
    """失敗文が格子の発散か、どの相か (相 id) を読む (#190)。

    :returns: ``(格子の発散か, 相 id)``。相を名指さない文は ``(True, None)``
    """
    found = _CELL_FAILURE.search(message)
    if found is None:
        return False, None
    return True, None if found[1] is None else int(found[1])


def next_cell_hold(
    free: "Sequence[int]",
    tried: "Sequence[Collection[int]]",
    failed: "Collection[int]",
    *,
    others_released: bool,
) -> "frozenset[int] | None":
    """格子の発散で失敗した段を、**どの相の格子を止めて**やり直すかを決める (#190)。

    発散は多くの場合 1 つの相 (量がほぼ 0 の相など) で起きる。全相の格子を止めると、決まるはずの
    主相の格子まで失うので、少ない相から順に試す。

    1. 名指された相があれば、いま止めている組にその相を足す
    2. 1 相ずつ ``free`` の順 (呼び手が相分率の小さい順に並べる)
    3. 全相

    :param free: この段で格子が自由な相の id
    :param tried: すでに試した組 (最後が直前の試行)
    :param failed: 直前の試行で発散したと分かっている相の id
    :param others_released: 段が格子のほかにも何かを解放するか。偽なら全相を止める組は出さない
        (その段ですることが無くなる)
    :returns: 次に止める組。試すものが無ければ ``None``
    """
    done = {frozenset(t) for t in tried}
    options: list[frozenset[int]] = []
    named = frozenset(failed) & frozenset(free)
    if named:
        options.append(frozenset(tried[-1] if tried else ()) | named)
    options.extend(frozenset({p}) for p in free)
    options.append(frozenset(free))
    for hold in options:
        if hold and hold not in done and (others_released or hold != frozenset(free)):
            return hold
    return None


def reverted_after_clamp(
    reverted: "Sequence[bool]", clamped: "Sequence[int]"
) -> "tuple[int, int] | None":
    """境界で変数が凍結された段の**直後からの全段**が revert されたか (#265)。

    1 段だけの revert は「その段が効かなかった」で普通に起きるので、2 段以上続いて段列の終わりまで
    達したときだけ報告する。Rwp には現れない (最後の受理段の値のまま) ので、これが無いと後の段の
    パラメータが出発値のまま残ったことに気付けない。

    :param reverted: 段ごとの revert の有無
    :param clamped: 境界の凍結を含んだまま受理された段の番号
    :returns: ``(最後に受理された段の番号, 続いた revert の数)``。該当しなければ ``None``
    """
    last = max((i for i, r in enumerate(reverted) if not r), default=None)
    if last is None or last not in clamped:
        return None
    tail = len(reverted) - 1 - last
    return (last, tail) if tail >= 2 else None


def should_refine_cell(
    refine_cell: bool, fraction: "float | None", threshold: "float | None"
) -> bool:
    """格子段で相の格子を解放するか (Issue #47 手動凍結 + Issue #80 分率連動の自動凍結)。

    ⚠ **`fraction`/`threshold` の basis は Scale を和 = 1 に正規化した相分率** (`phase_fractions`)
    であり、`phase_weight_fractions` (wt%) ではない。**答えは basis で割れる**: 実測
    K₂Mn[Fe(CN)₆] (cubic 1103.4 / tetra 517.8 amu) の `Scale {cubic .75, tetra .25}` は
    `wt% {cubic .865, tetra .135}` であり、`threshold=0.2` は **Scale では tetra を解放し wt% では
    凍結する**。出版値は wt% なので、閾値を wt% の直感で決めると静かに外れる。

    判定優先順位 (手動 > 自動 > 既定解放)。**両エンジンが同じ規則で判定する** (GSAS
    `engine._apply_stage` / TOPAS `topas.engine._auto_frozen_cells`):

    1. ``refine_cell=False`` (手動, Issue #47) は常に凍結 (**手動が自動に勝つ**)。
    2. ``threshold`` が ``None`` → 従来動作 (分率を見ず解放)。
    3. 分率が不明 (``fraction=None``) → **fail open** (凍結しない)。少数相と誤認して全相を
       凍結する事故を避ける。
    4. 分率が ``threshold`` 未満 → 凍結 (計量が近い相同士の相関による発散を防ぐ, Issue #80)。
    5. それ以外 (単相の分率 1.0 を含む) → 解放。
    """
    if not refine_cell:
        return False
    if threshold is None or fraction is None:
        return True
    return fraction >= threshold


def check_freeze_threshold(threshold: object) -> None:
    """``auto_freeze_minor_cells`` を精密化の前に検める (None か有限の数)。

    **bool を拒否する**: ``True`` は ``1.0`` と比べられ、多相の全相 (分率 < 1) を黙って凍結する
    — 「有効にする」つもりの真偽値が別の意味で効く。② `insitu_tools` は以前から拒否していたが、
    Python から runner を組む経路は素通りしていた。

    :raises TypeError: bool・数でない値
    :raises ValueError: 非有限の値
    """
    if threshold is None:
        return
    # numbers.Real: numpy のスカラー (np.float32 は float の子でない) も数として受ける。
    if isinstance(threshold, bool) or not isinstance(threshold, numbers.Real):
        raise TypeError(
            f"auto_freeze_minor_cells は相分率の閾値 (float, 例 0.2) か None です: {threshold!r}"
            " (真偽値は 1.0 と比べられ、多相の全相を凍結してしまうため受け付けません)"
        )
    if not math.isfinite(float(threshold)):
        raise ValueError(f"auto_freeze_minor_cells が有限の数ではありません: {threshold!r}")


def accepted_stage(result: "AutoRietveldResult | None") -> "StageResult | None":
    """**最後に受理された段** (revert されていない段) を返す。

    revert された段は gpx ごと巻き戻されているので、その段の未収束/母数は**最終状態の性質
    ではない**。最終 Rwp を作ったのは最後に受理された段である。1 段も受理されていない
    (全段 revert) 場合は None。
    """
    if result is None:
        return None
    for stage in reversed(result.stage_results):
        if not stage.reverted:
            return stage
    return None


def accepted_n_params(result: "AutoRietveldResult | None") -> int:
    """最終状態の母数 (最後に受理された段の ``n_params``)。受理段が無ければ 0。"""
    stage = accepted_stage(result)
    return 0 if stage is None else int(stage.n_params)
