"""電池 operando セルの層補正 (位置・吸収) — 中立なデータモデルと numpy の参照実装。

設計: ``docs/design/topas-cell-layer-corrections/architecture.md``。式は Rowles & Buckley (2017)
*J. Appl. Cryst.* **50**, 240–251 (式番号は本文の番号)。TOPAS への写像は `topas.cell_layers`。

セルは**厚み方向に別々の層**を持ち、各相のピークは (1) その層の位置に応じて 2θ がずれ、(2) その層より
上流 (透過) / 上 (反射) の層と下流の層を通るぶん角度依存の吸収を受ける。本モジュールは

- :class:`CellLayer` / :class:`CellLayerStack` — 層の積み重ね (`HistogramSpec.cell_layers`)
- :func:`resolve_layer_mu` — 層の線減衰係数 µ を**相の構造・波長・目付量から解く** (利用者に手計算させない)
- :func:`layer_offset_deg` / :func:`layer_intensity_factor` / :func:`layer_profile_kernel` — 補正の
  numpy 参照実装 (INP の展開形の神託)

を持つ。精密化エンジンには依存しない (µ の散乱断面積だけ ``periodictable`` を遅延 import する)。

**層の位置は保存しない**: 入射面の変位 s₀ と厚みの累積から常に導く (:meth:`CellLayerStack.layer_displacements_mm`)。
厚みと位置を別々に持つと食い違いうる。

**強度の規格化**: 強度係数は「その層の相の量 (面積あたり) が同じなら同じ scale」になるよう、θ に依らない
定数で割ってある — 透過の自層は層内の平均減衰 (µ → 0 で 1)、反射の自層は Rowles 式 6 を 2µt で割った
もの (µ → 0 で薄膜の照射体積 1/sinθ)。定数倍は scale と縮退するので Rietveld の当てはまりは変わらず、
相の scale (→ 相分率・FR-318 の拘束) が層の厚みと吸収で偏らない。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Iterable, Mapping, Sequence

import numpy as np

from .._config_spec import check_bool, check_float, check_str, spec_required, spec_value

__all__ = [
    "CELL_LAYER_TERMS",
    "CELL_MATERIALS",
    "CellLayer",
    "CellLayerStack",
    "CellMaterial",
    "DEFAULT_REFLECTION_TERMS",
    "DEFAULT_TERMS",
    "DISPLACEMENT_REFINE_WINDOW_MM",
    "PhaseAbsorption",
    "REFLECTION_DISPLACEMENT_LIMIT_MM",
    "ResolvedMu",
    "TRANSMISSION_DISPLACEMENT_RATIO",
    "atomic_cross_section_cm2",
    "cell_layer_warnings",
    "layer_intensity_factor",
    "layer_offset_deg",
    "layer_profile_kernel",
    "phase_absorption",
    "resolve_layer_mu",
]

#: 補正の項。``displacement`` = 層の位置による 2θ のずれ、``profile`` = 自層の厚みによるピークの
#: 非対称な広がり (透過のみ)、``self_intensity`` = 自層の吸収による強度、``pre_layers`` /
#: ``post_layers`` = 上流 (反射では上) / 下流の層を通る減衰 (反射の下流は回折に効かない)。
CELL_LAYER_TERMS: tuple[str, ...] = (
    "displacement", "profile", "self_intensity", "pre_layers", "post_layers",
)

#: 既定は 5 項すべて (設計 §10-1 = 案 A)。強度の項を落とすと相の scale が層の位置で偏る —
#: 後置層の減衰 exp(−µt/sinβ) は高角ほど効き、FR-318 (scale × 胞体積の拘束) の入力も同じ scale である。
#: Bruker の Mo 透過参照と突き合わせるときは ``{"displacement", "profile"}`` を明示する。
DEFAULT_TERMS: frozenset[str] = frozenset(CELL_LAYER_TERMS)

#: 反射の既定 — ``profile`` (薄層の深さ方向の広がり) は v1 未実装なので除く (透過の既定とは光学系で分ける;
#: 1 つの既定にすると反射では既定のままで必ず拒否される)。
DEFAULT_REFLECTION_TERMS: frozenset[str] = DEFAULT_TERMS - {"profile"}

#: 透過の変位の箱 (設計 §10-3) を決める**比** x_max = s/(R·sinω)。当初は Rowles マクロの ±2 mm (旧名
#: DISPLACEMENT_LIMIT_MM) だったが、透過の operando セルでは窓の箔が回折計中心から 3.4–3.7 mm 上流にあるのが
#: 普通で (#295, 窓と電極の間に電解液のスペースがある)、最上流の層から積み重ねを書けなかった。透過のずれの
#: 厳密式は正弦定理で sinΔ = (s/R)·sin2θ/sinω なので、1 次式 Δ = (s/R)·sin2θ/sinω との差は x³/6
#: (x = s/(R sinω))。誤差は**この比だけ**で決まるので、箱は**相のある層 (散乱面) の**入射面と出射面に
#: |s| ≤ max(x_max·R·sinω, ``REFLECTION_DISPLACEMENT_LIMIT_MM``) を掛ける (`entry_displacement_bounds`)。
#: x_max = 10/280 (D8 の R = 280 mm で 10 mm) なら x³/6 < 5e-4° (`tests/autorietveld/test_cell_layers.py` が
#: ω = 15–90°・R = 140/280/500 mm で固定)。光学系を知らない `CellLayerStack` 自体は |s₀| ≤ max(x_max·R, 2)
#: だけを検める (光学系ごとの箱は `topas.cell_layers.check_cell_layer_specs` / `apply_cell_layers` と系列の
#: `insitu.engine.make_runner` が掛ける)。
TRANSMISSION_DISPLACEMENT_RATIO = 10.0 / 280.0

#: 反射の s₀ の箱 [mm]。反射の -2(s/R)cosθ は入射側の幾何も動く 1 次式で、透過のような厳密な正弦定理の
#: 形を持たない。2 mm を超える試料高さのずれは「変位」ではなく取り付けの誤り (`ZERO_POINT_LIMIT_DEG` と
#: 同じ論法) なので Rowles の箱のまま。透過の箱の値もこれを下回らない (斜入射 ω < 11.5° 用の床。そこでは
#: 1 次式の誤差は従来どおり。ただし層厚ぶんの s₀ の範囲は狭まる)。
REFLECTION_DISPLACEMENT_LIMIT_MM = 2.0

#: 精密化で s₀ が**出発値から**動ける幅 [mm]。s₀ は全相共通の格子のずれとほぼ縮退する (内部標準が無いと
#: 格子に吸われる) ので、箱を広げた (#295) ことで自由精密化の s₀ が ±10 mm まで漂わないよう、精密化の
#: ``min``/``max`` は「出発値 ± これ」と箱の共通部分にする。出発値 (実測した窓の位置) を数 mm に置けることと、
#: 精密化で旧 ±2 mm 以上は動かないことを両立させる。
DISPLACEMENT_REFINE_WINDOW_MM = 2.0

#: 箱の比較の許容 [mm]。TOPAS の ``.out`` は s₀ を ``%.8f`` で書くので、箱の端に張り付いた精密化値を
#: 系列の固定値へ戻しても弾かない (10·sin30° = 4.999999999999999 の類も同じ)。
_BOX_TOLERANCE_MM = 1e-6


#: 相があって µ の与え方が未指定の層をこれより厚いと「多孔質電極なら目付量か充填率を」と警告する [mm]。
#: 集電体の箔は 10–20 µm、電極は 40 µm 以上なので厚みで分けられる (µt で分けると Cu 箔 µt ≈ 0.44 が
#: 誤って引っかかる)。
POROUS_WARNING_THICKNESS_MM = 0.030

#: 多相の層で相ごとの µ/ρ・結晶密度の食い違いを許す幅 (相対)。超えたら「相の平均」が成り立たない。
MULTIPHASE_SPREAD_LIMIT = 0.10


# ---------------------------------------------------------------------------
# 物質のプリセット
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CellMaterial:
    """相を持たない層 (窓・外装・セパレータ・電解液) と添加物のプリセット 1 件。

    :param formula: 化学式 (``periodictable.formula`` で読む; 電解液は 1 L あたりの組成)
    :param density_g_cm3: 密度 [g/cm³]
    :param source: 値の出典
    """

    formula: str
    density_g_cm3: float
    source: str


#: v1 のプリセット (設計 §4.4)。パウチの Al ラミネートは多層なので入れない — Al 相の層 + 樹脂層に分けて書く。
CELL_MATERIALS: "Mapping[str, CellMaterial]" = {
    "kapton": CellMaterial("C22H10N2O5", 1.42, "DuPont Kapton HN 技術資料 (密度 1.42 g/cm³)"),
    "be": CellMaterial("Be", 1.85, "CRC Handbook (Be 金属 1.85 g/cm³)"),
    "pe": CellMaterial("C2H4", 0.94, "高密度ポリエチレンの代表値 0.94 g/cm³"),
    "pp": CellMaterial("C3H6", 0.90, "ポリプロピレンの代表値 0.90 g/cm³"),
    # LP30 = 1 M LiPF6 in EC:DMC 1:1 (質量比)。1 L = 1290 g のうち LiPF6 1 mol (151.9 g)、
    # 残り 1138 g を EC (88.06 g/mol) と DMC (90.08 g/mol) で等分 → 6.46 mol / 6.32 mol。
    "lp30": CellMaterial(
        "LiPF6(C3H4O3)6.46(C3H6O3)6.32", 1.29,
        "1 M LiPF6 in EC/DMC 1:1 (w/w) の代表的な密度 1.29 g/cm³ から組成を割り付け (🟡)",
    ),
    "carbon_black": CellMaterial("C", 1.9, "導電助剤 (カーボンブラック) の代表的な真密度 1.8–2.1 g/cm³ の中央"),
    "pvdf": CellMaterial("C2H2F2", 1.78, "PVDF バインダの代表値 1.78 g/cm³"),
}


# ---------------------------------------------------------------------------
# データモデル
# ---------------------------------------------------------------------------


def _finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} は有限の数である必要があります: {value!r}")
    return float(value)


def _additives(name: str, value: object) -> "tuple[tuple[str, float], ...]":
    """JSON の ``{"C": 0.05, "pvdf": 0.05}`` (または組の列) → ((化学式/プリセット名, 質量分率), ...)。"""
    if isinstance(value, Mapping):
        items = list(value.items())
    elif isinstance(value, (list, tuple)):
        items = []
        for i, pair in enumerate(value):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError(f"{name}[{i}] は [化学式, 質量分率] の 2 要素である必要があります: {pair!r}")
            items.append((pair[0], pair[1]))
    else:
        raise ValueError(f"{name} は {{化学式: 質量分率}} のオブジェクトである必要があります: {value!r}")
    return tuple(
        (check_str(f"{name} のキー", key), check_float(f"{name}.{key}", fraction))
        for key, fraction in items
    )


@dataclass(frozen=True)
class CellLayer:
    """セルの層 1 枚。

    µ の基底は次の**どれか 1 つ** (2 つ以上は拒否; 例外は ``material`` + ``packing_fraction`` の組)。
    何も無ければ「相があれば緻密体 (充填率 1)」— 集電体の箔には正しいが、多孔質電極には誤りなので
    厚い層は :func:`cell_layer_warnings` が警告する。

    :param name: 層の名前 (INP の prm 名に使う; スタック内で一意)
    :param thickness_mm: 厚み [mm] (`AbsorberLayer` は cm — 単位を名前に入れて混用を防ぐ)
    :param phases: この層にいる相 (``PhaseSpec.phase_name``)。空 = 純吸収体 (窓・外装・電解液)
    :param areal_loading_mg_cm2: 目付量 (集電体を除く塗工層の全質量 / 面積) [mg/cm²]。電極の推奨
    :param packing_fraction: 充填率 (0, 1]。目付量が無いとき。1.0 の明示 = 緻密と宣言 (警告を黙らせる)
    :param material: 相を持たない層のプリセット名 (:data:`CELL_MATERIALS`)
    :param mu_cm: 実効線減衰係数 [1/cm] の直接指定 (逃げ道・参照との突き合わせ)。空隙の充填物込みの値
    :param pore_fill: 空隙を満たす物質のプリセット名 (operando では通常 ``"lp30"``)
    :param additives: 非晶質の添加物 (化学式またはプリセット名, 質量分率)。目付量の経路だけが使う
    """

    name: str
    thickness_mm: float
    phases: tuple[str, ...] = ()
    areal_loading_mg_cm2: float | None = None
    packing_fraction: float | None = None
    material: str | None = None
    mu_cm: float | None = None
    pore_fill: str | None = None
    additives: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        s = f"CellLayer {self.name!r}"
        if not isinstance(self.name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", self.name):
            raise ValueError(
                f"{s}: name は英字で始まる英数字と _ だけにしてください (INP の prm 名に使います): {self.name!r}"
            )
        if _finite(f"{s}.thickness_mm", self.thickness_mm) <= 0:
            raise ValueError(f"{s}.thickness_mm は正である必要があります: {self.thickness_mm!r}")
        if isinstance(self.phases, str):
            raise ValueError(f"{s}.phases は相名のリストである必要があります (裸の文字列は不可): {self.phases!r}")
        if len(set(self.phases)) != len(self.phases):
            raise ValueError(f"{s}.phases に同じ相が重複しています: {list(self.phases)}")
        bases = [
            name for name, given in (
                ("areal_loading_mg_cm2", self.areal_loading_mg_cm2 is not None),
                ("packing_fraction", self.packing_fraction is not None),
                ("material", self.material is not None),
                ("mu_cm", self.mu_cm is not None),
            ) if given
        ]
        if len(bases) > 1 and set(bases) != {"material", "packing_fraction"}:
            raise ValueError(
                f"{s}: µ の基底を 2 つ以上指定しています {bases} — どれが効いたか分からなくなるため 1 つに"
                "してください (material + packing_fraction の組だけは可)"
            )
        if self.areal_loading_mg_cm2 is not None and _finite(
            f"{s}.areal_loading_mg_cm2", self.areal_loading_mg_cm2
        ) <= 0:
            raise ValueError(f"{s}.areal_loading_mg_cm2 は正である必要があります: {self.areal_loading_mg_cm2!r}")
        if self.packing_fraction is not None and not 0.0 < _finite(
            f"{s}.packing_fraction", self.packing_fraction
        ) <= 1.0:
            raise ValueError(f"{s}.packing_fraction は (0, 1] の範囲である必要があります: {self.packing_fraction!r}")
        if self.mu_cm is not None and _finite(f"{s}.mu_cm", self.mu_cm) < 0:
            raise ValueError(f"{s}.mu_cm は 0 以上である必要があります: {self.mu_cm!r}")
        for key, label in ((self.material, "material"), (self.pore_fill, "pore_fill")):
            if key is not None and key not in CELL_MATERIALS:
                raise ValueError(
                    f"{s}.{label} {key!r} は未知のプリセットです。使えるのは {sorted(CELL_MATERIALS)} です"
                    " (綴り違いを既定値で黙って通さないため止めます)。表に無い物質は mu_cm で直接与えてください"
                )
        if self.material is not None and self.phases:
            raise ValueError(
                f"{s}: material は相を持たない層のプリセットです — 相のある層の組成は相の構造から決まります"
            )
        if not self.phases and self.material is None and self.mu_cm is None:
            raise ValueError(
                f"{s}: 相を持たない層は組成が決まりません。material (プリセット: {sorted(CELL_MATERIALS)}) "
                "か mu_cm を指定してください (既定値は置きません)"
            )
        if not self.phases and self.areal_loading_mg_cm2 is not None:
            raise ValueError(f"{s}: areal_loading_mg_cm2 は相のある層 (電極) にだけ使えます")
        if self.pore_fill is not None:
            if self.mu_cm is not None:
                raise ValueError(
                    f"{s}: pore_fill と mu_cm は併用できません (直接指定の µ は充填物込みの値とみなすため、"
                    "併用すると充填物を二重に数えます)"
                )
            if self.areal_loading_mg_cm2 is None and self.packing_fraction is None:
                raise ValueError(
                    f"{s}: pore_fill は空隙の充填物ですが、目付量も充填率も無いので固体が緻密 (空隙 0) と"
                    "読まれ、充填物が効きません。areal_loading_mg_cm2 か packing_fraction を指定してください"
                )
        total = 0.0
        for key, fraction in self.additives:
            if not 0.0 < _finite(f"{s}.additives.{key}", fraction) < 1.0:
                raise ValueError(f"{s}.additives.{key} の質量分率は (0, 1) である必要があります: {fraction!r}")
            total += fraction
        if total >= 1.0:
            raise ValueError(f"{s}.additives の質量分率の和が 1 以上です: {total!r}")
        if self.additives and self.areal_loading_mg_cm2 is None:
            raise ValueError(
                f"{s}: additives は目付量 (areal_loading_mg_cm2) の経路だけが使います — 充填率・直接指定では"
                "黙って無視されるため止めます"
            )

    @property
    def mu_basis(self) -> str:
        """µ の出どころ (:class:`ResolvedMu` の ``source`` と同じ語彙)。"""
        if self.mu_cm is not None:
            return "direct"
        if self.areal_loading_mg_cm2 is not None:
            return "loading"
        if self.material is not None:
            return "material"
        if self.packing_fraction is not None:
            return "packing"
        return "dense"

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "thickness_mm": self.thickness_mm,
            "phases": list(self.phases),
            "areal_loading_mg_cm2": self.areal_loading_mg_cm2,
            "packing_fraction": self.packing_fraction,
            "material": self.material,
            "mu_cm": self.mu_cm,
            "pore_fill": self.pore_fill,
            "additives": {key: fraction for key, fraction in self.additives},
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "CellLayer":
        s = "CellLayer"
        phases = spec_value(d, "phases", s, (), _phase_names)
        return cls(
            name=spec_required(d, "name", s, check_str),
            thickness_mm=spec_required(d, "thickness_mm", s, check_float),
            phases=phases,
            areal_loading_mg_cm2=spec_value(d, "areal_loading_mg_cm2", s, None, check_float),
            packing_fraction=spec_value(d, "packing_fraction", s, None, check_float),
            material=spec_value(d, "material", s, None, check_str),
            mu_cm=spec_value(d, "mu_cm", s, None, check_float),
            pore_fill=spec_value(d, "pore_fill", s, None, check_str),
            additives=spec_value(d, "additives", s, (), _additives),
        )


def _phase_names(name: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} は相名のリストである必要があります (裸の文字列は不可): {value!r}")
    return tuple(check_str(f"{name}[{i}]", v) for i, v in enumerate(value))


def _layers(name: str, value: object) -> "tuple[CellLayer, ...]":
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} は層 (dict) のリストである必要があります: {value!r}")
    out = []
    for i, item in enumerate(value):
        if not isinstance(item, Mapping):
            raise ValueError(f"{name}[{i}] は層のオブジェクト (dict) である必要があります: {item!r}")
        out.append(CellLayer.from_dict(item))
    return tuple(out)


def _terms(name: str, value: object) -> frozenset[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f"{name} は項の名前のリストである必要があります: {value!r}")
    return frozenset(check_str(f"{name}[{i}]", v) for i, v in enumerate(value))


@dataclass(frozen=True)
class CellLayerStack:
    """層の積み重ね (`HistogramSpec.cell_layers`)。光学系 (透過/反射) は `HistogramSpec.geometry` を使う。

    :param layers: ビーム入射側 (透過) / 表面側 (反射) から順に
    :param radius_mm: 回折計の半径 R [mm] (Bruker D8 は 280)。変位とプロファイルの式に入る。
        **既定値を置かない** — 半径を誤ると変位がそのまま格子へ流れる
    :param incidence_deg: 入射ビームと試料面のなす角 ω [°] (透過のみ)。Bruker の参照構成は 90
    :param entry_displacement_mm: 先頭層の入射面の変位 s₀ [mm] の出発値。透過は線源側が正、反射は試料の
        内側が正 (Rowles 式 39 / TOPAS ``Specimen_Displacement`` の規約)
    :param refine_displacement: False = s₀ をこの値で固定 (系列で固定する量)
    :param terms: 補正の項 (:data:`CELL_LAYER_TERMS` の部分集合)。None = 光学系ごとの既定
        (透過 :data:`DEFAULT_TERMS` / 反射 :data:`DEFAULT_REFLECTION_TERMS`; :meth:`terms_for`)
    """

    layers: tuple[CellLayer, ...]
    radius_mm: float
    incidence_deg: float = 90.0
    entry_displacement_mm: float = 0.0
    refine_displacement: bool = True
    terms: "frozenset[str] | None" = None
    scattering_layers: "tuple[str, ...] | None" = field(default=None, compare=False, repr=False)
    """箱 (`entry_displacement_bounds`) を測る散乱層の名前。None = 相のある層。**導出値で直列化しない** —
    `restricted_to` が絞る前の相のある層を残し、フレームの相集合で箱が変わらないようにする (同じ固定 s₀ が
    あるフレームでは通り別のフレームでは弾かれる、を作らない)。"""

    def __post_init__(self) -> None:
        s = "CellLayerStack"
        if not self.layers:
            raise ValueError(f"{s}.layers が空です")
        names = [layer.name for layer in self.layers]
        duplicated = sorted({n for n in names if names.count(n) > 1})
        if duplicated:
            raise ValueError(f"{s}: 層名が重複しています {duplicated} (INP の prm 名が衝突します)")
        owners: dict[str, list[str]] = {}
        for layer in self.layers:
            for phase in layer.phases:
                owners.setdefault(phase, []).append(layer.name)
        shared = {p: ls for p, ls in owners.items() if len(ls) > 1}
        if shared:
            raise ValueError(
                f"{s}: 同じ相が 2 つの層に属しています {shared} — 1 相 1 位置です。同じ物質が 2 つの層に"
                "いるなら相を複製してください (Bruker の Aluminum / Aluminum_Pouch と同じ)"
            )
        if _finite(f"{s}.radius_mm", self.radius_mm) <= 0:
            raise ValueError(f"{s}.radius_mm は正である必要があります: {self.radius_mm!r}")
        if not 0.0 < _finite(f"{s}.incidence_deg", self.incidence_deg) <= 90.0:
            raise ValueError(f"{s}.incidence_deg は (0, 90] の範囲である必要があります: {self.incidence_deg!r}")
        outer = max(TRANSMISSION_DISPLACEMENT_RATIO * self.radius_mm, REFLECTION_DISPLACEMENT_LIMIT_MM)
        if abs(_finite(f"{s}.entry_displacement_mm", self.entry_displacement_mm)) > outer + _BOX_TOLERANCE_MM:
            raise ValueError(
                f"{s}.entry_displacement_mm は ±{outer:.4g} mm の範囲である必要があります (光学系ごとの箱は"
                f"さらに狭い: 透過は相のある層の |s| ≤ max({TRANSMISSION_DISPLACEMENT_RATIO:.4g}·R·sinω, "
                f"{REFLECTION_DISPLACEMENT_LIMIT_MM:g}) mm・反射 ±{REFLECTION_DISPLACEMENT_LIMIT_MM:g} mm): "
                f"{self.entry_displacement_mm!r}"
            )
        if not isinstance(self.refine_displacement, bool):
            raise ValueError(f"{s}.refine_displacement は真偽値である必要があります: {self.refine_displacement!r}")
        if self.terms is not None:
            unknown = sorted(set(self.terms) - set(CELL_LAYER_TERMS))
            if unknown:
                raise ValueError(
                    f"{s}.terms に未知の項があります {unknown}。使えるのは {list(CELL_LAYER_TERMS)} です"
                )
            if not self.terms:
                raise ValueError(f"{s}.terms が空です (補正を掛けないなら cell_layers 自体を外してください)")
            object.__setattr__(self, "terms", frozenset(self.terms))

    def entry_displacement_bounds(self, transmission: bool) -> tuple[float, float]:
        """光学系ごとの s₀ の箱 ``(lo, hi)`` [mm] (#295)。TOPAS の ``min``/``max`` と入口の検査が共有する。

        透過: **相のある層** (散乱面) の入射面と出射面が |s| ≤ box に入る s₀ の範囲、
        box = max(``TRANSMISSION_DISPLACEMENT_RATIO``·R·sinω, ``REFLECTION_DISPLACEMENT_LIMIT_MM``)
        (1 次式の誤差は比 s/(R sinω) だけで決まり、下流ほど s₀ から離れるので最も深い散乱面まで測る)。
        反射: s₀ に ±``REFLECTION_DISPLACEMENT_LIMIT_MM`` (#295 以前と同じ; 試料高さの取り付け誤差の箱)。

        :raises ValueError: 相のある層が厚く離れすぎていて全部が箱に収まる s₀ が無い
        """
        if not transmission:
            return (-REFLECTION_DISPLACEMENT_LIMIT_MM, REFLECTION_DISPLACEMENT_LIMIT_MM)
        box = max(
            TRANSMISSION_DISPLACEMENT_RATIO * self.radius_mm * math.sin(math.radians(self.incidence_deg)),
            REFLECTION_DISPLACEMENT_LIMIT_MM,
        )
        # s_k − s₀ (符号の規約は `layer_displacements_mm` の 1 か所)。測るのは**散乱する層 (相のある層) の
        # 入射面と出射面**だけ — 電解液・外装などの純吸収体は回折しないので 1 次式の誤差に関わらない。
        entries = self.layer_displacements_mm(True, entry=0.0)
        scattering = (
            {layer.name for layer in self.layers if layer.phases}
            if self.scattering_layers is None else set(self.scattering_layers)
        )
        offsets = [
            face
            for layer, entry in zip(self.layers, entries) if layer.name in scattering
            for face in (entry, entry - layer.thickness_mm)
        ] or [0.0]  # 相のある層が無い積み重ね (純吸収体だけ) は s₀ 自体で測る
        lo, hi = -box - min(offsets), box - max(offsets)
        if lo > hi:
            raise ValueError(
                f"CellLayerStack: 相のある層が厚く離れすぎていて ({max(offsets) - min(offsets):g} mm) 全部が箱 "
                f"±{box:.4g} mm (R = {self.radius_mm:g} mm, ω = {self.incidence_deg:g}°) に収まりません"
            )
        return (lo, hi)

    def refine_bounds(self, transmission: bool) -> tuple[float, float, float]:
        """精密化での s₀ の ``(出発値, min, max)`` [mm]。``min``/``max`` = 箱 ∩ (出発値 ± ``DISPLACEMENT_REFINE_WINDOW_MM``)。

        出発値は箱の内へ寄せた値 (箱の端の精密化値を ``.out`` の ``%.8f`` で読み戻すと許容の分だけ外に出うる)。
        INP に書く値と結果に報告する値の両方がこれを使う (書いた値と報告した値を食い違わせない)。
        """
        lo, hi = self.entry_displacement_bounds(transmission)
        start = min(max(self.entry_displacement_mm, lo), hi)
        return (
            start,
            max(lo, start - DISPLACEMENT_REFINE_WINDOW_MM), min(hi, start + DISPLACEMENT_REFINE_WINDOW_MM),
        )

    def entry_displacement_problem(self, transmission: bool) -> str:
        """s₀ が光学系ごとの箱の外なら理由 (内なら ``""``)。"""
        lo, hi = self.entry_displacement_bounds(transmission)
        s0 = self.entry_displacement_mm
        if lo - _BOX_TOLERANCE_MM <= s0 <= hi + _BOX_TOLERANCE_MM:
            return ""
        optics = (
            f"透過 (R = {self.radius_mm:g} mm, ω = {self.incidence_deg:g}°; 相のある層の変位 |s| ≤ "
            f"max({TRANSMISSION_DISPLACEMENT_RATIO:.4g}·R·sinω, {REFLECTION_DISPLACEMENT_LIMIT_MM:g}) mm)"
            if transmission else
            "反射 (-2(s/R)cosθ は 1 次式で、これを超える試料高さのずれは取り付けの誤り)"
        )
        return f"entry_displacement_mm = {s0!r} が {optics} の箱 [{lo:.4g}, {hi:.4g}] mm の外です"

    def terms_for(self, transmission: bool) -> frozenset[str]:
        """実際に掛ける項 (明示が無ければ光学系ごとの既定)。"""
        if self.terms is not None:
            return self.terms
        return DEFAULT_TERMS if transmission else DEFAULT_REFLECTION_TERMS

    def restricted_to(self, phase_names: "Iterable[str]") -> "CellLayerStack":
        """層の相を ``phase_names`` にいるものだけに絞ったスタック (#289)。層の並び・厚み・µ・変位は保つ。

        相の出入りする operando 系列で、フレームごとの相集合へ積み重ねを合わせるのに使う (電極層に系列の
        全相を書いておき、そのフレームにいない相の補正行を書かない)。相を失った層は組成の出どころを失う
        ので、µ を直接指定 (系列では必須 = `insitu.engine.check_series_cell_layers`) していない層は止める —
        目付量・充填率・緻密の基底は残った相だけから µ を解き直し、相集合が変わるたびに強度補正が動く
        (相分率の変化と区別できない)。

        :raises ValueError: 相の減る層の µ が直接指定 (``mu_cm``) でない
        """
        keep = set(phase_names)
        indirect = [
            layer.name for layer in self.layers
            if layer.mu_cm is None and any(p not in keep for p in layer.phases)
        ]
        if indirect:
            raise ValueError(
                f"CellLayerStack.restricted_to: 層 {indirect} の µ が直接指定 (mu_cm) でないため相を絞れません — "
                "残った相だけから µ を解き直すと、相集合が変わるたびに強度補正が動きます"
            )
        layers = tuple(
            replace(layer, phases=tuple(p for p in layer.phases if p in keep))
            if any(p not in keep for p in layer.phases) else layer
            for layer in self.layers
        )
        if layers == self.layers:
            return self
        scattering = self.scattering_layers
        if scattering is None:
            scattering = tuple(layer.name for layer in self.layers if layer.phases)
        return replace(self, layers=layers, scattering_layers=scattering)

    @property
    def phase_layers(self) -> dict[str, int]:
        """相名 → 層の索引。"""
        return {phase: k for k, layer in enumerate(self.layers) for phase in layer.phases}

    def layer_displacements_mm(self, transmission: bool, entry: "float | None" = None) -> tuple[float, ...]:
        """各層の入射面 (透過) / 表面 (反射) の変位 s_k = s₀ ∓ Σ_{j<k} t_j。

        透過は下流ほど**小さく** (線源から遠ざかる)、反射は深いほど**大きく** (内側へ) なる。
        """
        s0 = self.entry_displacement_mm if entry is None else float(entry)
        sign = -1.0 if transmission else 1.0
        out, depth = [], 0.0
        for layer in self.layers:
            out.append(s0 + sign * depth)
            depth += layer.thickness_mm
        return tuple(out)

    def with_fixed(
        self, entry_displacement_mm: float, mu_cm: "Mapping[str, float] | None" = None
    ) -> "CellLayerStack":
        """系列で固定する形 (設計 §6.3): s₀ を固定し、µ をアンカーで解いた値の直接指定に置き換える。

        µ を差し替える層は他の µ の指定 (目付量・充填率・プリセット・充填物・添加物) を外す —
        フレームごとに解き直すと、リチウム化で組成が変わるたびに強度補正が動き相分率の変化と区別できない。
        """
        layers = tuple(
            replace(
                layer, mu_cm=float(mu_cm[layer.name]), areal_loading_mg_cm2=None,
                packing_fraction=None, material=None, pore_fill=None, additives=(),
            ) if mu_cm is not None and layer.name in mu_cm else layer
            for layer in self.layers
        )
        return replace(
            self, layers=layers, entry_displacement_mm=float(entry_displacement_mm),
            refine_displacement=False,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "layers": [layer.to_dict() for layer in self.layers],
            "radius_mm": self.radius_mm,
            "incidence_deg": self.incidence_deg,
            "entry_displacement_mm": self.entry_displacement_mm,
            "refine_displacement": self.refine_displacement,
            "terms": sorted(self.terms) if self.terms is not None else None,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "CellLayerStack":
        s = "CellLayerStack"
        return cls(
            layers=spec_required(d, "layers", s, _layers),
            radius_mm=spec_required(d, "radius_mm", s, check_float),
            incidence_deg=spec_value(d, "incidence_deg", s, 90.0, check_float),
            entry_displacement_mm=spec_value(d, "entry_displacement_mm", s, 0.0, check_float),
            refine_displacement=spec_value(d, "refine_displacement", s, True, check_bool),
            terms=spec_value(d, "terms", s, None, _terms),
        )


# ---------------------------------------------------------------------------
# µ の解決
# ---------------------------------------------------------------------------

_R_E_CM = 2.8179403262e-13
_N_A = 6.02214076e23
_MEC2_KEV = 510.99895
_HC_KEV_A = 12.398419843


def _trapezoid(y: np.ndarray, x: np.ndarray) -> float:
    """台形積分 (``np.trapezoid`` は numpy 2.0 から — 下限 numpy>=1.26 でも動くよう自前で持つ)。"""
    return float(np.sum((y[1:] + y[:-1]) * np.diff(x)) / 2.0)


def _element_symbol(raw: str) -> str:
    """``"Ni+3"`` / ``"O-2"`` / ``"Li1+"`` → 元素記号。"""
    match = re.match(r"[A-Z][a-z]?", raw.strip())
    if match is None:
        raise ValueError(f"元素記号を読めません: {raw!r}")
    return match.group(0)


@lru_cache(maxsize=None)
def atomic_cross_section_cm2(symbol: str, wavelength_A: float) -> float:
    """原子 1 個の X 線全減衰断面積 [cm²] = 光電吸収 + 干渉性散乱 + 非干渉性散乱。

    - 光電吸収: ``σ = 2 r_e λ f''`` (Henke の f'', `absorption.mu_from_composition` と同じ)
    - 干渉性 (Rayleigh): ``π r_e² ∫ (1 + cos²2θ) f₀(q)² d(cos 2θ)`` (f₀ は Waasmaier–Kirfel)
    - 非干渉性 (Compton): Klein–Nishina × 非干渉性散乱関数 S ≈ Z − f₀²/Z (Waller–Hartree の粗い近似)

    光電吸収だけだと Mo Kα の Al・NMC で µ を約 10% 過小に見積もる (散乱が効く; Bruker の記録値・
    TOPAS の ``Phase_LAC_1_on_cm`` との比較)。散乱を足すと Cu・Al・黒鉛で 1.5% 以内に入る (T2 の実測)。
    """
    import periodictable

    element = getattr(periodictable, symbol)
    energy = _HC_KEV_A / wavelength_A
    _f1, f2 = element.xray.scattering_factors(energy=energy)
    photo = 2.0 * _R_E_CM * wavelength_A * 1e-8 * float(f2)
    cos2t = np.linspace(-1.0, 1.0, 2001)
    q = 4.0 * np.pi * np.sin(np.arccos(cos2t) / 2.0) / wavelength_A
    f0 = np.asarray(element.xray.f0(q), dtype=float)
    coherent = math.pi * _R_E_CM**2 * _trapezoid((1.0 + cos2t**2) * f0**2, cos2t)
    z = float(element.number)
    incoherent_fn = np.clip(z - f0**2 / z, 0.0, None)
    ratio = 1.0 / (1.0 + (energy / _MEC2_KEV) * (1.0 - cos2t))
    klein_nishina = 0.5 * ratio**2 * (ratio + 1.0 / ratio - (1.0 - cos2t**2))
    incoherent = 2.0 * math.pi * _R_E_CM**2 * _trapezoid(klein_nishina * incoherent_fn, cos2t)
    return photo + coherent + incoherent


def _atomic_mass(symbol: str) -> float:
    import periodictable

    return float(getattr(periodictable, symbol).mass)


@dataclass(frozen=True)
class PhaseAbsorption:
    """相 1 つの吸収の性質 (緻密体)。

    :param mass_attenuation_cm2_g: 質量減衰係数 µ/ρ [cm²/g]
    :param density_g_cm3: 結晶密度 ρ [g/cm³]
    """

    mass_attenuation_cm2_g: float
    density_g_cm3: float

    @property
    def mu_dense_cm(self) -> float:
        return self.mass_attenuation_cm2_g * self.density_g_cm3


def phase_absorption(
    atoms_per_cell: "Mapping[str, float]", cell_volume_A3: float, wavelength_A: float
) -> PhaseAbsorption:
    """胞内容 (元素 → 個数, 対称展開後 × 占有率) と胞体積から相の µ/ρ と結晶密度を求める。"""
    if cell_volume_A3 <= 0 or not math.isfinite(cell_volume_A3):
        raise ValueError(f"胞体積が正でありません: {cell_volume_A3!r}")
    counts: dict[str, float] = {}
    for raw, n in atoms_per_cell.items():
        symbol = _element_symbol(raw)
        counts[symbol] = counts.get(symbol, 0.0) + float(n)
    mass_g = sum(n * _atomic_mass(sym) for sym, n in counts.items()) / _N_A
    if mass_g <= 0:
        raise ValueError(f"胞内容の質量が正でありません: {dict(atoms_per_cell)!r}")
    sigma = sum(n * atomic_cross_section_cm2(sym, wavelength_A) for sym, n in counts.items())
    return PhaseAbsorption(sigma / mass_g, mass_g / (cell_volume_A3 * 1e-24))


def _formula_counts(formula: str) -> dict[str, float]:
    import periodictable

    parsed = periodictable.formula(formula)
    return {str(element): float(n) for element, n in parsed.atoms.items()}


def _formula_mass_attenuation(formula: str, wavelength_A: float) -> float:
    """化学式の µ/ρ [cm²/g]。"""
    counts = _formula_counts(formula)
    mass = sum(n * _atomic_mass(sym) for sym, n in counts.items())
    sigma = sum(n * atomic_cross_section_cm2(sym, wavelength_A) for sym, n in counts.items())
    return sigma * _N_A / mass


def _material_mu_cm(key: str, wavelength_A: float) -> float:
    material = CELL_MATERIALS[key]
    return _formula_mass_attenuation(material.formula, wavelength_A) * material.density_g_cm3


def _additive_formula_and_density(key: str) -> "tuple[str, float | None]":
    """添加物のキー (プリセット名か化学式) → (化学式, 密度 [g/cm³] か None)。"""
    if key in CELL_MATERIALS:
        material = CELL_MATERIALS[key]
        return material.formula, material.density_g_cm3
    counts = _formula_counts(key)
    if len(counts) == 1:
        import periodictable

        density = getattr(periodictable, next(iter(counts))).density
        return key, (float(density) if density else None)
    return key, None


@dataclass(frozen=True)
class ResolvedMu:
    """層の実効線減衰係数。

    :param mu_cm: µ_eff [1/cm]
    :param source: 出どころ (``loading`` / ``packing`` / ``material`` / ``direct`` / ``dense``)
    """

    mu_cm: float
    source: str


def _phase_mean(layer: CellLayer, phases: "Mapping[str, PhaseAbsorption]") -> PhaseAbsorption:
    """層の相の µ/ρ と ρ の単純平均 (順序に依らない)。相ごとの差が 10% を超えたら拒否する。"""
    missing = [p for p in layer.phases if p not in phases]
    if missing:
        raise ValueError(f"層 {layer.name!r} の相 {missing} の吸収の性質がありません")
    values = [phases[p] for p in layer.phases]
    for label, series in (
        ("µ/ρ", [v.mass_attenuation_cm2_g for v in values]),
        ("結晶密度", [v.density_g_cm3 for v in values]),
    ):
        low, high = min(series), max(series)
        if low <= 0 or (high - low) / low > MULTIPHASE_SPREAD_LIMIT:
            detail = ", ".join(f"{p}={x:.4g}" for p, x in zip(layer.phases, series))
            raise ValueError(
                f"層 {layer.name!r} の相ごとの {label} が {MULTIPHASE_SPREAD_LIMIT:.0%} を超えて食い違います "
                f"({detail}) — 相の平均で µ を出す前提が成り立ちません。mu_cm を直接与えるか、相を別の層に"
                "分けてください"
            )
    return PhaseAbsorption(
        sum(v.mass_attenuation_cm2_g for v in values) / len(values),
        sum(v.density_g_cm3 for v in values) / len(values),
    )


def resolve_layer_mu(
    layer: CellLayer, phases: "Mapping[str, PhaseAbsorption]", wavelength_A: float
) -> ResolvedMu:
    """層の実効 µ [1/cm] を解く (設計 §4.4)。同じ入力からは常に同じ値 (純関数)。

    ============================  =====================================================
    指定                           µ_eff
    ============================  =====================================================
    ``areal_loading_mg_cm2 = L``   (µ/ρ)_mix × (L/1000) / (t_mm/10)
    ``packing_fraction = f``       f × µ_dense(相)  (添加物は無視)
    ``material`` (+ ``f``)         プリセットの (組成, 密度) から。f があれば掛ける
    ``mu_cm``                      そのまま
    何も無く相がある               µ_dense(相)  (充填率 1 — 箔)
    ============================  =====================================================

    空隙の充填物 (``pore_fill``) は µ_eff = µ_固体 + (1 − φ)·µ_fill で足す (φ = 固体の体積分率)。

    :param phases: 相名 → :class:`PhaseAbsorption` (層の相の分だけあればよい)
    :raises ValueError: 多相の層で相の µ/ρ・密度が食い違う / 目付量から出した φ が 1 を超える /
        充填物の計算に要る添加物の密度が分からない
    """
    basis = layer.mu_basis
    if basis == "direct":
        return ResolvedMu(float(layer.mu_cm), basis)  # type: ignore[arg-type]
    t_cm = layer.thickness_mm / 10.0
    phi = 1.0
    if basis == "material":
        fraction = layer.packing_fraction if layer.packing_fraction is not None else 1.0
        mu = fraction * _material_mu_cm(layer.material, wavelength_A)  # type: ignore[arg-type]
        phi = fraction
    else:
        mean = _phase_mean(layer, phases)
        if basis == "packing":
            phi = float(layer.packing_fraction)  # type: ignore[arg-type]
            mu = phi * mean.mu_dense_cm
        elif basis == "dense":
            mu = mean.mu_dense_cm
        else:  # loading
            loading_g_cm2 = float(layer.areal_loading_mg_cm2) / 1000.0  # type: ignore[arg-type]
            w_add = sum(fraction for _key, fraction in layer.additives)
            mac = (1.0 - w_add) * mean.mass_attenuation_cm2_g + sum(
                fraction * _formula_mass_attenuation(_additive_formula_and_density(key)[0], wavelength_A)
                for key, fraction in layer.additives
            )
            mu = mac * loading_g_cm2 / t_cm
            inverse_density = (1.0 - w_add) / mean.density_g_cm3
            unknown_density: list[str] = []
            for key, fraction in layer.additives:
                density = _additive_formula_and_density(key)[1]
                if density is None:
                    unknown_density.append(key)
                else:
                    inverse_density += fraction / density
            if unknown_density:
                if layer.pore_fill is not None:
                    raise ValueError(
                        f"層 {layer.name!r}: 添加物 {unknown_density} の密度が分からないので空隙率 (充填物の量) を"
                        f"出せません。プリセット ({sorted(CELL_MATERIALS)}) で書くか、mu_cm を直接与えてください"
                    )
                phi = float("nan")
            else:
                phi = loading_g_cm2 * inverse_density / t_cm
                if phi > 1.0:
                    raise ValueError(
                        f"層 {layer.name!r}: 目付量 {layer.areal_loading_mg_cm2} mg/cm² と厚み {layer.thickness_mm} mm "
                        f"から出した固体の体積分率が {phi:.3f} > 1 です — 目付量か厚みの入力誤りです"
                    )
    if layer.pore_fill is not None:
        mu += (1.0 - phi) * _material_mu_cm(layer.pore_fill, wavelength_A)
    return ResolvedMu(float(mu), basis)


def cell_layer_warnings(stack: CellLayerStack) -> tuple[str, ...]:
    """入力として受け付けるが利用者に知らせる事柄 (精密化は止めない)。"""
    out = []
    for layer in stack.layers:
        if layer.phases and layer.mu_basis == "dense" and layer.thickness_mm > POROUS_WARNING_THICKNESS_MM:
            out.append(
                f"cell_layers: 層 {layer.name!r} ({layer.thickness_mm * 1000:.0f} µm) は µ の与え方が未指定なので"
                "緻密体 (充填率 1) として µ を解きました。多孔質の電極なら areal_loading_mg_cm2 (目付量) か "
                "packing_fraction を与えてください (緻密な層なら packing_fraction=1.0 を明示すると黙ります)"
            )
    return tuple(out)


# ---------------------------------------------------------------------------
# numpy 参照実装 (INP 展開形の神託)
# ---------------------------------------------------------------------------


def _sin_beta(two_theta_deg: np.ndarray, incidence_deg: float) -> np.ndarray:
    """回折ビームと試料面のなす角 β = 180° − 2θ − ω の sin (透過)。"""
    return np.sin(np.radians(180.0 - two_theta_deg - incidence_deg))


def layer_offset_deg(
    two_theta_deg: "float | np.ndarray", displacement_mm: float, radius_mm: float,
    *, transmission: bool, incidence_deg: float = 90.0,
) -> np.ndarray:
    """層の変位によるピーク位置のずれ Δ2θ [°]。

    透過 (Rowles 式 39): (s/R)·sin2θ/sinω。反射 (TOPAS ``Specimen_Displacement``): −2(s/R)·cosθ。
    """
    tt = np.radians(np.asarray(two_theta_deg, dtype=float))
    ratio = displacement_mm / radius_mm
    if transmission:
        return np.degrees(ratio * np.sin(tt) / math.sin(math.radians(incidence_deg)))
    return np.degrees(-2.0 * ratio * np.cos(tt / 2.0))


def layer_intensity_factor(
    two_theta_deg: "float | np.ndarray",
    layers: "Sequence[tuple[float, float]]",
    index: int,
    *,
    transmission: bool,
    incidence_deg: float = 90.0,
    terms: "frozenset[str]" = DEFAULT_TERMS,
) -> np.ndarray:
    """層 ``index`` にいる相のピーク強度に掛かる係数 (自層・前置層・後置層の積)。

    :param layers: 各層の (厚み [mm], µ [1/cm]) — スタックの順
    """
    tt = np.asarray(two_theta_deg, dtype=float)
    factor = np.ones_like(tt)
    sin_omega = math.sin(math.radians(incidence_deg))
    sin_theta = np.sin(np.radians(tt / 2.0))
    mut = [(t * mu / 10.0) for t, mu in layers]  # µ [1/mm] × t [mm]
    if transmission:
        sin_beta = _sin_beta(tt, incidence_deg)
        if "pre_layers" in terms:
            for j in range(index):
                factor = factor * np.exp(-mut[j] / sin_omega)  # 式 25
        if "post_layers" in terms:
            for j in range(index + 1, len(layers)):
                factor = factor * np.exp(-mut[j] / sin_beta)  # 式 26
        if "self_intensity" in terms:
            p, q = mut[index] / sin_beta, mut[index] / sin_omega
            with np.errstate(divide="ignore", invalid="ignore"):
                general = (np.exp(-p) - np.exp(-q)) / (q - p)
            factor = factor * np.where(np.abs(q - p) < 1e-9, np.exp(-p), general)
    else:
        if "pre_layers" in terms:
            for j in range(index):
                factor = factor * np.exp(-2.0 * mut[j] / sin_theta)  # 式 7
        if "self_intensity" in terms:
            x = 2.0 * mut[index]
            with np.errstate(divide="ignore", invalid="ignore"):
                general = (1.0 - np.exp(-x / sin_theta)) / x  # 式 6 を 2µt で割ったもの
            factor = factor * (np.where(x < 1e-12, 1.0 / sin_theta, general))
    return factor


def layer_profile_kernel(
    two_theta_deg: float, thickness_mm: float, mu_cm: float, radius_mm: float,
    *, incidence_deg: float = 90.0, samples: int = 201,
) -> "tuple[np.ndarray, np.ndarray]":
    """自層の厚みによるピークの非対称な広がり (Rowles 式 36) の畳み込み核 (透過のみ)。

    深さ z の回折体は Δ2θ = ε = −(z/R)·sin2θ/sinω [rad] だけ低角へずれ、入射路 z/sinω と出射路
    (t − z)/sinβ ぶん減衰する。返すのは (ε [°], 面積 1 に規格化した重み)。
    """
    tt = math.radians(two_theta_deg)
    sin_omega = math.sin(math.radians(incidence_deg))
    sin_beta = math.sin(math.radians(180.0 - two_theta_deg - incidence_deg))
    eps_min = -(thickness_mm / radius_mm) * math.sin(tt) / sin_omega
    eps = np.linspace(eps_min, 0.0, samples)
    depth = -eps * radius_mm * sin_omega / math.sin(tt)
    mu = mu_cm / 10.0
    weight = np.exp(-mu * (depth / sin_omega + (thickness_mm - depth) / sin_beta))
    eps_deg = np.degrees(eps)
    area = _trapezoid(weight, eps_deg)
    return eps_deg, weight / area

