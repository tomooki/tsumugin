"""M10 アンカー基準双方向 operando 解析のデータモデル (frozen dataclass, numpy-only)。

信頼できるフレーム (アンカー) を起点に両隣アンカーへ双方向で精密化し、区間ごとに IC (bic) で
最良経路を選ぶための不変値オブジェクト群。GSAS-II / pymatgen / MP に非依存の純データ層
(`extract`/`segment`/`select`/`engine` がこれを組み立てる)。

信頼性: 🔵 `docs/design/m10-anchored-operando/architecture.md` §2 / FR-330。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from ...autorietveld.model import CellEsd, PhaseSpec
from ..model import Cell, FrameRietveldResult

__all__ = [
    "AnchorConfig",
    "Anchor",
    "Segment",
    "SegmentPass",
    "CrossoverChoice",
]


#: `AnchorConfig.bic_params` の語彙 (#262)。
BIC_PARAMS = ("refined", "fixed")


@dataclass(frozen=True)
class AnchorConfig:
    """アンカー抽出・双方向解析・crossover 選定の設定。

    :param anchor_confidence_min: アンカー候補に要する合成信頼度の下限 (段階 A スクリーニング)。
    :param anchor_rwp_max: 確定アンカーに要する Rietveld Rwp の上限 (段階 B 確認)。
    :param require_anchor_validity: 確定アンカーに `check_validity` pass を要求するか。**既定 False** —
        `check_validity` は室温 CIF セルとの乖離を fail 判定するため、高温/時間系列では正当に格子が伸びた
        フレームを軒並み fail させ (M9 H1 と同根)、アンカーが取れず単一アンカーに縮退する (実測)。よって
        アンカーは Rwp + 信頼度で確定し、validity は既定で課さない。良い参照セルがある系のみ True。
    :param w_score: 信頼度合成の Dara スコア重み。
    :param w_margin: 信頼度合成のスコアマージン (top1−top2) 重み。
    :param w_strain: 信頼度合成の strain ペナルティ重み (小 strain=良)。
    :param w_unknown: 信頼度合成の未知相フラグ ペナルティ重み。
    :param margin_cap: スコアマージンの飽和上限 (これ以上のマージンは頭打ち)。
    :param bic_tie: crossover 選定で総 bic 同点とみなす許容差 (これ以内は単調性で tie-break)。
    :param bic_params: 相集合の比較に使う bic の母数 (#262)。``"refined"`` (既定) = 各フレームで
        **実際に精密化した変数の数** (``FrameRietveldResult.n_params``)。片側だけ段が revert されて共通の
        変数の数が違うときは多い方にそろえ、違う相の変数だけで差を付ける。区間に数の分からない fit が
        1 つでもあれば、その区間は両側とも固定母数へ落とし警告する。``"fixed"`` = 旧来の
        ``base_params + per_phase_params·相数``。**どちらで選んでも両方の ΔBIC が台帳に残る**。
    :param equalize_starts: 相集合が包含関係にある区間で、比較の前に**少ない相数の側を、多い側の解
        (格子と相分率) から余分な相を外して磨き直す**か (#262; 既定 True)。同じ相集合の中で bic が
        下がり、妥当性の合格を失わないときだけ差し替える。争点のフレームごとに精密化が 1 回増える。
    :param base_params: bic の n_params 推定のベース (背景/プロファイル/ゼロ等の非相パラメータ)。
    :param per_phase_params: bic の n_params 推定の 1 相あたりパラメータ数 (scale+格子+プロファイル概算)。
    :param require_bond_validity: crossover 選定に結合距離/配位数の妥当性を課すか (pymatgen 不在は自動 skip)。
    :param bond_tol_lo: 最近接結合距離の許容下限倍率 (共有結合半径和に対する)。
    :param bond_tol_hi: 最近接結合距離の許容上限倍率。
    :param hysteresis_frames: 相 death 判定のヒステリシス窓 (連続本数)。点滅抑制。
    :param max_workers: 互いに独立な精密化 (アンカーの確定・区間の前方/後方パス) を並列に回す本数
        (#249)。**TOPAS の runner だけが並列にできる** (他は逐次に落として警告; 結果は逐次と同じ)。
        既定 1 (逐次)。
    :param admissibility: パス比較の**前に**相ごとの admissibility を掛けるか (#290; **既定 False**
        — 実系列での検証を経て既定を決める)。BIC は相を足せば背景の合わせ残しまで吸うので、物理的に
        ありえない相 (nm 級の結晶子・格子の暴走・有意でない少数相) を含むパスを系統的に採る。True で、
        非許容なフレームを含む経路は許容な経路がある限り勝てず、どちらのパスも満たさないフレームは
        ``FrameRietveldResult.inadmissible`` で「収束せず」と明示する。False は経路の選定・組立・台帳が
        旧挙動とビット同一 (出力には ``crystallite_size_nm`` / 空の ``inadmissible`` の欄が増えるだけ)。
    :param min_crystallite_size_nm: 結晶子サイズの下限 [nm] (既定 5.0; 全相)。0 で無効。
        ``PhaseSpec.fixed_crystallite_size_nm`` で利用者が固定した相は判定しない。
    :param max_cell_drift: 格子長 (a,b,c) の、軸ごとに区間を挟むアンカーの値の範囲からの相対ずれの
        上限 (**分率**, 既定 0.05 = 5%)。0 で無効。
    :param min_weight_fraction: 区間の争点の相 (両アンカーに共通でない相) に要する**重量分率 (wt%,
        Scale ではない)** の下限 (**分率**, 既定 0.01 = 1 wt%)。0 で無効。
    :param significance_sigma: 争点の相に要する ``wt > k·esd`` の k (既定 3.0)。esd が無い相は下限だけ。
    :param require_frame_validity: フレームの ``validity_passed`` も admissibility に含めるか
        (#210; 既定 False)。`check_validity` は格子を CIF 値と比べるので operando では既定で課さない。
    :param max_abs_uiso: 原子の |Uiso| の上限 [Å²] (#210; 既定 10)。0 で無効。**発散した ADP** (その相は
        もう散乱していないのに、自由度だけで χ² を下げる) を外すためのもので、範囲外の検査ではない: 正しい解でも
        軽元素の Uiso は −0.35 まで外れ、無秩序な水を自由に精密化すると 3 まで上がる (実測)。発散は 10²–10¹² になる。
        ``admissibility=True`` で経路から外し、False でも発散した側が選ばれたら警告する。
    """

    anchor_confidence_min: float = 0.5
    anchor_rwp_max: float = 20.0
    require_anchor_validity: bool = False
    w_score: float = 1.0
    w_margin: float = 1.0
    w_strain: float = 2.0
    w_unknown: float = 0.5
    margin_cap: float = 0.5
    bic_tie: float = 2.0
    bic_params: str = "refined"
    equalize_starts: bool = True
    base_params: int = 30
    per_phase_params: int = 12
    require_bond_validity: bool = False
    bond_tol_lo: float = 0.7
    bond_tol_hi: float = 1.3
    hysteresis_frames: int = 2
    max_workers: int = 1
    admissibility: bool = False
    min_crystallite_size_nm: float = 5.0
    max_cell_drift: float = 0.05
    min_weight_fraction: float = 0.01
    significance_sigma: float = 3.0
    require_frame_validity: bool = False
    max_abs_uiso: float = 10.0

    def __post_init__(self) -> None:
        for name in ("min_crystallite_size_nm", "max_cell_drift", "min_weight_fraction",
                     "significance_sigma", "max_abs_uiso"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"AnchorConfig.{name} は数値である必要があります: {value!r}")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"AnchorConfig.{name} は 0 以上の有限値である必要があります: {value!r}")
        if self.bic_params not in BIC_PARAMS:
            raise ValueError(
                f"AnchorConfig.bic_params は {list(BIC_PARAMS)} のいずれか: {self.bic_params!r}"
            )
        if not isinstance(self.equalize_starts, bool):
            raise ValueError(
                f"AnchorConfig.equalize_starts は真偽値である必要があります: {self.equalize_starts!r}"
            )
        if isinstance(self.max_workers, bool) or not isinstance(self.max_workers, int):
            raise ValueError(f"AnchorConfig.max_workers は整数である必要があります: {self.max_workers!r}")
        if self.max_workers < 1:
            raise ValueError(f"AnchorConfig.max_workers は 1 以上である必要があります: {self.max_workers!r}")

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "AnchorConfig":
        """JSON 由来 dict から `AnchorConfig` を構成する (② `anchored_sequential` の JSON 経路)。

        **共有パーサ** `_config_spec.config_from_dict` に委譲する (`PhaseIdConfig.from_dict` と
        同一実装 — 二重実装を作らない)。空 dict は全既定。
        **未知キーは ValueError** — ③ (JSON しか送れない LLM) の typo を黙って無視すると、
        設定したつもりのツマミが効かず「呼べるが黙って間違う」を再導入するため (§4.5)。
        ② 側は ValueError を error dict へ縮退させる。

        **共有パーサへ移した際に閉じた穴**: 旧実装は bool フィールドを ``bool(value)`` で
        強制していたため、JSON 文字列 ``"false"`` が ``True`` になっていた
        (``require_bond_validity``/``require_anchor_validity`` は**③ の意図と逆**に効く)。
        ホワイトリスト切り詰め (`PhaseIdConfig` 側の穴) は元から無かったが、
        **型の黙った読み替え**という同型の縮退は持っていた。

        :raises ValueError: `data` が dict でない・AnchorConfig に無いキーを含む・
            値の型が不正なとき
        """
        from ..._config_spec import config_from_dict

        return config_from_dict(cls, data, spec_name="anchor_config")


@dataclass(frozen=True)
class AnchorSeed:
    """アンカー 1 枚の精密化を始める値 (#195)。

    アンカーは「隣のフレームの**結果**を使わずに決める」ことに意味があり、出発点を構造ファイルの格子に固定する
    必要は無い。格子が系列の中で数 % 動く系では、構造ファイルの格子から始めるとアンカーだけ別の解に落ち、
    そこから伸ばす区間が全部それを引き継ぐ。

    :param cells: 相名 → (a,b,c,α,β,γ)。書かない相は構造ファイルの格子から始める
    :param fractions: 相名 → 相分率 (**Scale 基準** = ``phase_fractions``。wt% ではない)。空なら等分から始める
    """

    cells: Mapping[str, Cell] = field(default_factory=dict, hash=False)
    fractions: Mapping[str, float] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        def number(what: str, v: object) -> float:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"anchor_seeds の {what} は有限の数である必要があります: {v!r}")
            return float(v)

        cells: dict[str, Cell] = {}
        for name, cell in dict(self.cells).items():
            if isinstance(cell, (str, bytes)) or len(cell) != 6:
                raise ValueError(f"anchor_seeds の格子は [a,b,c,α,β,γ] の 6 つの数です: {name}={cell!r}")
            six = tuple(number(f"格子 {name}", v) for v in cell)
            if min(six[:3]) <= 0 or not all(0.0 < v < 180.0 for v in six[3:]):
                raise ValueError(f"anchor_seeds の格子が成り立ちません: {name}={cell!r}")
            cells[str(name)] = six  # type: ignore[assignment]
        fractions = {str(k): number(f"相分率 {k}", v) for k, v in dict(self.fractions).items()}
        if len(fractions) == 1 and not any(fractions.values()):
            fractions = {}  # 単相のフレームの phase_fractions は {相: 0.0} で出る (比が無い) — 写しても種なしと同じ
        if any(v < 0 for v in fractions.values()) or (fractions and not any(fractions.values())):
            raise ValueError(f"anchor_seeds の相分率は 0 以上で、全部 0 にはできません: {fractions}")
        if not cells and not fractions:
            raise ValueError("anchor_seeds の行が空です (cells か fractions を書いてください)")
        object.__setattr__(self, "cells", cells)
        object.__setattr__(self, "fractions", fractions)

    @property
    def phases(self) -> frozenset[str]:
        return frozenset(self.cells) | frozenset(self.fractions)

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "AnchorSeed":
        """JSON の行 ``{"cells": {...}, "fractions": {...}}`` から作る。未知キーは ValueError。"""
        if not isinstance(data, Mapping):
            raise ValueError(f"anchor_seeds の行は辞書です: {data!r}")
        unknown = sorted(set(data) - {"cells", "fractions"})
        if unknown:
            raise ValueError(f"anchor_seeds に未知のキー {unknown} があります (使えるのは cells / fractions)")
        parts = {k: data.get(k) or {} for k in ("cells", "fractions")}
        for k, v in parts.items():
            if not isinstance(v, Mapping):
                raise ValueError(f"anchor_seeds の {k} は相名をキーにした辞書です: {v!r}")
        return cls(**parts)  # type: ignore[arg-type]


def check_anchor_seeds(
    seeds: "Mapping[int, AnchorSeed] | None", phase_sets: "Mapping[int, Iterable[str]]"
) -> None:
    """使われない種を拒む (綴り違いやフレーム番号の誤りで、黙って構造ファイルの格子から始めない)。

    :param phase_sets: アンカー候補のフレーム番号 → 相名
    :raises ValueError: アンカーでないフレーム・そのアンカーに無い相を指す種があるとき
    """
    stray = sorted(set(seeds or {}) - set(phase_sets))
    if stray:
        raise ValueError(
            f"anchor_seeds のフレーム {stray} はアンカーではありません (アンカー: {sorted(phase_sets)})"
        )
    for index, seed in (seeds or {}).items():
        unknown = sorted(seed.phases - set(phase_sets[index]))
        if unknown:
            raise ValueError(
                f"anchor_seeds のフレーム {index} の相 {unknown} は、そのアンカーの相集合"
                f" {sorted(phase_sets[index])} にありません"
            )
        missing = sorted(set(phase_sets[index]) - set(seed.fractions)) if seed.fractions else []
        if missing:  # 書かなかった相は既定の Scale から始まり、書いた値が意図した比にならない
            raise ValueError(
                f"anchor_seeds のフレーム {index} の相分率に {missing} がありません"
                " (相分率を渡すなら、そのアンカーの全相に書いてください)"
            )


@dataclass(frozen=True)
class Anchor:
    """確定アンカー — 双方向区間解析のウォームスタート種。

    :param frame_index: アンカーのフレーム番号 (0 始まり)
    :param axis_value: 軸値 (温度/時間, None 可)
    :param phase_specs: このアンカーで確定した相集合 (warm-start 用の構造仕様)
    :param refined_cells: 相名→精密化格子 (warm-start 初期値)
    :param rwp: 段階 B Rietveld の Rwp
    :param gof: 段階 B Rietveld の GOF
    :param phase_fractions: 相名→相分率 (段階 B 結果; 出力フレーム組立用)
    :param confidence: 段階 A 合成信頼度
    :param validity_passed: 物理妥当性ゲート合格か
    :param n_obs: 段階 B の観測点数 (bic 用)
    :param fallback: fallback アンカー (確定 0 個時の最小 Rwp フレーム) か
    :param phase_weight_fractions: 相名→重量分率 (段階 B `AutoRietveldResult.phase_weight_fractions`
        由来)。出力フレーム (`engine._anchor_frame_result`) に esd 付き出版値を運ぶための貫通フィールド。
        既定空 dict で後方互換。
    :param phase_weight_fraction_esd: 相名→重量分率 esd (段階 B 由来)。要素 ``None`` = 多相なのに
        この精密化から決まっていない (レビュー第6巡)・単相は ``0.0`` (自明)。既定空 dict。
    :param cell_esd: 相名→格子 esd (a,b,c,α,β,γ; 段階 B 由来)。要素 ``None`` = 格子を解放して
        いない (凍結セル/未精密化)。``0.0`` は対称拘束で厳密に固定。既定空 dict。
    :param alkali: FR-318 の alkali_* フィールド (`insitu.charge.alkali_fields` の出力を段階 B で
        事前計算した貫通 dict; `engine._anchor_frame_result` が FrameRietveldResult へ展開する)。
        既定空 dict (機能無効/後方互換)。
    :param ab_check: FR-318 アンカー A/B 検証 (REQ-318-006)。単相アンカーで
        制約なし (A=本アンカー) vs 占有率を echem 目標に凍結 (B) の 2 精密化を比較した
        ``{"rwp_free", "rwp_constrained", "delta_rwp", "x_refined"|"x_model"|"x_clamped", "x_echem"}``。
        **x のキーは由来で変わる**: ``x_refined`` = A の占有率が実際に精密化された (esd 付き) /
        ``x_model`` = 占有率固定 (既定) の CIF 由来モデル値 /
        ``x_clamped`` = 占有率が上下限で止まった境界値 — 後の 2 つは **x₀ 校正の根拠にならない**
        (校正提案は x_refined のときのみ出る)。x_XRD が算出不能なフレームでは x キー自体が
        欠落する。None = 未実施 (機能無効/多相/echem 範囲外/B の fix 計画が組めない)。
        ΔRwp 大 = 不可逆容量の疑い (提案≠適用)。
    :param gpx_path: 段階 B (アンカー確定) の精密化成果物パス ("" = 未保存)。アンカーフレームの
        成果物は Anchor 経由でしか出力フレームへ届かないための貫通フィールド
        (2026-08-20 規定「全解析で保存する」)。
    :param project_path: 同じく TOPAS の成果物ディレクトリ (#249; GSAS なら "")。
    :param backend: 段階 B を精密化したエンジン (#249; "" = 不明)。
    :param exported_cifs: 段階 B の精密化後の構造 (相名 → CIF パス, #294; 空 = 書き出していない)。
    :param fit_pattern_paths: 段階 B の計算パターン (ヒストグラム順, #294)。
    :param crystallite_size_nm: 相名→結晶子サイズ [nm] (段階 B 由来, #290)。アンカーフレーム自身の
        admissibility の入力。既定空 dict (取れない runner/スタブ)。
    :param n_params: 段階 B で実際に精密化した変数の数 (#262; 0 = 不明)。
    :param phase_n_params: そのうち相ごとの数 (相分率を除く)。
    :param phase_n_clamped: 上下限で止まって変数から外れた、相ごとの数。
    :param atom_occupancy: 段階 B の占有率 (#193)。以下 ``atom_*`` / ``clamped_atom_params`` は
        `FrameRietveldResult` の同名フィールドへの貫通 (意味は同じ)。``validity_failures`` (#210) と
        ``rwp_included`` (#192) も同じ。
    """

    frame_index: int
    axis_value: float | None
    phase_specs: tuple[PhaseSpec, ...]
    refined_cells: Mapping[str, Cell]
    rwp: float
    gof: float
    phase_fractions: Mapping[str, float] = field(default_factory=dict)
    confidence: float = 0.0
    validity_passed: bool = True
    n_obs: int = 0
    fallback: bool = False
    phase_weight_fractions: Mapping[str, float] = field(default_factory=dict)
    phase_weight_fraction_esd: Mapping[str, float | None] = field(default_factory=dict)
    cell_esd: Mapping[str, CellEsd] = field(default_factory=dict)
    alkali: Mapping[str, object] = field(default_factory=dict)
    ab_check: Mapping[str, float] | None = None
    gpx_path: str = ""
    project_path: str = ""
    backend: str = ""
    exported_cifs: Mapping[str, str] = field(default_factory=dict)
    fit_pattern_paths: tuple[str, ...] = ()
    crystallite_size_nm: Mapping[str, float] = field(default_factory=dict)
    n_params: int = 0
    phase_n_params: Mapping[str, int] = field(default_factory=dict)
    phase_n_clamped: Mapping[str, int] = field(default_factory=dict)
    atom_occupancy: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    atom_occupancy_esd: Mapping[str, Mapping[str, float | None]] = field(default_factory=dict)
    atom_uiso: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    atom_uiso_esd: Mapping[str, Mapping[str, float | None]] = field(default_factory=dict)
    clamped_atom_params: tuple[str, ...] | None = None
    validity_failures: tuple[str, ...] = ()
    rwp_included: "float | None" = None
    seeded: bool = False  # 出発値を指定されたか (#195; `AnchorSeed`)

    @property
    def phase_names(self) -> tuple[str, ...]:
        return tuple(p.phase_name for p in self.phase_specs)


@dataclass(frozen=True)
class Segment:
    """隣接アンカー対で挟まれた区間 (内側フレームを双方向解析する)。

    :param left: 左アンカー (先頭端点区間では None)
    :param right: 右アンカー (末尾端点区間では None)
    :param frame_indices: 内側フレーム番号 (アンカーフレームを除く, 昇順)
    :param one_sided: 片側のみ (端点区間) か。True なら bracket があるアンカー側のみで解析
    """

    left: Anchor | None
    right: Anchor | None
    frame_indices: tuple[int, ...]
    one_sided: bool = False


@dataclass(frozen=True)
class SegmentPass:
    """区間の 1 方向 (前方 or 後方) パスの結果。

    :param direction: "forward" (L→R) または "backward" (R→L)
    :param results: 内側フレーム番号→精密化結果 (この方向で解いたもの)
    """

    direction: str
    results: Mapping[int, FrameRietveldResult] = field(default_factory=dict)


@dataclass(frozen=True)
class CrossoverChoice:
    """区間の経路選定結果 (前方/後方のどこで切り替えるか)。

    :param crossover_frame: L..k を前方採用・k+1..R を後方採用の k (相集合同一の毎フレーム選定は None)
    :param total_bic: 採用経路の区間総 bic (相集合同一区間は Rwp 和を格納)
    :param onset_frame: 相集合変化を伴う場合の新相 onset フレーム (無ければ None)
    :param monotonic: 採用経路の新相分率が単調か
    :param reason: 選定方式 ("bic_crossover" / "rwp_per_frame" / "single_direction")
    :param bond_gate: FR-335 結合距離/配位数ゲートの適用結果。``""`` = 未適用
        (`require_bond_validity=False` / 異相集合 crossover 以外) / ``"kept"`` = bic 最良が
        既に結合妥当 / ``"moved"`` = 僅差帯で結合妥当な候補へ crossover を移した /
        ``"no_valid_candidate"`` = 僅差帯の全候補が結合不当だったため bic 最良を保持
        (**黙って不当経路を採らず ③ に疑う手掛かりを残す**)。
    :param admissibility: 相ごとの admissibility (#290) の効き。``""`` = 未適用 (既定 OFF) /
        ``"kept"`` = 採用経路に非許容フレームが無い / ``"unconverged"`` = 採用経路に非許容フレームが
        残った (``unconverged`` に列挙)。
    :param rejected: 区間で非許容だった候補フレーム (``{"frame", "direction", "reasons"}`` の列)。
        採られなかった側も含む — ③ が「なぜその相集合を採らなかったか」を検算する根拠。
    :param unconverged: **採用経路**で条件を満たさないフレーム → 理由 (「収束せず」)。
    :param bic_basis: bic の母数に実際に使った数え方 (#262; ``"refined"`` / ``"fixed"``)。
        bic で比べていない区間 (``rwp_per_frame``) と空の区間では ``""``。
    :param delta_bic: 異相集合の区間のフレームごとの ΔBIC = **後方 − 前方** (負 = 後方が良い)。
        ``{"frame", "refined", "fixed", "refined_uncorrected", "n_params_forward", "n_params_backward", "n_charged_forward",
        "n_charged_backward"}`` の列。``n_params_*`` = 実際の変数の数、``n_charged_*`` = 罰に使った数
        (共通の変数の数をそろえた後; `select.charged_params`)。``refined_uncorrected`` =
        実際の数のまま罰した差 (``refined`` と符号が違えば、採否が片側だけの段の revert に依る)。選択に使わなかった
        数え方の値も残す。片側の失敗・母数の不明で差が定まらないものは ``None``。
    """

    crossover_frame: int | None
    total_bic: float
    onset_frame: int | None = None
    monotonic: bool = True
    reason: str = ""
    bond_gate: str = ""
    admissibility: str = ""
    # dict を含む欄は hash に入れない (frozen dataclass の hash 可能性を保つ)
    rejected: tuple[Mapping[str, object], ...] = field(default=(), hash=False)
    unconverged: Mapping[int, tuple[str, ...]] = field(default_factory=dict, hash=False)
    bic_basis: str = ""
    delta_bic: tuple[Mapping[str, object], ...] = field(default=(), hash=False)
