"""M10 アンカー基準双方向 operando 解析のデータモデル (frozen dataclass, numpy-only)。

信頼できるフレーム (アンカー) を起点に両隣アンカーへ双方向で精密化し、区間ごとに IC (bic) で
最良経路を選ぶための不変値オブジェクト群。GSAS-II / pymatgen / MP に非依存の純データ層
(`extract`/`segment`/`select`/`engine` がこれを組み立てる)。

信頼性: 🔵 `docs/design/m10-anchored-operando/architecture.md` §2 / FR-330。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping

from ...autorietveld.model import CellEsd, PhaseSpec
from ..model import Cell, FrameRietveldResult

__all__ = [
    "AnchorConfig",
    "Anchor",
    "Segment",
    "SegmentPass",
    "CrossoverChoice",
]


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
    :param base_params: bic の n_params 推定のベース (背景/プロファイル/ゼロ等の非相パラメータ)。
    :param per_phase_params: bic の n_params 推定の 1 相あたりパラメータ数 (scale+格子+プロファイル概算)。
    :param require_bond_validity: crossover 選定に結合距離/配位数の妥当性を課すか (pymatgen 不在は自動 skip)。
    :param bond_tol_lo: 最近接結合距離の許容下限倍率 (共有結合半径和に対する)。
    :param bond_tol_hi: 最近接結合距離の許容上限倍率。
    :param hysteresis_frames: 相 death 判定のヒステリシス窓 (連続本数)。点滅抑制。
    :param max_workers: 互いに独立な精密化 (アンカーの確定・区間の前方/後方パス) を並列に回す本数
        (#249)。**TOPAS の runner だけが並列にできる** (他は逐次に落として警告; 結果は逐次と同じ)。
        既定 1 (逐次)。
    :param admissibility: パス比較の**前に**相ごとの admissibility を掛けるか (#290; 既定 True)。
        BIC は相を足せば背景の合わせ残しまで吸うので、物理的にありえない相 (nm 級の結晶子・
        格子の暴走・有意でない少数相) を含むパスを系統的に採る。満たさないフレームは比較から外し、
        どちらのパスも満たさないフレームは ``FrameRietveldResult.inadmissible`` で「収束せず」と
        明示する (黙って BIC 最良を採らない)。False で旧挙動。
    :param min_crystallite_size_nm: 結晶子サイズの下限 [nm] (既定 5.0)。これ未満の相を含むフレームは
        非許容。0 で無効。``PhaseSpec.fixed_crystallite_size_nm`` で利用者が固定した相は判定しない。
    :param max_cell_drift: 格子長 (a,b,c) の、**軸ごとに**区間を挟むアンカーの精密化格子の値の範囲
        [min, max] からの相対ずれの上限 (**分率**, 既定 0.05 = 5%)。0 で無効。片側区間 (端点) では出発アンカーだけが
        基準になる — 端点の先で格子が正当に 5% 以上動く系列はアンカーを足すか緩める。
    :param min_weight_fraction: 多相フレームで各相に要する**重量分率 (wt%, Scale ではない)** の下限
        (**分率で指定**: 既定 0.01 = 1 wt%; 1 以上は百分率の取り違えとして ValueError)。
        ``phase_weight_fractions`` を持たない相は判定しない。0 で無効。
    :param significance_sigma: 多相フレームで各相に要する有意性 ``wt > k·esd`` の k (既定 3.0)。
        esd が ``None`` (未決定) の相は下限だけで判定する。0 で無効。
    :param require_frame_validity: フレームの ``validity_passed`` も admissibility に含めるか
        (#210; 既定 False)。`check_validity` は格子を CIF 値と比べるので、operando で正当に
        伸縮したフレームまで落とす (``require_anchor_validity`` と同じ理由で既定は課さない)。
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
    base_params: int = 30
    per_phase_params: int = 12
    require_bond_validity: bool = False
    bond_tol_lo: float = 0.7
    bond_tol_hi: float = 1.3
    hysteresis_frames: int = 2
    max_workers: int = 1
    admissibility: bool = True
    min_crystallite_size_nm: float = 5.0
    max_cell_drift: float = 0.05
    min_weight_fraction: float = 0.01
    significance_sigma: float = 3.0
    require_frame_validity: bool = False

    def __post_init__(self) -> None:
        for name in ("admissibility", "require_frame_validity"):
            if not isinstance(getattr(self, name), bool):  # 文字列 "false" 等を真偽に読み替えない
                raise ValueError(f"AnchorConfig.{name} は真偽値である必要があります: {getattr(self, name)!r}")
        for name in ("min_crystallite_size_nm", "max_cell_drift", "min_weight_fraction",
                     "significance_sigma"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"AnchorConfig.{name} は数値である必要があります: {value!r}")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"AnchorConfig.{name} は 0 以上の有限値である必要があります: {value!r}")
        # 【百分率の取り違えを拒否】: 2 つとも**分率** (0.01 = 1 wt% / 0.05 = 5%)。1 以上は
        #   百分率で書いた可能性が高く、黙って受けると全多相フレーム (or 格子判定) が無効になる。
        for name in ("min_weight_fraction", "max_cell_drift"):
            value = getattr(self, name)
            if value >= 1.0:
                raise ValueError(
                    f"AnchorConfig.{name} は分率で指定します (例 0.01 = 1%; 百分率ではない): {value!r}"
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
        ``{"rwp_free", "rwp_constrained", "delta_rwp", "x_refined"|"x_model", "x_echem"}``。
        **x のキーは由来で変わる**: ``x_refined`` = A の占有率が実際に精密化された (esd 付き) /
        ``x_model`` = 占有率固定 (既定) の CIF 由来モデル値 — **x₀ 校正の根拠にならない**
        (校正提案は x_refined のときのみ出る)。x_XRD が算出不能なフレームでは x キー自体が
        欠落する。None = 未実施 (機能無効/多相/echem 範囲外/B の fix 計画が組めない)。
        ΔRwp 大 = 不可逆容量の疑い (提案≠適用)。
    :param gpx_path: 段階 B (アンカー確定) の精密化成果物パス ("" = 未保存)。アンカーフレームの
        成果物は Anchor 経由でしか出力フレームへ届かないための貫通フィールド
        (2026-08-20 規定「全解析で保存する」)。
    :param project_path: 同じく TOPAS の成果物ディレクトリ (#249; GSAS なら "")。
    :param backend: 段階 B を精密化したエンジン (#249; "" = 不明)。
    :param crystallite_size_nm: 相名→結晶子サイズ [nm] (段階 B 由来, #290)。アンカーフレーム自身の
        admissibility の入力。既定空 dict (取れない runner/スタブ)。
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
    crystallite_size_nm: Mapping[str, float] = field(default_factory=dict)

    @property
    def phase_names(self) -> tuple[str, ...]:
        return tuple(p.phase_name for p in self.phase_specs)

    @property
    def specs_by_name(self) -> dict[str, PhaseSpec]:
        """相名→PhaseSpec (admissibility・結合ゲートが共有する唯一の組み立て)。"""
        return {sp.phase_name: sp for sp in self.phase_specs}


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
    :param admissibility: 相ごとの admissibility (#290) の効き。``""`` = 未適用
        (`AnchorConfig.admissibility=False`) / ``"kept"`` = 採用経路に非許容フレームが無く、経路も
        変えていない / ``"moved"`` = 非許容フレームを避けて経路を変えた (``moved_frames``) /
        ``"unconverged"`` = 採用経路に非許容フレームが残った (``unconverged``)。``"unconverged"``
        でも ``moved_frames`` が非空なら経路は動いている。
    :param rejected: 区間で非許容だった候補フレーム (``{"frame", "direction", "reasons"}`` の列)。
        採られなかった側も含む — ③ が「なぜその相集合を採らなかったか」を検算する根拠。
    :param unconverged: **採用経路**で条件を満たさないフレーム → 理由 (「収束せず」)。前方/後方の
        両方とも非許容のフレームのほか、crossover が 1 回しか許されないため許容な側を採れなかった
        フレームも入る (後者は ``forced_frames``)。
    :param forced_frames: ``unconverged`` のうち**反対側のパスは許容だった**フレーム — crossover が
        1 回しか許されないため採れなかった。それ以外の ``unconverged`` は許容な fit が無い
        (両方向とも非許容、または片方向区間)。
    :param phase_onset_frames: 新相ごとの、この区間で記録する onset (#290)。``onset_frame`` から始まる
        後方採用のフレームのうち、使える (失敗でも「収束せず」でもない) かつ**その相の**分率 > 0 の
        最初のもの (None = 区間に無い)。admissibility=False では全相 ``onset_frame`` (旧挙動)。
        新相の無い区間 (相が消えるだけ) では空 — ``phase_onset_frame`` も None (``onset_frame`` は
        crossover の位置としては残る)。
        ``appearances`` は系列全体で最初の出現なので、先の区間で現れた相ではこれより早いことがある。
    :param moved_frames: admissibility が無ければ別の方向を採っていたフレーム (経路が動いた所)。
    :param directions: フレーム→採用した方向 (``"forward"`` / ``"backward"``)。`assemble_path` は
        これに従って組む (選定の判断を組立側で再導出しない)。空 (手で組んだ/旧版の選定) なら
        `assemble_path` は旧来の規則 (同一相集合は毎フレーム Rwp 最小) で組む。
    """

    crossover_frame: int | None
    total_bic: float
    onset_frame: int | None = None
    monotonic: bool = True
    reason: str = ""
    bond_gate: str = ""
    admissibility: str = ""
    # dict を含む欄は hash に入れない (frozen dataclass の hash 可能性を保つ; 等値比較には入る)
    rejected: tuple[Mapping[str, object], ...] = field(default=(), hash=False)
    unconverged: Mapping[int, tuple[str, ...]] = field(default_factory=dict, hash=False)
    moved_frames: tuple[int, ...] = ()
    directions: Mapping[int, str] = field(default_factory=dict, hash=False)
    forced_frames: tuple[int, ...] = ()
    phase_onset_frames: Mapping[str, int | None] = field(default_factory=dict, hash=False)

    @property
    def phase_onset_frame(self) -> int | None:
        """``phase_onset_frames`` の最小 (区間で最初に新相が記録されたフレーム; 無ければ None)。"""
        present = [j for j in self.phase_onset_frames.values() if j is not None]
        return min(present) if present else None

    @property
    def nofit_frames(self) -> tuple[int, ...]:
        """``unconverged`` のうち許容な fit が無い (両方向とも非許容、または片方向区間) フレーム。
        残り (``forced_frames``) は反対側が許容だったが crossover 1 回の制約で採れなかったもの。"""
        forced = set(self.forced_frames)
        return tuple(sorted(j for j in self.unconverged if j not in forced))
