"""M9 高温 in situ 逐次 Rietveld の入出力データモデル (frozen dataclass, numpy-only)。

温度/時間系列の各フレームの精密化結果 (`FrameRietveldResult`)、系列全体の結果
(`SequentialRietveldResult`)、系列途中で自動同定・追加された相の記録 (`PhaseAppearance`)、
逐次エンジンの設定 (`SequentialConfig` / `PhaseIdConfig`) を提供する。GSAS-II / MP に非依存の
純データ層 (engine が GSAS を遅延 import で駆動し、この層を組み立てる)。

信頼性: 🔵 architecture.md §2–3。M7 `autorietveld.model` の系列版。
"""

from __future__ import annotations

import functools
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Mapping

from ..autorietveld.absorption import AbsorberLayer
from ..autorietveld.model import CellEsd

if TYPE_CHECKING:
    from ..autorietveld.residual_report import ResidualReport
    from ..operando.coulometry import MobileSiteSpec

# 相ごとの格子: (a, b, c, α, β, γ)
Cell = tuple[float, float, float, float, float, float]

#: 相分率系列の基準。``"scale"`` = HAP Scale の正規化値 (相対比較・診断用)、
#: ``"weight"`` = 重量 (質量) 分率 (**定量相分析の出版値**)。
FractionBasis = Literal["scale", "weight"]


class FractionBasisUnavailableError(ValueError):
    """要求した基準の相分率が系列に無いことを示す (**Scale への暗黙フォールバック禁止**)。

    ``fraction_series(basis="weight")`` が重量分率を持たないフレームに当たったときに送出する。
    **黙って Scale を返してはならない**: 呼び出し側は「重量分率を要求して受け取った」と信じた
    まま Scale の数字を出版する — それが Issue #96 レビュー第4巡 HIGH の実害そのものである
    (実測 K₂Mn[Fe(CN)₆]: Scale 由来の midpoint 9.515 h は、同じ fit の wt% では**転移なし**)。

    「転移なし」へ縮退するのも同様に禁止 — 本物の「転移なし」と区別が付かなくなる。

    ② (MCP) はこれを捕捉して ``{"error", "error_type"}`` dict へ縮退すること (③ は LLM なので
    例外は回復不能なハード失敗になる)。
    """


# 【0.0 埋めの意味論】: `fraction_series` は当該相を持たないフレームを 0.0 で埋める。これは
#   「その相は相集合に無い = 寄与 0」という**測定に基づく主張**であり妥当。一方、重量分率 dict
#   そのものが空のフレームは「重量分率を**算出していない**」であって「0 wt%」ではない
#   (`engine._publication_of` と同じ規律)。両者を混同すると測定していない値を出版してしまう。


#: 電気化学制約のモード (FR-318, docs/design/charge-constrained-rietveld/architecture.md)。
#: ``diagnose`` (既定) = 制約なし・x_XRD vs x_echem 乖離を出力 / ``soft`` = ChemComp restraint /
#: ``fix`` = 占有率を目標に凍結 / ``lock_fractions`` = 相分率を相間 EqnConstr で拘束
#: (2 相では分率が完全決定され XRD は分率に寄与しなくなる — 明示 opt-in・第3層判断)。
CONSTRAINT_MODES: tuple[str, ...] = ("diagnose", "soft", "fix", "lock_fractions")


@dataclass(frozen=True)
class TargetComposition:
    """1 フレームの総アルカリ量目標 (FR-318 / REQ-318-003, 004)。

    per-frame 値は runner が受け取る :class:`FrameSpec` に載せる (第 5 runner 引数を作らない —
    ``_warmstart.call_runner`` を迂回する bare ``runner(...)`` 経路でも欠落しない設計)。

    :param total: 式単位あたり総アルカリ量目標 x_total(t) (`operando.coulometry.alkali_targets` の出力)
    :param per_phase: 相名→式単位あたりアルカリ量 x_i (アンカー精密化由来; 多相で使用。単相は {})
    :param mode: 制約モード (:data:`CONSTRAINT_MODES`)。既定 ``diagnose``
    :param esd: soft restraint の esd / 乖離判定の許容差
    """

    total: float
    per_phase: Mapping[str, float] = field(default_factory=dict)
    mode: str = "diagnose"
    esd: float = 0.05

    def __post_init__(self) -> None:
        if self.mode not in CONSTRAINT_MODES:
            raise ValueError(f"mode は {CONSTRAINT_MODES} のいずれか: {self.mode!r}")

    def __hash__(self) -> int:
        # per_phase が dict のため自動生成 __hash__ は TypeError になる。FrameSpec は値ハッシュで
        # dict キーに使われる (mcp.anchor_tools._make_identifier の位置解決) ので、__eq__ と整合する
        # 明示 __hash__ が必須 (等価な per_phase ⇒ ソート済み items も等価)。
        return hash((self.total, tuple(sorted(self.per_phase.items())), self.mode, self.esd))

    def to_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "per_phase": dict(self.per_phase),
            "mode": self.mode,
            "esd": self.esd,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "TargetComposition":
        return cls(
            total=float(d["total"]),  # type: ignore[arg-type]
            per_phase={str(k): float(v) for k, v in (d.get("per_phase") or {}).items()},  # type: ignore[union-attr]
            mode=str(d.get("mode", "diagnose")),
            esd=float(d.get("esd", 0.05)),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class FrameSpec:
    """系列 1 フレームの入力仕様 (観測データ 1 本 + 軸値)。

    :param data_path: 観測データファイル (.xrdml/.fxye/.xye/.gsa 等)
    :param axis_value: フレーム軸値 (温度 K または時間)。None なら index 軸
    :param data_format: GSAS-II importer 種別 ("XRDML"/"FXYE"/"GSAS"/"XYE")
    :param two_theta_limits: このフレームの精密化レンジ (None なら系列既定/全域)
    :param excluded_regions: 使用域内部で除外する 2θ 区間の列 (Issue #53)。寄生線/アーチファクト等を
        事前マスクなしに除外したい場合に用いる (`autorietveld.model.HistogramSpec.excluded_regions`
        と同義)。既定 () (除外なし; 後方互換)。
    :param label: 人間可読ラベル (既定はファイル名)
    :param absorber_layers: 固定吸収体レイヤー (operando セルの電解液層・窓材, Issue #54)。
        `make_gsas_runner` が構築する `HistogramSpec.absorber_layers` へそのまま引き継がれる。
        既定 () (補正なし; 後方互換)。
    :param target_composition: このフレームの総アルカリ量目標 (FR-318)。None = 制約/診断なし
        (echem 範囲外フレームは None にすること — 範囲外の外挿値で拘束しない)。
    """

    data_path: str
    axis_value: float | None = None
    data_format: str = "XRDML"
    two_theta_limits: tuple[float, float] | None = None
    excluded_regions: tuple[tuple[float, float], ...] = ()
    label: str = ""
    absorber_layers: tuple[AbsorberLayer, ...] = ()
    target_composition: TargetComposition | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "data_path": self.data_path,
            "axis_value": self.axis_value,
            "data_format": self.data_format,
            "two_theta_limits": list(self.two_theta_limits)
            if self.two_theta_limits is not None
            else None,
            "excluded_regions": [list(r) for r in self.excluded_regions]
            if self.excluded_regions
            else [],
            "label": self.label,
            "absorber_layers": [layer.to_dict() for layer in self.absorber_layers],
            "target_composition": self.target_composition.to_dict()
            if self.target_composition is not None
            else None,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "FrameSpec":
        limits = d.get("two_theta_limits")
        tc = d.get("target_composition")
        return cls(
            data_path=str(d["data_path"]),
            axis_value=d.get("axis_value"),  # type: ignore[arg-type]
            data_format=str(d.get("data_format", "XRDML")),
            two_theta_limits=(float(limits[0]), float(limits[1])) if limits is not None else None,
            excluded_regions=tuple(
                (float(r[0]), float(r[1])) for r in (d.get("excluded_regions") or ())
            ),
            label=str(d.get("label", "")),
            absorber_layers=tuple(
                AbsorberLayer.from_dict(x) for x in (d.get("absorber_layers") or ())  # type: ignore[arg-type]
            ),
            target_composition=TargetComposition.from_dict(tc) if tc is not None else None,  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class PhaseIdConfig:
    """系列途中の新相自動同定の設定。

    :param elements: 相同定に許す元素系 (既知相の元素 + 想定元素)。空なら同定を行わない
    :param frac_min: 新相の採用に要する最小相分率 (受理基準①)。⚠ **basis は `phase_fractions`
        (= HAP Scale の Σ=1 正規化値) であり `phase_weight_fractions` (wt%) ではない**
        (`engine._accept_new_phase` が `AutoRietveldResult.phase_fractions` と比較する)。
        質量の重い相ほど Scale は wt% より小さく出るため、wt% の直感で決めた下限は
        **同じ精密化で別の答えを出す** (`autorietveld.engine._should_refine_cell` の警告と同型)
    :param rwp_eps: 新相採用に要する最小 Rwp 改善 (受理基準②, %ポイント)
    :param top_k: 各変化点で試す候補相の数 (Dara ランキング上位)
    :param hull_cutoff_ev: MP 安定性フィルタ (energy above hull, eV/atom)
    :param subtract_bg: 残差ピーク抽出前に背景減算 (SNIP) するか
    :param trigger_rwp_ratio: 相同定を試みる Rwp 相対ジャンプ閾値。現フレーム Rwp が
        (系列内最小 Rwp × 本比) を超えたら (変化点発火に加えて) 新相探索を試みる。短系列で変化点窓の
        warm-up 前でも新相出現を捉えるための頑健トリガ (採否は受理基準が担保)。
    :param refine_new_phase_cell: 新相の**異方的**格子を 異方セルプリアラインで補正するか (Issue #20)。
        MP(DFT)構造は格子が軸別にずれ (CaTeO3 delta で c +3.4%)、等方 strain では吸収できず Rietveld
        収束半径外で追えない。True で物質化 CIF を観測へ整合させた異方セルに置換してから精密化に渡す。
    :param wavelength: プリアラインの線源波長 (Å)。既定 Cu Kα1。放射光/中性子系列では実波長を指定。
    :param rerank_top_k: >0 で相同定の上位 K 候補を異方格子整合で再スコアする (Issue #20 hybrid)。
        等方整合が DFT の軸別誤差で正解相を top_k から落とすのを防ぐ。既定 5 (0 で無効)。
    :param min_rwp_gain: 新相受理に要する**相対** Rwp 改善 (0.01=1%)。転移域では旧相単独 fit が
        既に高 Rwp のため絶対差でなく相対改善で判定する。junk 候補は Rwp が下がらず (or 悪化) 弾かれる。
    :param require_validity: 受理に全相の物理妥当性 (`check_validity`) を要求するか。転移域では旧相
        (alpha) のセルが急変して妥当性 fail し**新相 delta を巻き添えで弾く**ため既定 False。代わりに
        新相セルの健全性 (軸長 >1Å = 非崩壊) のみを必須ガードにする (③ 受理閾値, 実データで確認)。
    :param require_full_element_system: 新相候補を**全元素系 (elements すべてを含む) 相**に限定するか
        (③ 化学ガード)。相転移は骨格元素を保存するため、元素部分集合の単純相 (元素 Ca・O₂・CaO 等) が
        少数相パターンに偶然マッチし上位化するのを防ぐ (実測: Ca-Te-O 三元限定で delta が frame90 #33→#1)。
        既定 True。副生成物 (二元分解相等) を許すなら False。
    :param snr_trigger: 残差 S/N トリガの閾値 (2相目追加判定)。既存相 fit の残差に、計数統計ノイズを
        超える未説明ピーク (S/N ≥ 本値) があれば新相探索を発火する。恣意的な Rwp 比でなくノイズ基準で
        「本物の未説明反射」を検出する (F 検定同型)。既定 20.0 (0 で無効)。**注意: この閾値は既知相の
        モデル品質に依存しデータセット固有** — 実測 CaTeO3 で純 alpha (新相なし) の残差でも profile/選択
        配向/水素の未モデル分で ~17σ のピークが出るため、8 では常時発火する。純 alpha 17σ vs delta 萌芽
        35σ の間の 20 に校正。理想的には well-fit 基準フレームの残差 S/N 比 or エージェント/人間が設定する
        (3 層の判断層)。GSAS 残差が無い runner (テストスタブ等) では無効化される。
    :param max_new_phases: 系列全体で追加する新相数の上限 (0 で無制限)。**通常は不要** — S/N トリガの
        moved 抑制 (空振り後は残差が動くまで再探索しない) が無駄試行を自己抑制するため。想定相数が厳密に
        既知で、かつ探索を確実に打ち切りたい場合のみのオプション escape hatch。
    :param bic_acceptance: 単一フレームの新相受理を **bic モデル選択** で判定するか (**既定 False**)。
        `bic = gof²·(n_obs−n_params) + n_params·ln(n_obs)`, n_params = base + per_phase·相数、trial_bic <
        base_bic で採用。**ベンチマーク結論 (Issue #23 層1)**: 粉末パターンは n_obs~数千と大きく、相追加の
        パラメータ罰 (~91) が chi2 改善スケール (~数百〜千) に対し微小なため、bic は forward-pass では
        `min_rwp_gain` より**寛容**で偽相 (大分率で Rwp を下げる Ca3TeO6 等) も採ってしまい過剰適合ガードに
        ならない。よって forward-pass は既定で相対 Rwp を用いる。bic の実効は**相集合が違う区間比較**
        (M10 anchor crossover, パラメータ罰がフレーム跨ぎで累積) にあり、そこでは既定 on。小 n_obs や
        原理的判定が要る時のみ本フラグを True。frac/セル/妥当性ガードは両方式で共通。
    :param bic_base_params: bic の非相パラメータ数 (背景/プロファイル/ゼロ等)。
    :param min_identify_score: 候補を**試行精密化に回すために要する同定スコアの下限**
        (Dara スコア; 既定 0.0 = 正のスコアを要求)。負のスコアは「その候補を入れると未説明強度が
        むしろ増える」= 残差を説明していない、という意味なので、Rietveld を回すまでもなく落とす。
        **必要な理由**: 受理後の選択は「受理基準を満たす中で最小 Rwp」だが、Rwp は母数増で必ず
        下がるため、大分率を取って残差を舐める偽相が正解相に勝ちうる (実測: Ca-Te-O 系で Dara
        スコア負の Ca3TeO6/CaTe3O8 が delta CaTeO3 に勝った)。相数を Rwp で決めない CLAUDE.md の
        規律を**候補選択にも**適用する。``None`` で無効 (従来動作)。スコアを持たない候補
        (メタに ``dara_score`` が無い供給元/スタブ) は fail open で通す。
    :param bic_per_phase_params: bic の 1 相あたりパラメータ数 (scale+格子+プロファイル概算)。
    :param warm_start_known_phases: 新相探索で現行相集合を `identify_pattern(known_phases=)` に渡し
        **先に残差から減算**してから新相を探すか (operando 一本化 B)。CIF 素の (DFT/物質化時) 格子でなく
        現フレームの精密化格子で減算するため残差がクリーンになり、少数新相の検出感度が上がる
        (M11 の「減算前ピーク整合」の operando 版)。変換不能 (pymatgen 不在 / CIF 読込失敗 / スタブ
        finder の擬似パス) は空集合へ縮退し、静的同定 (identify-all-then-exclude) に安全フォールバック
        する。既定 True。カスタム finder はこの引数を無視してよい (後方互換の既定 ())。

        ⚠ **本フラグが制御するのは「同定戦略 A/B」だけである** (Issue #20 続きで範囲を分離)。
        現行相を `ReferencePhase` に変換 (`phasespec_to_reference`) して finder へ渡す処理自体は
        **フラグと無関係に常に行う** — その参照ピーク列には 2 つの用途があり、
        (a) 同定時の残差減算 (= 本フラグが制御する A/B) と、
        (b) **異方セルプリアラインの整合先** (`phaseid.make_residual_cell_refiner`) で、
        (b) は「モデルの格子をどう決めるか」の話なので同定戦略とは独立に必要。分離しないと
        A (``False``) は整合先を作れず**セル補正を丸ごと諦める** (実測 CaTeO3 frame180 で二相
        Rwp 10.65 → 32.24 相当の劣化)。契約は
        `tests/insitu/test_engine.py::test_warm_start_disabled_still_supplies_known_phases_to_finder`
        が固定する。
    """

    elements: tuple[str, ...] = ()
    frac_min: float = 0.02
    rwp_eps: float = 1e-6
    top_k: int = 1
    hull_cutoff_ev: float | None = 0.1
    subtract_bg: bool = True
    trigger_rwp_ratio: float = 1.25
    refine_new_phase_cell: bool = True
    wavelength: float = 1.5406
    rerank_top_k: int = 5
    min_rwp_gain: float = 0.01
    require_validity: bool = False
    require_full_element_system: bool = True
    snr_trigger: float = 20.0
    max_new_phases: int = 0
    bic_acceptance: bool = False
    bic_base_params: int = 30
    bic_per_phase_params: int = 12
    warm_start_known_phases: bool = True
    min_identify_score: "float | None" = 0.0

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "PhaseIdConfig":
        """JSON 由来 dict から `PhaseIdConfig` を構成する (② `sequential_rietveld` の JSON 経路)。

        **共有パーサ** `_config_spec.config_from_dict` に委譲する (`AnchorConfig.from_dict` と
        同一実装 — 二重実装を作らない)。フィールド駆動なので、本 dataclass に足したフィールドは
        追加の配線なしに ② から届く。

        **なぜ classmethod にしたか**: 以前 ② は 7 キーの手書きホワイトリストで本 dataclass を
        組んでおり、残り 12 フィールド (``wavelength``・``refine_new_phase_cell``・
        ``min_rwp_gain``・``require_validity``・``require_full_element_system``・``snr_trigger``・
        ``max_new_phases``・``bic_*``・``rerank_top_k``・``warm_start_known_phases``) は
        **③ にとって存在しなかった** (Issue #97 の「①実装済 + green ≠ ③ が到達できる」型)。
        とりわけ ``wavelength`` の既定は Cu Kα1 なので、放射光/中性子系列は黙って誤った波長で
        プリアライン/再スコアしていた。

        :raises ValueError: dict でない・未知キー (typo)・値の型が不正なとき
            (② はこれを ``{"error", "error_type"}`` dict へ縮退させる)
        """
        from .._config_spec import config_from_dict

        return config_from_dict(cls, data, spec_name="phase_id")

    @property
    def enabled(self) -> bool:
        return bool(self.elements)


@dataclass(frozen=True)
class ChargeConstraintConfig:
    """電気化学制約の系列レベル設定 (FR-318 / REQ-318-002〜008)。

    per-frame の目標値は :class:`TargetComposition` (FrameSpec 搭載) が持ち、本設定は
    系列を通して不変の定数 (サイト仕様・Z・式量・モード・閾値) を持つ。

    :param mobile_sites: 相ごとの可動イオンサイト仕様 (`operando.coulometry.MobileSiteSpec`,
        複数元素合算対応)。**空なら機能全体が無効** (後方互換)。
    :param z_formula: 相名→セルあたり式単位数 Z。GSAS 原子行から自動抽出した値と照合され、
        不一致は警告される (REQ-318-008)
    :param formula_weights: 相名→式量 FW [g/mol]。x_XRD のモル平均換算に使う
        (**FW で割る — セル質量ではない**; `x_xrd_from_weight_fractions`)
    :param mode: 既定の制約モード (:data:`CONSTRAINT_MODES`)。⚠ **本フィールドを読むのは
        ② の spec ビルダーだけ** (`_apply_charge_constraint_spec` が各フレームの
        ``TargetComposition.mode`` に押印する)。`plan_frame_constraint` は ``tc.mode`` のみを
        見るため、① を直接呼ぶ場合は **TargetComposition 側に mode を設定すること**
        (ここに fix を書いても tc が既定 diagnose なら diagnose になる)。既定 ``diagnose``
    :param esd: soft restraint の既定 esd
    :param anchor_ab_threshold: アンカー A/B (制約有無) の ΔRwp 警告閾値 [%ポイント]
        (REQ-318-006。超過で不可逆容量疑いの警告 + x₀ 校正の提案)
    :param restraint_weight: soft モード (ChemComp) の相単位 wtFactor
    :param base_occupancies: 相名→{原子ラベル→基準占有率}。目標 x を占有率へ配分するときの
        既存比 (Na:K 等) の源 (`occupancies_for_content` の base)。空なら均等配分。
        アンカー精密化の `atom_occupancy` を渡すのが推奨 (REQ-318-002 の x₀ 導出結果)
    """

    mobile_sites: tuple["MobileSiteSpec", ...] = ()
    z_formula: Mapping[str, float] = field(default_factory=dict)
    formula_weights: Mapping[str, float] = field(default_factory=dict)
    mode: str = "diagnose"
    esd: float = 0.05
    anchor_ab_threshold: float = 1.0
    restraint_weight: float = 1000.0
    base_occupancies: Mapping[str, Mapping[str, float]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.mode not in CONSTRAINT_MODES:
            raise ValueError(f"mode は {CONSTRAINT_MODES} のいずれか: {self.mode!r}")

    @property
    def enabled(self) -> bool:
        return bool(self.mobile_sites)

    def to_dict(self) -> dict[str, object]:
        return {
            "mobile_sites": [s.to_dict() for s in self.mobile_sites],
            "z_formula": dict(self.z_formula),
            "formula_weights": dict(self.formula_weights),
            "mode": self.mode,
            "esd": self.esd,
            "anchor_ab_threshold": self.anchor_ab_threshold,
            "restraint_weight": self.restraint_weight,
            "base_occupancies": {k: dict(v) for k, v in self.base_occupancies.items()},
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "ChargeConstraintConfig":
        from ..operando.coulometry import MobileSiteSpec

        return cls(
            mobile_sites=tuple(
                MobileSiteSpec.from_dict(x) for x in (d.get("mobile_sites") or ())  # type: ignore[arg-type]
            ),
            z_formula={str(k): float(v) for k, v in (d.get("z_formula") or {}).items()},  # type: ignore[union-attr]
            formula_weights={
                str(k): float(v)
                for k, v in (d.get("formula_weights") or {}).items()  # type: ignore[union-attr]
            },
            mode=str(d.get("mode", "diagnose")),
            esd=float(d.get("esd", 0.05)),  # type: ignore[arg-type]
            anchor_ab_threshold=float(d.get("anchor_ab_threshold", 1.0)),  # type: ignore[arg-type]
            restraint_weight=float(d.get("restraint_weight", 1000.0)),  # type: ignore[arg-type]
            base_occupancies={
                str(k): {str(a): float(x) for a, x in v.items()}
                for k, v in (d.get("base_occupancies") or {}).items()  # type: ignore[union-attr]
            },
        )


@dataclass(frozen=True)
class SequentialConfig:
    """逐次精密化エンジンの設定。

    :param warm_start: 直前フレームの精密化格子を次フレームの初期格子に引き継ぐか
    :param two_theta_limits: 全フレーム共通の精密化レンジ (フレーム個別指定が優先)
    :param max_frames: 先頭から解析するフレーム上限 (None なら全部, デバッグ/検証短縮用)
    :param changepoint_window: 変化点検出のローリング窓 (sequential.changepoint と整合)
    :param phase_id: 新相自動同定設定 (None/無効なら相追加しない)
    :param backward_propagation: 新相の**globally-best セルで全フレームを再精密化**し onset を逆伝播で
        捕捉するか (operando セル整合)。転移域では少数相のうちは prealign がセルを誤整合し (支配相のピークに
        ロック)、誤セルを warm-start 前進させると Rwp 高止まり→偽相を誘発する (実測)。prealign が正しい
        セルを返すのは相が支配的なフレームのみ。そこで支配フレームで確立した良いセルで (1) P を含む全
        フレームを再 fit (onset 域の誤セル poison 除去) + (2) 前フレームへ逆伝播して onset を捕捉する。既定 True。
    :param warm_start_fractions: 直前フレームの精密化相分率 (HAP Scale) も次フレームの初期値に引き継ぐか
        (Issue #82 再スコープ)。``warm_start`` は格子のみを引き継ぎ、相分率は毎フレーム既定 HAP Scale
        から再出発するため、実測で 2 相 (cubic+tetragonal) ドーム域の一部フレームが未着手の seed 値
        (0.50) に張り付き、分率 warm-start ありの系列は同域で滑らかに追従した (0.50→0.69)。**既定 False**
        (非回帰)。True でも ``warm_start=False`` なら効果なし (格子と同じ warm_start ゲートに従う)。
        **核形成安全弁**: 相集合が変化した直後の 1 フレームは分率を引き継がない (fresh) — 分率
        warm-start は 0 分率の新相を核形成できないため、新規追加相にはウォームスタートなしの
        1 回の精密化機会を与える。runner が 4 番目の引数 (``initial_fractions`` キーワード) を
        受け付ける場合のみ実際に渡される (``Runner`` 3 引数プロトコルは非破壊; `make_gsas_runner` は
        対応済み、カスタム/テスト用 3 引数 runner は従来通り無視される)。
    :param charge_constraint: 電気化学制約の系列設定 (FR-318)。None または disabled
        (mobile_sites 空) なら従来動作 (後方互換)。per-frame の目標値は
        ``FrameSpec.target_composition`` が持つ。
    """

    warm_start: bool = True
    two_theta_limits: tuple[float, float] | None = None
    max_frames: int | None = None
    changepoint_window: int = 5
    phase_id: PhaseIdConfig | None = None
    backward_propagation: bool = True
    warm_start_fractions: bool = False
    charge_constraint: ChargeConstraintConfig | None = None


@dataclass(frozen=True)
class FrameRietveldResult:
    """系列 1 フレームの精密化結果。

    :param frame_index: 0 始まりのフレーム番号
    :param axis_value: フレーム軸値 (温度/時間, None 可)
    :param data_path: 観測データファイル
    :param rwp: 最終 Rwp (%)。失敗フレームは inf
    :param gof: 最終 GOF。失敗フレームは inf
    :param refined_cells: 相名→精密化格子 (a,b,c,α,β,γ)
    :param phase_fractions: 相名→相分率 (単相は {name: 1.0})
    :param phase_names: このフレームで有効な相名 (安定順)
    :param changepoint: 変化点として発火したフレームか
    :param changepoint_reasons: 発火した指標名 (rwp_jump/lattice_jump/new_peaks)
    :param validity_passed: 物理妥当性ゲート合格か
    :param refine_failed: 精密化が失敗 (inf 変換) したフレームか
    :param n_obs: 精密化に使った観測点数 (bic 算出用, M10)。既定 0 で後方互換 (bic 未使用時は不要)
    :param residual_report: このフレームの残差分解 (`autorietveld.residual_report` の
        `ResidualReport`)。None なら残差が復元不能 (runner が残差配列を返していない/スタブ)。

        **配列でなく報告を持つ**理由 (docs/design/operando-diagnosis/architecture.md §4.5):
        残差配列 (`AutoRietveldResult.residual_two_theta`/`_intensity`/`_sigma`) は実データで
        2392 点 × 3 本 ≈ 150KB/フレームあり、247 フレーム系列でそのまま保持すると ~37MB になる。
        一方レポートは数個の float + ~6 特徴と小さい。エンジンがフレーム構築時に
        `residual_report_from_result` で畳んで持たせることで、系列結果の消費側 (③ の J2/J3:
        未説明ピーク → 欠落相 / 強度比異常 → 対称性低下) が**再精密化なしに**残差を判断できる。
        既定 None で後方互換 (既存の 3 引数スタブ runner は残差を持たない)。
    :param phase_weight_fractions: 相名→**重量 (質量) 分率** (`AutoRietveldResult.phase_weight_fractions`
        由来, GSAS-II `calcMassFracs`)。**定量相分析の出版値はこちら** — `phase_fractions` は Scale 正規化
        値で単位胞質量が相間で異なると重量分率と乖離する。乖離は**フレーム毎に違う** (実測
        K₂Mn[Fe(CN)₆] tetra: 65.6 Scale% が 47.2 wt% [1.39 倍]、系列全体で 1.39-1.62 倍)。
        大きさは単位胞質量比 (cubic 1103.4 / tetra 517.8 amu = 2.13 倍) と分率で決まるので
        **単一の換算係数は無い** — Scale に係数を掛けて wt% にはできない。
        既定空 dict で後方互換 (重量分率を持たない runner/スタブ・失敗フレームは空)。
    :param phase_weight_fraction_esd: 相名→重量分率の esd (`AutoRietveldResult.phase_weight_fraction_esd`
        由来)。出版には esd 必須。要素 ``None`` = **多相なのにこの精密化から決まっていない** (相 Scale が
        最終共分散に無い; レビュー第6巡)・単相は ``0.0`` (自明)。既定空 dict で後方互換。
    :param cell_esd: 相名→格子 esd (a,b,c,α,β,γ; `refined_cells` と同一レイアウト,
        `AutoRietveldResult.cell_esd` 由来)。要素 ``None`` = **そのフレームで格子を解放していない**
        (凍結セル/未精密化) ので値が決まっていない。``0.0`` は対称拘束で厳密に固定 (真の陳述)。
        相ごと欠落 = 抽出できなかった。既定空 dict で後方互換。
    :param alkali_x_echem: クーロメトリー由来の総アルカリ量目標 x_total(t) (FR-318)。
        None = 目標なし (echem 範囲外/機能無効)。
    :param alkali_x_xrd: XRD 由来のモル平均アルカリ量 x_XRD (**FW 除算のモル平均**,
        `insitu.charge.frame_alkali_report`)。None = 算出不能/機能無効。
    :param alkali_x_xrd_esd: その esd。None = 伝播不能 (0.0 を捏造しない)。
    :param alkali_per_phase: 相名→精密化占有率由来の xᵢ (GSAS 実 multiplicity 優先)。
    :param alkali_residual: x_XRD − x_echem (不可逆容量/副反応の診断量)。どちらか欠けたら None。
    :param alkali_constraint_applied: このフレームで実際に効いた拘束 ("" = 拘束なし/診断のみ,
        "soft"/"fix"/"lock_fractions")。
    :param alkali_feasibility: 多相拘束の実行可能性 ("" = 未評価,
        "feasible"/"infeasible"/"degenerate")。infeasible = 不可逆容量の疑い (REQ-318-004)。
    :param gpx_path: **このフレームの GSAS 精密化成果物** (.gpx) のパス
        (2026-08-20 規定「全解析で保存する」)。"" = 未保存 (``save_gpx=False`` / 保存無効 /
        文脈を読まないスタブ runner) または TOPAS で回したフレーム (→ ``project_path``)。
        MEM 経路が .gpx を要求するので TOPAS のディレクトリは入れない
        (`AutoRietveldResult.project_path` と同じ 2 本立て)。

        **なぜフレームが持つのか**: 系列の報告は数値に畳まれるが、後から「このフレームだけ
        MEM を掛ける」「段が無言 no-op でないか見る」「再プロットする」には fit そのものが
        要る。系列結果からフレーム→成果物を引けないと、754 枚の中から目的の fit を探す術が
        ファイル名の推測しかなくなる。
    :param project_path: **このフレームの TOPAS 精密化成果物** (INP/.out/results.txt を残した
        ディレクトリ, #249)。"" = 未保存 / GSAS で回したフレーム。
    :param backend: このフレームを**実際に**精密化したエンジン (``"gsasii"`` / ``"topas"``,
        #249)。"" = 不明 (属性を持たない注入スタブ)。系列の途中でエンジンが混ざっていないかを
        ③ が検算する手掛かり (エンジンを跨いだ Rwp/BIC は比べられない)。
    :param crystallite_size_nm: 相名→結晶子サイズ [nm] (ヒストグラムが複数なら最小)。GSAS は
        `AutoRietveldResult.hap_size` (µm) を、TOPAS は ``crystallite_size_nm`` (``CS_L``) を換算する。
        **M10 (`anchored_sequential`) の経路だけが埋める** — M9 逐次 (`sequential_rietveld`) では常に
        空 (取れなかったのではなく、M9 は admissibility を掛けないので運んでいない)。M10 で相ごと
        欠落 = 取れなかった (スタブ・失敗フレーム)。admissibility (#290) の入力。
    :param inadmissible: M10 の相ごとの admissibility (#290) で**採用した fit が満たさなかった条件**
        (``"size:<相>=…"`` / ``"cell_drift:<相>.a=…"`` / ``"insignificant:<相>=…"`` /
        ``"validity_failed"``)。精密化の失敗はここに入らない (``refine_failed`` を見る; 両方まとめて
        判断するなら `usable`)。**非空 = 「収束せず」** — 相集合・相分率を
        結論に使ってはならない (`cell_series`/`fraction_series` はこのフレームを落とす)。前方/後方の
        両方とも非許容のフレームのほか、crossover が 1 回しか許されないため許容な側を採れなかった
        フレームとアンカーフレーム自身も入りうる。空 = 違反なし (または検査していない: M9 逐次は
        検査しない)。
    """

    frame_index: int
    axis_value: float | None
    data_path: str
    rwp: float
    gof: float
    refined_cells: Mapping[str, Cell]
    phase_fractions: Mapping[str, float]
    phase_names: tuple[str, ...]
    changepoint: bool = False
    changepoint_reasons: tuple[str, ...] = ()
    validity_passed: bool = True
    refine_failed: bool = False
    n_obs: int = 0
    residual_report: "ResidualReport | None" = None
    phase_weight_fractions: Mapping[str, float] = field(default_factory=dict)
    phase_weight_fraction_esd: Mapping[str, float | None] = field(default_factory=dict)
    cell_esd: Mapping[str, CellEsd] = field(default_factory=dict)
    alkali_x_echem: float | None = None
    alkali_x_xrd: float | None = None
    alkali_x_xrd_esd: float | None = None
    alkali_per_phase: Mapping[str, float] = field(default_factory=dict)
    alkali_residual: float | None = None
    alkali_constraint_applied: str = ""
    alkali_feasibility: str = ""
    gpx_path: str = ""
    project_path: str = ""
    backend: str = ""
    crystallite_size_nm: Mapping[str, float] = field(default_factory=dict)
    inadmissible: tuple[str, ...] = ()

    @property
    def admissible(self) -> bool:
        """M10 の admissibility (#290) の印が無いか (精密化の失敗は問わない)。M9 と共有の消費者
        (相集合の完全性・振動判定・分率の不連続) が「失敗の扱いは M9 のまま、#290 の印だけで変える」
        ための名前付きの述語。両方まとめて判断するなら `usable`。"""
        return not self.inadmissible

    @property
    def usable(self) -> bool:
        """このフレームの fit を結論 (相分率・相集合・修復の種) に使ってよいか。

        精密化の失敗 (``refine_failed``) と M10 の「収束せず」(``inadmissible``, #290) を同じ扱いに
        する**共有の述語** — 消費者ごとに ``or f.inadmissible`` を足すと必ず漏れる。
        """
        return not self.refine_failed and not self.inadmissible

    def phase_usable(self, phase: str) -> bool:
        """相 ``phase`` の**格子**をこのフレームから読んでよいか。

        「収束せず」の理由が**別の相**にだけ掛かるとき (例: 少数相が有意でない) は、この相の格子は
        決まっている — フレームごと落とすと転移の近くで格子系列が欠ける。相分率は相間で正規化
        されるのでフレーム単位 (`usable`) で判断すること。
        """
        if self.refine_failed:
            return False
        for reason in self.inadmissible:
            owner = reason_phase(reason, self.phase_names)
            if owner is None or owner == phase:
                return False  # この相の違反か、フレーム全体の違反 (validity_failed 等)
        return True


#: admissibility (#290) の理由の書式。**書く側 (`insitu.anchor.admissibility`) と読む側
#: (`reason_phase` → `FrameRietveldResult.phase_usable`) の契約はここだけ** (コアの型の隣に置き、
#: M9 の消費者が M10 の実装を import しないようにする)。相に掛かる理由は ``<種類>:<相>=…``
#: (``size`` / ``insignificant``) と ``cell_drift:<相>.<a|b|c>=…``。それ以外 (``validity_failed``) は
#: フレーム全体に掛かる。
PHASE_REASON_KINDS = ("size", "insignificant", "cell_drift")
#: フレーム全体に掛かる理由 (相に帰属しない)。
REASON_VALIDITY_FAILED = "validity_failed"


def phase_reason(kind: str, phase: str, detail: str, axis: "str | None" = None) -> str:
    """相に掛かる admissibility の理由を書式どおりに作る (``cell_drift`` は ``axis`` 必須)。"""
    if kind not in PHASE_REASON_KINDS:
        raise ValueError(f"unknown admissibility reason kind: {kind!r}")
    if kind == "cell_drift":
        if axis not in ("a", "b", "c"):
            raise ValueError(f"cell_drift の軸は a/b/c: {axis!r}")
        return f"cell_drift:{phase}.{axis}={detail}"
    return f"{kind}:{phase}={detail}"


@functools.lru_cache(maxsize=1024)
def _reason_heads(phase: str) -> tuple[str, ...]:
    """相 ``phase`` に掛かる理由の頭 (`phase_reason` と同じ書式を PHASE_REASON_KINDS から作る)。"""
    heads: list[str] = []
    for kind in PHASE_REASON_KINDS:
        if kind == "cell_drift":
            heads.extend(f"{kind}:{phase}.{ax}=" for ax in "abc")
        else:
            heads.append(f"{kind}:{phase}=")
    return tuple(heads)


def reason_phase(reason: str, phase_names: "tuple[str, ...]") -> "str | None":
    """理由が掛かる相名 (フレーム全体の理由なら None)。相名に ``.``/``=`` を含みうる (``Fe`` と
    ``Fe.bcc``) ので、**フレームの相名と完全に照合し最長一致**を採る。"""
    best: "str | None" = None
    for name in phase_names:
        if reason.startswith(_reason_heads(name)) and (best is None or len(name) > len(best)):
            best = name
    return best


@dataclass(frozen=True)
class PhaseAppearance:
    """系列途中で自動同定・採用された新相の記録。

    :param phase_name: 相名
    :param frame_index: 初めて採用されたフレーム
    :param axis_value: そのフレームの軸値
    :param structure_path: 物質化した構造ファイル (CIF) パス
    :param source: 供給元 ("materials_project"/"user_cif"/...)
    :param rwp_before: 相追加前の Rwp
    :param rwp_after: 相追加後の Rwp
    :param evidence: 同定根拠 (dara_score・未指数説明数など)
    """

    phase_name: str
    frame_index: int
    axis_value: float | None
    structure_path: str
    source: str
    rwp_before: float
    rwp_after: float
    evidence: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class SequentialRietveldResult:
    """温度/時間系列の逐次自動 Rietveld の総合結果。

    :param frames: フレーム別結果 (フレーム順)
    :param appearances: 自動同定で採用された新相の記録 (採用順)
    :param phase_names: 系列で観測された全相名の和 (安定順)
    :param warnings: 非致命の警告。成果物の run ディレクトリが頼まれた根に作れず一時領域へ
        退避したときは、**先頭**に ``成果物の保存先: <理由>`` の 1 行が入る (系列全体の前提で
        あってどのフレームの所見でもない; `gpxstore.fallback_warning` の形。台帳の
        ``m9_gpx_fallback`` / ``m10_gpx_fallback`` と同じ理由)
    :param ledger: 追記された台帳 (None なら未使用)
    :param gpx_dir: 系列**全体**が成果物を書いた run ディレクトリ ("" = 保存無効)。
        フレームの成果物・棄却トライアル・整合の再精密化がすべてこの下に並び、
        ``manifest.jsonl`` が役割/Rwp 付きの索引になる (2026-08-20 規定)。
        全フレームが失敗しても**どこに書こうとしたか**は分かるよう、フレームからの
        導出でなく系列が直接持つ。
    """

    frames: tuple[FrameRietveldResult, ...]
    appearances: tuple[PhaseAppearance, ...] = ()
    phase_names: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    ledger: object | None = None
    gpx_dir: str = ""

    def axis_values(self) -> tuple[float | None, ...]:
        """全フレームの軸値。"""
        return tuple(f.axis_value for f in self.frames)

    def cell_series(self, phase: str, component: str = "a") -> tuple[tuple[float, ...], tuple[float, ...]]:
        """相 phase の格子成分 (a/b/c/alpha/beta/gamma) の (軸値, 値) 系列を返す。

        当該相が存在し軸値が数値のフレームのみ (欠測フレームは除外)。decreasing でも順序保持。
        """
        idx = {"a": 0, "b": 1, "c": 2, "alpha": 3, "beta": 4, "gamma": 5}[component]
        axes: list[float] = []
        vals: list[float] = []
        for f in self.frames:
            cell = f.refined_cells.get(phase)
            # 「収束せず」(#290) のうち**この相**に掛かるものだけ落とす (`phase_usable`)
            if cell is None or f.axis_value is None or not f.phase_usable(phase):
                continue
            axes.append(float(f.axis_value))
            vals.append(float(cell[idx]))
        return tuple(axes), tuple(vals)

    def fraction_series(
        self, phase: str, *, basis: FractionBasis = "scale"
    ) -> tuple[tuple[float, ...], tuple[float, ...]]:
        """相 phase の相分率の (軸値, 分率) 系列を返す (相集合に無いフレームは 0.0)。

        :param basis: ``"scale"`` (既定) = HAP Scale の正規化値。``"weight"`` = 重量分率
            (**定量相分析の出版値**)。

        ⚠ **basis は「相対比較か出版か」以上の意味を持つ**: この系列の主な消費者
        ``parametric.transition_from_fractions`` → ``sequential.thermal.estimate_transition`` は
        **絶対レベル 0.50 / 0.10 の交差軸値**を報告する。y 軸を Scale から wt% に替えると
        **答えそのものが動く** (実測 K₂Mn[Fe(CN)₆] tetra: Scale 0→0.656 は 0.50 を横切り
        midpoint 9.515 h を出すが、同じ fit の wt% は 0→0.472 で横切らず**転移なし**。
        Scale=0.50 の点は実際には 34.0 wt% であって「半分」ではない)。

        **既定が ``"scale"`` なのは後方互換のため**であり「Scale が転移推定に妥当だから」では
        ない。転移温度・相分率など**報告する数値は ``basis="weight"``** で取ること。

        :raises FractionBasisUnavailableError: ``basis="weight"`` だが重量分率を持たない
            フレームがあるとき。**Scale へは縮退しない** (静かに違う数字を出版させない)。
            欠測フレームを黙って落とすこともしない — 交差の線形補間が別の隣接対で行われ
            midpoint が動くため。
        :raises ValueError: 未知の basis。
        """
        if basis not in ("scale", "weight"):
            raise ValueError(f"unknown basis: {basis!r} (expected 'scale' or 'weight')")

        # 【欠測の先行検出】: 系列を組み立てる前に「重量分率を算出していない」フレームを洗い出す。
        #   `phase_weight_fractions` が空 = 未算出 (スタブ runner / 非 GSAS 経路 / 共分散なし) で
        #   あって「0 wt%」ではない。dict が非空なら当該相の欠落は「相集合に無い」= 0.0 が妥当。
        if basis == "weight":
            missing = [
                f.frame_index
                for f in self.frames
                if f.axis_value is not None and f.usable and not f.phase_weight_fractions
            ]
            if missing:
                raise FractionBasisUnavailableError(
                    f"phase_weight_fractions が無いフレームがあります: {missing} — "
                    "重量分率を報告できません (Scale へは縮退しません: 静かに違う数字になります)。"
                    "診断目的の相対比較なら basis='scale' を明示してください "
                    "(その値は出版できません)"
                )

        axes: list[float] = []
        vals: list[float] = []
        for f in self.frames:
            # 「収束せず」(#290) のフレームの分率はゴースト相を含みうる (相間で正規化されるので
            #   どの相の分率も汚れる) ので転移推定に入れない
            if f.axis_value is None or not f.usable:
                continue
            source = f.phase_fractions if basis == "scale" else f.phase_weight_fractions
            axes.append(float(f.axis_value))
            vals.append(float(source.get(phase, 0.0)))
        return tuple(axes), tuple(vals)
