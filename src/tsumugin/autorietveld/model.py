"""M7 自動 Rietveld の入出力データモデル (frozen dataclass / Enum)。

GSAS-II 非依存の純データ層。実 CIF/相ファイル + 実データ + 装置パラメータを記述する
入力仕様 (HistogramSpec/PhaseSpec) と、段階解放レシピ (RefinementStage)、
実行結果 (StageResult/AutoRietveldResult/ValidityReport) を提供する。

信頼性: 🔵 設計 architecture.md §2.1、T1 プロトタイプで駆動確認済み。
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Callable, Iterable, Mapping, NoReturn, Sequence, TypeVar

from .._config_spec import (
    check_bool,
    check_float,
    check_int,
    check_str,
    check_str_tuple,
    spec_required,
    spec_value,
)
from .._json import finite_or_none
from .absorption import AbsorberLayer
from .cell_layers import CellLayerStack
from .diagnostics import CovarianceRecord, WeakVariable

T = TypeVar("T")


# ---------------------------------------------------------------------------
# JSON spec の値の検査 (`from_dict` 共通)
# ---------------------------------------------------------------------------
#
# 規則は `_config_spec` (型の検査 ``check_*`` と、往復 spec の null 規則 ``spec_value``) に
# 1 箇所で置く: **キー欠落と null は既定値 (= 未指定)、値があれば型が合うものだけ**。
# ここには本モジュール固有の形 (原子ラベル・2θ 区間・入れ子 spec) だけを足す。


def _path(name: str, value: object) -> str:
    """パス文字列 (Python 呼び出しの ``Path`` も受ける)。"""
    return check_str(name, os.fspath(value) if isinstance(value, os.PathLike) else value)


def _labels(name: str, value: object) -> tuple[str, ...]:
    return check_str_tuple(
        name, value, item="原子ラベル",
        why=" (存在しないラベルは engine が fail-open で黙って無視します)",
    )


def _list_of(
    name: str, value: object, what: str, item: "Callable[[str, object], T]"
) -> tuple[T, ...]:
    """``what`` のリスト。要素は ``item(f"{name}[i]", 要素)`` で検査する (JSON の配列 = list/tuple)。"""
    if not isinstance(value, (list, tuple)):
        raise ValueError(
            f"{name} は{what}のリストである必要があります: {value!r} ({type(value).__name__})"
        )
    return tuple(item(f"{name}[{i}]", v) for i, v in enumerate(value))


def _label_group(name: str, value: object) -> tuple[str, ...]:
    # 平坦な ``["Fe1","Al1"]`` は旧実装で (("F","e","1"), ("A","l","1")) になり拘束が 1 本も
    # 張られなかったので、組の位置に来た文字列は拒む。
    if not isinstance(value, (list, tuple)):
        raise ValueError(
            f"{name} は原子ラベルの組 (リスト) である必要があります: {value!r}。"
            "1 組だけなら [[\"Fe1\", \"Al1\"]] のように入れ子にしてください"
        )
    return _labels(name, value)


def _label_groups(name: str, value: object) -> tuple[tuple[str, ...], ...]:
    return _list_of(name, value, "原子ラベルの組 (リスト)", _label_group)


def _pair(name: str, value: object) -> tuple[float, float]:
    """``[下限, 上限]`` の 2 数値 (3 要素目を黙って捨てない・bool を 1.0 にしない)。"""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{name} は [下限, 上限] の 2 要素である必要があります: {value!r}")
    return (check_float(f"{name}[0]", value[0]), check_float(f"{name}[1]", value[1]))


def _pairs(name: str, value: object) -> tuple[tuple[float, float], ...]:
    return _list_of(name, value, " [下限, 上限] の組", _pair)


def _mapping(name: str, value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(
            f"{name} はオブジェクト (dict) である必要があります: {value!r} ({type(value).__name__})"
        )
    return value


def _profile_bounds(
    name: str, value: object
) -> "dict[str, tuple[float | None, float | None]]":
    """``{GSAS キー: [min, max]}`` (片側 null = その側は自由)。"""
    out: dict[str, tuple[float | None, float | None]] = {}
    for k, v in _mapping(name, value).items():
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            raise ValueError(f"{name}.{k} は [min, max] の 2 要素である必要があります: {v!r}")
        out[str(k)] = tuple(  # type: ignore[assignment]
            None if b is None else check_float(f"{name}.{k}[{i}]", b) for i, b in enumerate(v)
        )
    return out


def _instrument_profile(name: str, value: object) -> "InstrumentProfile":
    return InstrumentProfile.from_dict(_mapping(name, value))


def _cell_layers(name: str, value: object) -> "CellLayerStack":
    return CellLayerStack.from_dict(_mapping(name, value))


def _absorber_layers(name: str, value: object) -> "tuple[AbsorberLayer, ...]":
    return _list_of(
        name, value, "吸収体レイヤー (dict)", lambda n, x: AbsorberLayer.from_dict(_mapping(n, x))
    )


class Radiation(Enum):
    """放射源。背景/プロファイル既定と前方計算の分岐に用いる。"""

    XRAY_LAB = "xray_lab"
    XRAY_SYNCHROTRON = "xray_synchrotron"
    NEUTRON_CW = "neutron_cw"
    NEUTRON_TOF = "neutron_tof"

    @property
    def is_neutron(self) -> bool:
        return self in (Radiation.NEUTRON_CW, Radiation.NEUTRON_TOF)

    @property
    def is_tof(self) -> bool:
        return self is Radiation.NEUTRON_TOF

    @property
    def is_xray(self) -> bool:
        return self in (Radiation.XRAY_LAB, Radiation.XRAY_SYNCHROTRON)


class Geometry(Enum):
    """回折計ジオメトリ。試料変位パラメータの種別選択に用いる。"""

    BRAGG_BRENTANO = "bragg_brentano"  # 反射: sample displacement (Shift)
    DEBYE_SCHERRER = "debye_scherrer"  # 透過/毛細管: sample X,Y displacement


@dataclass(frozen=True)
class InstrumentProfile:
    """標準試料 (NIST SRM 674b CeO2 等) から実測した CW 装置分解能関数 (不変)。

    試料精密化で装置プロファイル (U,V,W/X,Y/SH·L) を固定するための値。装置由来と試料由来の広がりが
    相関して分離できない問題 (Issue #38) への対処で、`HistogramSpec.instrument_profile` に与える。

    :param values: GSAS キー→値 (U,V,W,X,Y,SH/L,Zero の部分集合)
    :param source_rwp: 抽出精密化の最終 Rwp (出典の質; 既定 NaN)
    :param wavelength: 波長 Å (任意・記録用)
    """

    values: Mapping[str, float]
    source_rwp: float = float("nan")
    wavelength: float | None = None

    def to_dict(self) -> dict[str, object]:
        # 非有限の source_rwp (既定 NaN) / wavelength は null で出す — NaN のままだと
        # `HistogramSpec` を ``specs`` として返す ② の応答全体が ``json.dumps(allow_nan=False)`` で
        # 落ちる (精密化を回した後に)。from_dict は null を既定 (NaN / None) へ戻す (inf の
        # source_rwp も NaN に戻る — どちらも「出典の質は不明」)。
        return {
            "values": {str(k): float(v) for k, v in self.values.items()},
            "source_rwp": finite_or_none(self.source_rwp),
            "wavelength": finite_or_none(self.wavelength),
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "InstrumentProfile":
        s = "InstrumentProfile"
        raw = spec_value(d, "values", s, {}, _mapping)
        return cls(
            values={str(k): check_float(f"{s}.values.{k}", v) for k, v in raw.items()},
            source_rwp=spec_value(d, "source_rwp", s, float("nan"), check_float),
            wavelength=spec_value(d, "wavelength", s, None, check_float),
        )


def _finite(subject: str, value: float) -> float:
    if not math.isfinite(value):
        raise ValueError(f"{subject} は有限の数である必要があります: {value!r}")
    return value


@dataclass(frozen=True)
class BackgroundPeak:
    """フレームに依らない**固定の**背景ピーク 1 本 (#249 受け入れ条件 3 / #194)。

    operando セルの窓材・集電体など、試料でなく装置側に由来して位置・幅・強度が系列を通じて変わらない
    ピーク。**精密化変数を 1 つも増やさない** — 値は系列のフレーム不変プロファイル (全フレームの下位
    パーセンタイル等) から測って与え、どの段でも動かさない。除外窓 (``excluded_regions``) と違い
    その 2θ のデータを捨てずに済む。

    観測パターンの空間にそのまま足す擬 Voigt で、Lorentz-偏光因子・相のスケール・放射の二重線の
    畳み込みを**受けない** (``area`` は観測強度の積分値そのもの)。Kα1/Kα2 の二重線として見えるピークは
    2 本の BackgroundPeak として与える。

    :param position: ピーク位置 [°2θ] (CW のみ。TOF には未対応)
    :param fwhm: 半値全幅 [°2θ] (> 0)
    :param area: 積分強度 [観測強度 × °2θ] (≥ 0)
    :param lorentzian_fraction: 擬 Voigt のローレンツ成分の割合 (0 = ガウス, 1 = ローレンツ)
    """

    position: float
    fwhm: float
    area: float
    lorentzian_fraction: float = 0.5

    def __post_init__(self) -> None:
        s = "BackgroundPeak"
        for name in ("position", "fwhm", "area", "lorentzian_fraction"):
            _finite(f"{s}.{name}", getattr(self, name))
        if self.fwhm <= 0:
            raise ValueError(f"{s}.fwhm は正である必要があります: {self.fwhm!r}")
        if self.area < 0:
            raise ValueError(f"{s}.area は 0 以上である必要があります: {self.area!r}")
        if not 0.0 <= self.lorentzian_fraction <= 1.0:
            raise ValueError(
                f"{s}.lorentzian_fraction は 0 から 1 の範囲である必要があります: "
                f"{self.lorentzian_fraction!r}"
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "position": self.position,
            "fwhm": self.fwhm,
            "area": self.area,
            "lorentzian_fraction": self.lorentzian_fraction,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "BackgroundPeak":
        s = "BackgroundPeak"
        return cls(
            position=spec_required(d, "position", s, check_float),
            fwhm=spec_required(d, "fwhm", s, check_float),
            area=spec_required(d, "area", s, check_float),
            lorentzian_fraction=spec_value(d, "lorentzian_fraction", s, 0.5, check_float),
        )


#: 球面調和の項の名前。TOPAS は Laue 群で書き分ける (実 tc.exe の ``.out``, 2026-11-04 実測):
#: 立方晶以外は ``y20`` / ``y22p`` / ``y44m`` …、立方晶は立方調和 ``k41`` / ``k61`` / ``k62`` / ``k81`` …
#: (``p``/``m`` は付かない)。2 桁目の数字が次数。
_HARMONIC_NAME = re.compile(r"^(?:y\d\d[pm]?|k\d\d)$")

#: 0 次の項 (系統ごと)。規格化の基準で常に 1 — 係数としては渡さない。
SPHERICAL_HARMONIC_ORIGINS = frozenset({"y00", "k00"})


#: 球面調和の選択配向の最大次数。**TOPAS 7 の tc.exe は ``sh_order`` 10 以上で異常終了する**
#: (#292, 2026-11-21 実測: Fm-3m・Pm-3・P4/mmm・P6/mmm・P-1 のどれも 8 は完走・10/12/… は
#: 異常終了)。固定の選択配向 (TOPAS 専用) と TOPAS の ``preferred_orientation`` 段が共有する。
PREFERRED_ORIENTATION_MAX_ORDER = 8


@dataclass(frozen=True)
class FixedPreferredOrientation:
    """球面調和の選択配向を**この係数で固定する** (#249 受け入れ条件 3 / #194)。

    その相が支配的な代表フレームで 1 回決め、系列の全フレームで固定するのに用いる。係数は
    精密化結果の ``preferred_orientation`` (相名 → ``"h<索引>"`` → この形) を**そのまま**渡す —
    項の名前と組はエンジンが空間群 (Laue 群) から決めるので、手で組まない。

    :param order: 球面調和の次数 (偶数, 2–8)
    :param coefficients: 項 → 係数 (0 次の ``y00``/``k00`` を除く。0 次は常に 1 で固定)。立方晶は
        立方調和 (``k41`` …) で、``y`` 系と混ぜない (混ぜた行は tc.exe が異常終了する)。立方晶の
        2 次は 0 次しか無いので空になる
    """

    order: int
    coefficients: Mapping[str, float]

    def __post_init__(self) -> None:
        s = "FixedPreferredOrientation"
        if isinstance(self.order, bool) or not isinstance(self.order, int):
            raise ValueError(f"{s}.order は整数である必要があります: {self.order!r}")
        if self.order < 2 or self.order > PREFERRED_ORIENTATION_MAX_ORDER or self.order % 2:
            raise ValueError(
                f"{s}.order は 2 から {PREFERRED_ORIENTATION_MAX_ORDER} の偶数である必要があります: "
                f"{self.order!r}"
            )
        for name, value in self.coefficients.items():
            if (
                not isinstance(name, str) or not _HARMONIC_NAME.match(name)
                or name in SPHERICAL_HARMONIC_ORIGINS
            ):
                raise ValueError(
                    f"{s}.coefficients の項名 {name!r} が球面調和の項 (y20, y22p, y44m … / 立方晶は "
                    "k41, k61, k62 …; 0 次の y00/k00 を除く) ではありません。精密化結果の "
                    "preferred_orientation をそのまま渡してください"
                )
            if int(name[1]) > self.order:
                raise ValueError(f"{s}.coefficients の項 {name!r} は次数 {self.order} を超えます")
            _finite(f"{s}.coefficients.{name}", value)
        if len({name[0] for name in self.coefficients}) > 1:
            raise ValueError(
                f"{s}.coefficients に球面調和 (y…) と立方調和 (k…) が混在しています: "
                f"{sorted(self.coefficients)}。項の系統は相の Laue 群で決まります"
            )

    def __hash__(self) -> int:
        # 係数は dict なので自動生成の hash は落ちる — 落ちると `PhaseSpec` 全体が hash できなくなる
        # (#115 の `TargetComposition` と同じ: 値ハッシュを使う経路が固定のときだけ壊れる)。
        return hash((self.order, tuple(sorted(self.coefficients.items()))))

    def to_dict(self) -> dict[str, object]:
        return {"order": self.order, "coefficients": dict(self.coefficients)}

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "FixedPreferredOrientation":
        s = "FixedPreferredOrientation"
        raw = spec_value(d, "coefficients", s, {}, _mapping)
        return cls(
            order=spec_required(d, "order", s, check_int),
            coefficients={str(k): check_float(f"{s}.coefficients.{k}", v) for k, v in raw.items()},
        )


def _background_peaks(name: str, value: object) -> "tuple[BackgroundPeak, ...]":
    return _list_of(
        name, value, "背景ピーク (dict)", lambda n, x: BackgroundPeak.from_dict(_mapping(n, x))
    )


def _fixed_preferred_orientation(name: str, value: object) -> FixedPreferredOrientation:
    return FixedPreferredOrientation.from_dict(_mapping(name, value))


@dataclass(frozen=True)
class CalibrationResult:
    """標準試料からの波長・ゼロ点較正の結果 (Issue #61)。

    格子を認証値に固定した標準試料精密化で得た**実効波長** (Lam)・ゼロ点・装置プロファイルを保持する。
    実効波長は装置ラインシェイプ (非対称) のバイアスを吸収した値で、同一光学系の試料に適用すると
    系統シフトが相殺し正しい格子定数を与える。

    :param wavelength: 較正後の実効波長 [Å]
    :param wavelength_init: 入力波長 [Å]
    :param zero: 較正後のゼロ点 [°2θ]
    :param profile: 装置プロファイル (U,V,W,X,Y,SH/L の部分集合)
    :param reference_cell: 固定した認証格子 (a,b,c,α,β,γ)
    :param source_rwp: 較正精密化の最終 Rwp [%]
    """

    wavelength: float
    wavelength_init: float
    zero: float
    profile: Mapping[str, float]
    reference_cell: tuple[float, float, float, float, float, float]
    source_rwp: float = float("nan")

    @property
    def ppm_shift(self) -> float:
        """入力波長からの相対シフト [ppm] (実効波長 − 入力) / 入力 × 1e6。"""
        if self.wavelength_init == 0.0:
            return float("nan")
        return 1e6 * (self.wavelength - self.wavelength_init) / self.wavelength_init

    def to_instrument_profile(self) -> "InstrumentProfile":
        """装置プロファイル + Zero を `InstrumentProfile` に写す (試料精密化での固定用)。"""
        vals = {str(k): float(v) for k, v in self.profile.items()}
        vals["Zero"] = float(self.zero)
        return InstrumentProfile(values=vals, source_rwp=self.source_rwp,
                                 wavelength=self.wavelength)

    def to_dict(self) -> dict[str, object]:
        return {
            "wavelength": self.wavelength,
            "wavelength_init": self.wavelength_init,
            "zero": self.zero,
            "profile": {str(k): float(v) for k, v in self.profile.items()},
            "reference_cell": list(self.reference_cell),
            "source_rwp": self.source_rwp,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "CalibrationResult":
        cell = tuple(float(v) for v in d["reference_cell"])  # type: ignore[arg-type]
        return cls(
            wavelength=float(d["wavelength"]),  # type: ignore[arg-type]
            wavelength_init=float(d["wavelength_init"]),  # type: ignore[arg-type]
            zero=float(d["zero"]),  # type: ignore[arg-type]
            profile={str(k): float(v) for k, v in dict(d.get("profile", {})).items()},  # type: ignore[union-attr]
            reference_cell=cell,  # type: ignore[arg-type]
            source_rwp=float(d.get("source_rwp", float("nan"))),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class HistogramSpec:
    """観測ヒストグラム 1 本の入力仕様。

    :param data_path: 観測データファイル (.xra/.gsa/.fxye/.xye 等)
    :param instrument_path: 装置パラメータファイル (.prm/.instprm)
    :param radiation: 放射源
    :param geometry: 回折計ジオメトリ
    :param data_format: GSAS-II importer 種別 ("GSAS"/"FXYE"/"XYE")
    :param bank: TOF の複数フレーム/バンク選択 (1 始まり, None なら既定)
    :param two_theta_limits: 精密化に用いる下限/上限 (None なら全域)
    :param excluded_regions: 使用域内部で除外する 2θ 区間の列 (Issue #53)。寄生線/アーチファクト等、
        データファイル自体を事前マスクせずに内部区間を精密化から除外したい場合に用いる。GSAS-II の
        ``hist.data['Limits']`` は ``[(orig_min, orig_max), [used_lo, used_hi], *excluded_pairs]`` の
        構造を持ち、``set_refinements({'Exclude': ...})`` キーは存在しない (実測で例外)。本フィールドは
        engine が使用域設定後に ``[lo, hi]`` を直接 append する。既定 () (除外なし; 後方互換)。
    :param temperature: 測定温度 (K)。複数ヒストグラム間の温度差吸収判定に用いる
        (`recipe.has_temperature_difference`、GSAS/TOPAS 共通)。**測定温度はここに入れる** —
        `PhaseSpec.temperature` はどのエンジンも読まない
    """

    data_path: str
    instrument_path: str
    radiation: Radiation
    geometry: Geometry
    data_format: str = "GSAS"
    bank: int | None = None
    two_theta_limits: tuple[float, float] | None = None
    excluded_regions: tuple[tuple[float, float], ...] = ()
    temperature: float | None = None
    weight: float = 1.0
    """ヒストグラム重み係数 (GSAS-II wtFactor)。joint 精密化で相対重みを調整する (既定 1.0)。
    XRD 支配の joint で中性子を上げ重みする等に用いる (>1 で当該ヒストグラムを優先)。"""
    absorption: float = 0.0
    """試料吸収係数の初期値 (GSAS-II Sample Parameters Absorption)。TOF 中性子は λ(=TOF) 依存吸収を
    与える (μR 相当)。recipe の "absorption" 段階で解放する。既定 0.0 (無補正)。"""
    instrument_profile: "InstrumentProfile | None" = None
    """標準試料から実測した装置分解能関数 (Issue #38)。指定時、engine は値を instprm に seed し、
    段階解放で U,V,W/X,Y/SH·L を**解放しない** (固定)。試料広がりは size/mustrain が担う。既定 None
    (未指定なら従来どおり装置プロファイルを解放; 後方互換)。"""
    profile_bounds: "Mapping[str, tuple[float | None, float | None]] | None" = None
    """装置パラメータの物理拘束 {GSAS キー: (min, max)} (None で片側自由)。指定時、engine が
    GSAS parmMin/parmMax を登録する (占有率 [0,1] 拘束と同機構)。分解能抽出で U,W,X,Y≥0 を課し、
    相関非物理解 (負の Lorentzian) を避け**転写可能** (全域 FWHM 正) な分解能を得るのに用いる。
    既定 None (拘束なし; 後方互換)。"""
    absorber_layers: tuple[AbsorberLayer, ...] = ()
    """固定吸収体レイヤー (operando/in-situ セルの電解液層・窓材, Issue #54)。ビーム路に固定
    厚みの吸収体があると回折ビーム路長が 2θ 依存 (平板透過: t/cos2θ) になり、高角ほど強く
    吸収される。engine がヒストグラム読込直後に `absorption.apply_absorption_correction` で
    Yobs/weight へ角度依存の補正を掛ける (定数部はスケール因子と縮退するため含めない)。
    既定 () (補正なし; 後方互換)。"""
    background_peaks: tuple[BackgroundPeak, ...] = ()
    """フレームに依らない固定の背景ピーク (`BackgroundPeak`, #249 受け入れ条件 3)。精密化変数を増やさない。
    **TOPAS 経路だけが実装**しており、GSAS 経路は精密化の前に拒否する。既定 () (なし)。"""
    fixed_zero_deg: float | None = None
    """ゼロ点 [°2θ] をこの値で**固定**する (どの段でも解放しない; 装置ファイルの Zero より優先)。
    装置由来で系列を通じて変わらないゼロ点を代表フレームで 1 回決め、全フレームで固定するのに用いる
    (#249 受け入れ条件 3)。CW のみ。**TOPAS 経路だけが実装**しており、GSAS 経路は精密化の前に拒否する。
    既定 None (従来どおり装置ファイルの値から始め、``displacement`` 段で解放する)。"""
    cell_layers: "CellLayerStack | None" = None
    """電池 operando セルの層の積み重ね (`cell_layers.CellLayerStack`)。各相を層に置き、層の位置による
    ピークのずれ (入射面の変位 1 自由度、``cell_displacement`` 段で解放) と層ごとの吸収を補正する。
    **TOPAS 経路だけが実装**しており、GSAS 経路は精密化の前に拒否する (GSAS-II に相ごとの試料変位が無い)。
    既定 None (補正なし)。設計 ``docs/design/topas-cell-layer-corrections``。"""

    def to_dict(self) -> dict[str, object]:
        """MCP JSON 露出用に素の型 dict へ写像する (Enum→値文字列, tuple→list)。"""
        return {
            "data_path": self.data_path,
            "instrument_path": self.instrument_path,
            "radiation": self.radiation.value,
            "geometry": self.geometry.value,
            "data_format": self.data_format,
            "bank": self.bank,
            "two_theta_limits": list(self.two_theta_limits)
            if self.two_theta_limits is not None
            else None,
            "excluded_regions": [list(r) for r in self.excluded_regions]
            if self.excluded_regions
            else [],
            "temperature": self.temperature,
            "weight": self.weight,
            "absorption": self.absorption,
            "instrument_profile": self.instrument_profile.to_dict()
            if self.instrument_profile is not None
            else None,
            "profile_bounds": {k: [lo, hi] for k, (lo, hi) in self.profile_bounds.items()}
            if self.profile_bounds is not None
            else None,
            "absorber_layers": [layer.to_dict() for layer in self.absorber_layers],
            "background_peaks": [peak.to_dict() for peak in self.background_peaks],
            "fixed_zero_deg": self.fixed_zero_deg,
            "cell_layers": self.cell_layers.to_dict() if self.cell_layers is not None else None,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "HistogramSpec":
        """to_dict の逆写像 (往復同型)。未知の余分キーは無視する。

        キー欠落/null は既定値、型違いは ValueError (`_config_spec.spec_value` の規則)。
        """
        s = "HistogramSpec"
        return cls(
            data_path=spec_required(d, "data_path", s, _path),
            instrument_path=spec_required(d, "instrument_path", s, _path),
            radiation=Radiation(d["radiation"]),
            geometry=Geometry(d["geometry"]),
            data_format=spec_value(d, "data_format", s, "GSAS", check_str),
            bank=spec_value(d, "bank", s, None, check_int),
            two_theta_limits=spec_value(d, "two_theta_limits", s, None, _pair),
            excluded_regions=spec_value(d, "excluded_regions", s, (), _pairs),
            temperature=spec_value(d, "temperature", s, None, check_float),
            weight=spec_value(d, "weight", s, 1.0, check_float),
            absorption=spec_value(d, "absorption", s, 0.0, check_float),
            instrument_profile=spec_value(d, "instrument_profile", s, None, _instrument_profile),
            profile_bounds=spec_value(d, "profile_bounds", s, None, _profile_bounds),
            absorber_layers=spec_value(d, "absorber_layers", s, (), _absorber_layers),
            background_peaks=spec_value(d, "background_peaks", s, (), _background_peaks),
            fixed_zero_deg=spec_value(d, "fixed_zero_deg", s, None, check_float),
            cell_layers=spec_value(d, "cell_layers", s, None, _cell_layers),
        )


@dataclass(frozen=True)
class PhaseSpec:
    """相 1 つの入力仕様 (実構造)。

    :param structure_path: 構造ファイル (CIF / GSAS .EXP)
    :param phase_name: プロジェクト内の相名
    :param format_hint: GSAS-II importer ヒント ("CIF"/"EXP")
    :param mixed_occupancy_groups: 混合占有サイトを共有する原子ラベルの組の列。
        例: (("Fe1","Al1"), ("Al2","Fe2")) — 各組で占有率和=1 制約と Uiso 等価制約を張る
    :param free_occupancy_labels: 単独で占有率を解放する原子ラベル (和=1 制約なし)。
        例: ("Ow",) — 部分占有のゼオライト水など、共有サイトでない部分占有サイトの占有率精密化に用いる
    :param occupancy_equiv_groups: 占有率を等値拘束する原子ラベルの組の列 (add_EquivConstr)。
        例: (("O1","DO11","DO12"),) — D₂O の D 占有率を親水 O に等値し 1 変数として精密化する
        (水フラクションと D 量を連動させる)
    :param free_uiso_labels: Uiso を解放する原子ラベルを限定する。**「未指定」と「明示的に空」を
        型で分ける** (Issue #189/#211): ``None`` = 未指定 (uiso 段階で全原子を解放) /
        ``()`` = 明示的に凍結 (1 原子も解放しない) / 非空 = その原子だけ解放。
        例: ("Cu","Na1","Na2","O1","O3","Ow") — 重原子/可動陽イオン/水のみ Uiso 解放し、軽元素
        framework (C/N) や占有率 0 のゴースト原子の Uiso 発散/負値を防ぐ (heavy-atom + 無秩序構造の定石)。
        ⚠ 旧実装は既定が ``()`` で engine が ``or`` フォールバックしていたため、``()`` を渡すと
        **凍結したつもりで全原子が解放**されていた (#189)。少数相の ADP を凍結したいだけなら
        ``free_uiso_labels=()`` か `frozen_uiso_labels` を使う
    :param temperature: 相に付随する温度 (K) の**記録のみ** (メタデータ)。**どの精密化エンジン
        (GSAS-II / TOPAS) も読まない** — 入れても精密化は何も変わらない。ヒストグラム間の温度差の
        吸収 (静水圧歪み Dij の段) は `HistogramSpec.temperature` だけで判定する
        (`recipe.has_temperature_difference`、TOPAS 経路も同じ関数)。測定温度は測定の属性なので
        ヒストグラムに入れる。⚠ 旧 docstring は温度差の判定に使うと書いていたが、一度も読まれて
        いなかった。v0.1 公開済みの位置引数と JSON 往復 (`to_dict`/`from_dict`、workbench の
        project.json と表示) のために残す。非推奨警告は出さない — 取り除けないうえ、警告が届くのは
        Python の呼び手だけで、誤用しうる ③ (JSON で呼ぶ) には届かないため。`ReviseStructure` では
        改訂できない (改訂しても再精密化が変わらないので拒否する)

    原子ラベルを名指すフィールド (`PHASE_SPEC_LABEL_FIELDS` / `PHASE_SPEC_GROUP_FIELDS`) は、相の
    構造ファイルの原子ラベルと**完全一致**で書く。相に無いラベル等は、どちらのエンジンも相を読んだ
    直後・精密化の前に `check_phase_spec_labels` が `InvalidPhaseSpecError` で拒否する。
    """

    structure_path: str
    phase_name: str
    format_hint: str = "CIF"
    mixed_occupancy_groups: tuple[tuple[str, ...], ...] = ()
    free_occupancy_labels: tuple[str, ...] = ()
    occupancy_equiv_groups: tuple[tuple[str, ...], ...] = ()
    free_uiso_labels: tuple[str, ...] | None = None
    position_equiv_groups: tuple[tuple[str, ...], ...] = ()
    occupancy_sum_groups: tuple[tuple[str, ...], ...] = ()
    frozen_coord_labels: tuple[str, ...] = ()
    """座標を**解放しない**原子ラベル (coords 段で除外)。剛体的に理想幾何へ固定したい原子
    (例: 無秩序水の D/H を O–D=0.96Å の初期幾何に据置き orientation のみを別途評価する) に用いる。
    占有率/Uiso の解放とは独立 (座標だけ凍結)。既定 () (従来どおり一般位置は全解放)。"""
    refine_cell: bool = True
    """当該相の格子 (単位胞) を精密化するか (Issue #47)。``False`` なら engine の "cell" 段で
    Cell 解放をスキップし、格子を初期値に固定する。副相/不純物相の相分率が 0 近傍に落ちると
    無拘束の格子が発散し、``_cells_physical`` ガードが段全体を revert して主相の格子精密化まで
    巻き添えにする問題を回避する。格子が既知参照と一致する副相 (例 hollandite 不純物) に用いる。
    既定 True (全相解放; 後方互換)。"""
    temperature: float | None = None
    frozen_uiso_labels: tuple[str, ...] = ()
    """Uiso を**解放しない**原子ラベル (uiso 段で除外)。`frozen_coord_labels` (上) の ADP 版で、
    `free_uiso_labels` が解決した集合から差し引く (**両方に現れたら凍結が勝つ**)。

    用途は多相の少数相 — 少数相の Uiso を自由にすると発散し (10^8–10^9 Å² を実測)、
    Debye-Waller 因子が実質 0 になって **Bragg 強度を出さないのに重量分率だけ大きい「幽霊相」**
    になる (Issue #209)。相まるごと凍結したいなら `free_uiso_labels=()`、相の一部だけ
    (例 無秩序水の D/H) 凍結したいなら本フィールドを使う。既定 () (凍結なし)。

    ⚠ **位置は末尾**である — 対になる `frozen_coord_labels` の隣に置きたくなるが、本 dataclass は
    v0.1 として公開済みで、途中に挿入すると外部の位置引数呼び出しが**黙って別フィールドへ**入る
    (`tests/autorietveld/test_frozen_uiso.py::test_phase_spec_field_order_is_append_only` が強制)。"""
    uiso_equiv_groups: tuple[tuple[str, ...], ...] = ()
    """Uiso を等値拘束する原子ラベルの組の列 (`add_EquivConstr`, fit-then-judge P1a)。
    例: (("O1","O2","O3"),) — 同じ元素・配位環境の原子の Uiso を 1 変数にまとめ、少ない情報から
    個別の Uiso を無理に決めない (fit-then-judge のテンプレートが組を決めて渡す)。

    混合占有の Uiso 等価 (`mixed_occupancy_groups`) と同じ原子を含む組は**推移的に合併して
    1 回だけ張る** (二重拘束を避ける, `constraint_groups.merge_equiv_groups`)。組の原子は
    **全員が解放されているか全員が凍結されているか**でなければならず、一部だけに Uiso の
    フラグが立つのは不正 — free/frozen_uiso_labels で静的に割れる組・相に無いラベル・2 原子未満の
    組は**精密化の前に**例外 (② では error dict)。元素ランクの段で割れるときはその段の例外 →
    既存の revert 経路に載る (理由は段の note と ledger)。既定 () (張らない)。
    ⚠ 末尾追加のみ (上の `frozen_uiso_labels` と同じ理由)。"""
    fix_polar_origin: bool = False
    """極性空間群で原点を固定するか (fit-then-judge P1a)。極性方向へ全原子を一斉に並進しても
    強度は変わらないので、その方向の座標が自由な原子を**全員**精密化すると原点が決まらない
    (GSAS-II は警告するだけで固定しない)。True なら、その場合に限り最も散乱の強い原子 (X 線の
    原子番号) でその方向の座標の一次結合を 1 本固定する (`constraint_groups.polar_origin_constraints`:
    c 極性 → dAz の hold、菱面体軸の [111] 極性 → 一般位置なら dAx+dAy+dAz=0、(x,x,x) 上なら
    dAx の hold)。1 原子でも凍結されていれば原点はそれで決まっているので何もしない
    (site symmetry を解釈できない原子は engine が座標を凍結するので、同じく原点を決めている)。
    固定は精密化の前に 1 回だけ張る静的な拘束なので、**元素ランクで座標を一部の原子だけ解放する
    段 (`coords: <int>`) とは組み合わせられない** (その段では固定原子以外が凍結されて原点は既に
    決まっており、固定が実在の自由度を消す) — 組み合わせたら例外。固定どうしが重なるときも例外。
    既定 False。"""
    fixed_preferred_orientation: FixedPreferredOrientation | None = None
    """選択配向 (球面調和) を**この係数で固定**する (`FixedPreferredOrientation`, #249 受け入れ条件 3)。
    その相が支配的な代表フレームで決めた値を系列の全フレームで固定するのに用いる。``preferred_orientation``
    段もこの相の係数は解放しない。**TOPAS 経路だけが実装**しており、GSAS 経路は精密化の前に拒否する。
    既定 None (従来どおり)。"""
    fixed_crystallite_size_nm: float | None = None
    """結晶子サイズ [nm] (等方ローレンツ) をこの値で**固定**する (#249 受け入れ条件 3)。size と
    microstrain が縮退する系で、size を固定して microstrain だけを解放するのに用いる — ``size_strain``
    段はこの相では microstrain だけを解放する。CW のヒストグラムにだけ張る (TOF には対応物が無い)。
    **TOPAS 経路だけが実装**しており、GSAS 経路は精密化の前に拒否する。既定 None (従来どおり)。"""

    def __post_init__(self) -> None:
        if self.fixed_crystallite_size_nm is not None:
            size = _finite("PhaseSpec.fixed_crystallite_size_nm", self.fixed_crystallite_size_nm)
            if size <= 0:
                raise ValueError(f"PhaseSpec.fixed_crystallite_size_nm は正である必要があります: {size!r}")

    def to_dict(self) -> dict[str, object]:
        """MCP JSON 露出用に素の型 dict へ写像する (tuple 組→list of list)。"""
        return {
            "structure_path": self.structure_path,
            "phase_name": self.phase_name,
            "format_hint": self.format_hint,
            "mixed_occupancy_groups": [list(g) for g in self.mixed_occupancy_groups],
            "free_occupancy_labels": list(self.free_occupancy_labels),
            "occupancy_equiv_groups": [list(g) for g in self.occupancy_equiv_groups],
            # None (未指定) と [] (明示的に凍結) を潰さない — 潰すと ③ は JSON で凍結を
            # 表現できなくなる (#189)。
            "free_uiso_labels": (
                None if self.free_uiso_labels is None else list(self.free_uiso_labels)
            ),
            "position_equiv_groups": [list(g) for g in self.position_equiv_groups],
            "occupancy_sum_groups": [list(g) for g in self.occupancy_sum_groups],
            "frozen_coord_labels": list(self.frozen_coord_labels),
            "frozen_uiso_labels": list(self.frozen_uiso_labels),
            "refine_cell": self.refine_cell,
            "temperature": self.temperature,
            "uiso_equiv_groups": [list(g) for g in self.uiso_equiv_groups],
            "fix_polar_origin": self.fix_polar_origin,
            "fixed_preferred_orientation": (
                None if self.fixed_preferred_orientation is None
                else self.fixed_preferred_orientation.to_dict()
            ),
            "fixed_crystallite_size_nm": self.fixed_crystallite_size_nm,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> "PhaseSpec":
        """to_dict の逆写像 (往復同型)。未知の余分キーは無視する。

        キー欠落/null は既定値、型違いは ValueError (`_config_spec.spec_value` の規則)。とりわけ
        ``refine_cell: null`` は既定の True (格子を精密化) であって凍結ではない。
        """
        s = "PhaseSpec"
        if "template_version" in d:
            # 【テンプレートがコンパイルした相の指定を再利用させない (fit-then-judge 1B)】: 非対象相の構造凍結・
            #   Uiso の組・極性原点はテンプレートの段列とセットで意味を持つ。どの ② ツールに渡しても、既定レシピや
            #   系列解析で回すと「テンプレートの結果」と読める別の手順になる。目印を黙って捨てず、ここで止める
            #   (② の入口ごとに検査すると漏れる — 系列・比較のツールは素通りしていた)。
            raise ValueError(
                f"相 {d.get('phase_name')!r} はテンプレートがコンパイルした指定 (template_version 付き) です。"
                "再利用できません — 元の phases で auto_rietveld(search=[..., 'template']) を回してください"
            )
        return cls(
            structure_path=spec_required(d, "structure_path", s, _path),
            phase_name=spec_required(d, "phase_name", s, check_str),
            format_hint=spec_value(d, "format_hint", s, "CIF", check_str),
            mixed_occupancy_groups=spec_value(d, "mixed_occupancy_groups", s, (), _label_groups),
            free_occupancy_labels=spec_value(d, "free_occupancy_labels", s, (), _labels),
            occupancy_equiv_groups=spec_value(d, "occupancy_equiv_groups", s, (), _label_groups),
            # null/欠落 = 未指定 (None, 全原子解放) と [] = 凍結 を潰さない (#189)。
            free_uiso_labels=spec_value(d, "free_uiso_labels", s, None, _labels),
            position_equiv_groups=spec_value(d, "position_equiv_groups", s, (), _label_groups),
            occupancy_sum_groups=spec_value(d, "occupancy_sum_groups", s, (), _label_groups),
            frozen_coord_labels=spec_value(d, "frozen_coord_labels", s, (), _labels),
            frozen_uiso_labels=spec_value(d, "frozen_uiso_labels", s, (), _labels),
            refine_cell=spec_value(d, "refine_cell", s, True, check_bool),
            temperature=spec_value(d, "temperature", s, None, check_float),
            uiso_equiv_groups=spec_value(d, "uiso_equiv_groups", s, (), _label_groups),
            fix_polar_origin=spec_value(d, "fix_polar_origin", s, False, check_bool),
            fixed_preferred_orientation=spec_value(
                d, "fixed_preferred_orientation", s, None, _fixed_preferred_orientation
            ),
            fixed_crystallite_size_nm=spec_value(
                d, "fixed_crystallite_size_nm", s, None, check_float
            ),
        )


def check_unique_atom_labels(subject: str, labels: Sequence[str], *, consequence: str) -> None:
    """相の原子ラベルが一意であることを確かめる — **両エンジン共通** (精密化の前に呼ぶ)。

    どちらのエンジンも原子をラベルで引き当てる (GSAS は原子ごとのフラグを ``G2Phase.atom`` の
    **先頭**の一致に付け、TOPAS は共有 ``prm`` 名をラベルから作る)。結果 (`AutoRietveldResult`
    の ``atom_*``)・相の指定・初期占有率・拘束もすべてラベルキーなので、一意性はその契約全体の
    前提である。比較は完全一致 — 空白・大小違いは別原子として正しく引き当たるので読み替えない。

    エンジンの入口に加え、構造を**書き出す側** (`cif_normalize.write_gsas_cif` — 正規化・重水素
    配置・原子編集の共通の書き手) と**編集する側** (`cif_edit`) でも呼び、重複を作った場所で止める。

    :param subject: エラー文の主語 (例 ``"相 'PbSO4'"`` / ``"書き出す CIF 'x.cif'"``)
    :param labels: エンジンが原子を引き当てるのと同じ並び (GSAS は読んだ原子行、TOPAS は CIF の
        原子ループ)。エラー文の番号はこの並びの 1 始まり
    :param consequence: そのエンジンで重複が何を起こすか (エラー文に添える)
    :raises DuplicateAtomLabelError: 重複があるとき。重複ラベルを全部、番号付きで並べる
        (② は ``{"error","error_type"}`` へ縮退する)
    """
    from ..errors import DuplicateAtomLabelError

    numbers_of: dict[str, list[int]] = {}
    for number, label in enumerate(labels, start=1):
        numbers_of.setdefault(label, []).append(number)
    duplicated = {label: nums for label, nums in numbers_of.items() if len(nums) > 1}
    if duplicated:
        raise DuplicateAtomLabelError(
            f"{subject}: 原子ラベルが重複しています {duplicated} (値は原子の並びの番号, "
            f"1 始まり)。{consequence}。構造ファイル (CIF の _atom_site_label) でラベルを一意に"
            "してください (例 O1 → O1a/O1b)。対称等価な原子の P1 展開なら、改名せず非対称単位の"
            " CIF (空間群付き) を取り直してください"
        )

def resolve_uiso_targets(
    labels: "Sequence[str]",
    free_uiso_labels: "Sequence[str] | None",
    frozen_uiso_labels: "Iterable[str]" = (),
) -> "list[str]":
    """uiso 段で Uiso を解放する原子ラベルを解決する (#189/#211) — **両エンジン共通の 1 箇所**。

    `PhaseSpec.free_uiso_labels` が ``None`` (未指定) → ``labels`` 全部、``()`` (明示的に凍結)
    → 0 原子、非空 → その原子のみ。`frozen_uiso_labels` はそこから差し引く (**凍結が解放指定に
    勝つ**)。並びは ``free_uiso_labels`` を書いた順 (未指定なら ``labels`` の順)。

    ⚠ ``free_uiso_labels or labels`` と書くと**空列が「未指定」に化け、凍結したつもりで全原子が
    解放される** (#189 の本体)。GSAS (`engine._resolve_uiso_targets`) と TOPAS
    (`topas.structure`) が別々に実装すると、片方だけこの穴に戻りうるので 1 つにしてある。
    """
    targets = list(labels) if free_uiso_labels is None else list(free_uiso_labels)
    frozen = set(frozen_uiso_labels)
    return [label for label in targets if label not in frozen] if frozen else targets


#: 原子番号順の元素記号 (重原子から順に解放する "本気フィット" 手順の並び替えに使う)。
ELEMENT_Z: "dict[str, int]" = {
    sym: i + 1
    for i, sym in enumerate(
        "H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn "
        "Ga Ge As Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce "
        "Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au Hg Tl Pb Bi Po At Rn "
        "Fr Ra Ac Th Pa U Np Pu Am Cm Bk Cf".split()
    )
}


def atomic_number(raw: object) -> int:
    """原子の type (例 ``"Fe+2"``) から原子番号を返す (不明は 0)。

    元素記号は先頭 2 文字までを見て正規化する (価数付きの type があるため)。
    """
    sym = str(raw)[:2].strip().capitalize()
    return ELEMENT_Z.get(sym, ELEMENT_Z.get(sym[:1].upper(), 0))


def element_rank_labels(
    element_of: "Mapping[str, object]", labels: "Sequence[str]", rank: object
) -> "list[str]":
    """``labels`` のうち **重い方から rank 番目の元素**に属するものだけを返す — **両エンジン共通**。

    ``rank`` が bool (``{"coords": True}`` = 全解放) なら ``labels`` をそのまま返す。int なら
    そのランクの元素だけ (存在しない rank は空 = その段は no-op)。順位は ``labels`` (= その段の
    解放候補) に現れる元素の中で数える。

    **それ以外の値は `ValueError`**。ここは以前 catch-all で ``labels`` を返していたが、
    `recipe.build_serious_recipe` が用意する**未実装の展開宣言** (``element_expansion=
    "heavy_first"`` の ``"heavy_first"``、``uiso_tiers`` の ``"shared"``/``"by_element"``/
    ``"individual"``) がそこへ落ち、「重原子から順に 1 元素ずつ」と宣言した段が**黙って
    1 段で全原子を解放する別物**になっていた (WS-3 3-3 未実装)。エンジンが解釈できない宣言は
    大声で失敗させる (CLAUDE.md「呼べるが黙って間違う」の禁止)。② 入口でも
    `mcp._recipe_spec` が同じ語彙を弾く。

    GSAS (`engine._element_rank_labels`) と TOPAS (`topas.flags`) が別々に数えると、同じ
    ``{"coords": 0}`` がバックエンドで別の原子を解放しうるので 1 つにしてある (#222)。
    """
    if isinstance(rank, bool):
        return list(labels)
    if not isinstance(rank, int):
        raise ValueError(
            f"元素ランクとして解釈できない値です: {rank!r}。bool (全解放) か int (ランク) の"
            " いずれかを指定してください"
            " (engine 側の展開が未実装の宣言値なら WS-3 3-3 の完了まで使えません)"
        )

    def _z(label: str) -> int:
        return atomic_number(element_of.get(label, ""))

    order = sorted({_z(lab) for lab in labels}, reverse=True)
    if rank >= len(order):
        return []
    target = order[rank]
    return [lab for lab in labels if _z(lab) == target]


#: 原子ラベルを 1 つずつ並べる `PhaseSpec` のフィールド (`check_phase_spec_labels` の対象)。
PHASE_SPEC_LABEL_FIELDS: "tuple[str, ...]" = (
    "free_occupancy_labels", "free_uiso_labels", "frozen_coord_labels", "frozen_uiso_labels",
)
#: 原子ラベルの**組**を並べる `PhaseSpec` のフィールド (各組は異なる 2 原子以上)。
#: ラベルを運ぶフィールドを `PhaseSpec` に足したら、どちらかに入れない限りテストが落ちる
#: (`tests/autorietveld/test_phase_spec_labels.py`)。
PHASE_SPEC_GROUP_FIELDS: "tuple[str, ...]" = (
    "mixed_occupancy_groups", "occupancy_equiv_groups", "occupancy_sum_groups",
    "position_equiv_groups", "uiso_equiv_groups",
)


#: 相に無いラベルのエラー文に載せる相の原子ラベルの上限 (それより多ければ件数で畳む)。
_MAX_LABELS_IN_MESSAGE = 40


def check_phase_spec_labels(spec: PhaseSpec, labels: "Sequence[str]") -> None:
    """相の指定が名指す原子ラベルを、相の実際の原子ラベルと突き合わせる — **両エンジン共通**。

    エンジンが相を読み込んでラベルが分かった時点 (GSAS は ``add_phase`` の後、TOPAS は CIF を
    読んだ後)、**精密化の前に**呼ぶ。``labels`` はエンジンが拘束・凍結を引き当てるのと同じ並び
    (GSAS なら原子行のラベル列) を渡す。止めるのはエンジンを問わず意味を決められない指定だけ:

    - **相に無いラベル** — GSAS 経路は ``if lab in label_to_idx`` で黙って飛ばしていた
      (綴り違いの ``frozen_uiso_labels=["Ca1 "]`` は何も凍結せずに完走する)。前後の空白・大小を
      読み替えないのは、推測で埋めると別の綴り違いで同じ穴が開くから
    - **相の中で 2 原子以上を指すラベル** (名指したものだけ) — GSAS は凍結・解放を
      ``G2Phase.atom`` の**先頭**の一致に、拘束を ``label_to_idx`` の**末尾**の一致に当てる
    - **異なる 2 原子に満たない組** — 1 原子の組は何も拘束しない (GSAS は ``len(idxs) < 2:
      continue`` で黙って飛ばしていた)。``("O1", "O1")`` の混合占有は O1 + O1 = 1 になる

    エンジン固有の制約は各エンジンが別に検査する。たとえば**1 原子を 2 つの占有率拘束に入れる**
    ことは GSAS では意味が決まる (equivalence を constraint に変換して全拘束を同時に満たす,
    2026-10-09 に PbSO4 で実測) ので、ここでは拒否しない — TOPAS の INP は原子ごとに占有率を
    1 つの式で書くので張れない形があり、3 原子以上の混合占有と同じく `topas.structure` が拒否する
    (和の組の親の共有 = `deuterium.place_hd_mix` の形は TOPAS も張れる)。

    :raises InvalidPhaseSpecError: 上記のとき (② は ``{"error","error_type"}`` へ縮退する)
    """
    import difflib

    from ..errors import InvalidPhaseSpecError

    order = list(labels)
    known = set(order)

    def refuse(message: str) -> NoReturn:
        raise InvalidPhaseSpecError(f"相 {spec.phase_name!r}: {message}")

    named: dict[str, list[str]] = {}
    for name in PHASE_SPEC_LABEL_FIELDS:
        named[name] = list(getattr(spec, name) or ())
    for name in PHASE_SPEC_GROUP_FIELDS:
        named[name] = [label for group in getattr(spec, name) for label in group]

    unknown = {name: missing for name, refs in named.items()
               if (missing := [label for label in refs if label not in known])}
    if unknown:
        # 近いラベルを添え、相の原子一覧は長ければ切る (P1 展開の相は数百原子になり、② の
        # エラー文に全部載せると肝心の「どのフィールドのどのラベルか」が埋もれる)。
        near = {label: hits for refs in unknown.values() for label in refs
                if (hits := difflib.get_close_matches(label, order, n=3))}
        shown = order if len(order) <= _MAX_LABELS_IN_MESSAGE else [
            *order[:_MAX_LABELS_IN_MESSAGE], f"... (+{len(order) - _MAX_LABELS_IN_MESSAGE})"
        ]
        refuse(
            f"相に無い原子ラベルがあります: {unknown}"
            + (f" (近いラベル: {near})" if near else "")
            + f" (相の原子: {shown})。綴り違い (前後の空白・大小を含む) は「凍結・拘束したつもりで"
            "何も効かない」精密化になるため止めます"
        )

    referenced = {label for refs in named.values() for label in refs}
    ambiguous = sorted(label for label in referenced if order.count(label) > 1)
    if ambiguous:
        refuse(
            f"ラベル {ambiguous} は相の中で 2 原子以上を指します。どの原子を凍結・拘束するか"
            "決められないため止めます (CIF 側でラベルを一意にしてください)"
        )

    for name in PHASE_SPEC_GROUP_FIELDS:
        for group in getattr(spec, name):
            if len(group) < 2 or len(set(group)) != len(group):
                refuse(
                    f"`{name}` の組 {list(group)} は異なる 2 原子以上で書いてください "
                    "(1 原子の組は何も拘束しません)"
                )


@dataclass(frozen=True)
class RefinementStage:
    """段階解放 1 段の宣言的記述。

    :param label: 段階ラベル (例 "S1 cell+shift")
    :param flags: GSAS-II への解放指示 (宣言的辞書、engine が解釈)
    :param note: 補足 (ジオメトリ/制約由来など)
    """

    label: str
    flags: Mapping[str, object] = field(default_factory=dict)
    note: str = ""


@dataclass(frozen=True)
class StabilityOptions:
    """安定性最優先の自動 Rietveld で使う**診断ゲート**の設定 (WS-1, stable-auto-rietveld)。

    **既定はすべて無効 = 現行と完全に同一の挙動**。`run_auto_rietveld(stability=...)` に明示的に
    渡したときだけ有効になる (T1〜T4/CaTeO3/NaCuHCF の既存 gated テストを壊さないため)。
    情報源はすべて `autorietveld.diagnostics.read_diagnostics` の 1 箇所 (REQ-SAR-105)。

    :param require_convergence: 段の受理条件に**収束判定**を加える (REQ-SAR-101)。
        GSAS の「改善した」は ``Max shft/sig`` が 258 でも成立する (実測) ため、Rwp の改善だけを
        受理条件にすると**収束していない段**が通過する。未収束なら追加サイクルで回し直し、
        それでも収束しなければ revert する。判定材料が無い (共分散なし) 場合は
        `RefinementDiagnostics.is_converged` が ``None`` を返し、**fail open** で受理する
        (情報が無いことを「未収束」と断じない)。
    :param max_shift_esd: 収束とみなす ``max |shift| / esd`` の上限 (既定 1.0)。
    :param extra_cycles: 未収束時に**同じ段のまま**追加で回す精密化の最大回数 (既定 1)。
        0 なら追加サイクルなしで即 revert 判定。
    :param detect_noop_stages: 段の適用後に ``n_params`` が増えず rwp/gof が**ビット同一**なら
        「この段は何もしていない」と ledger に警告を残す (REQ-SAR-102)。**revert はしない** —
        検出のみ。Rwp が動かないことを「改善しなかった」と解釈すると無言失敗と区別が付かない
        (P-SAR-2) ので、区別できる形で台帳に残すのが目的。
    ---- 弱い変数 (``esd >= |値|``) の扱い (REQ-SAR-103) ----

    **軸は「凍結は判断、記録は観測」** (P-SAR-3 の「提案 ≠ 適用」と同じ規律)。⚠ 旧版はこれを
    ``prune_weak_vars`` 1 個で表し、**受理された段のたびに永続凍結**していた。それは誤りだった:

    1. **途中段階の esd は「決定不能」の証拠ではなく「まだ決まっていない」だけ**である。座標が
       まだずれている段階で Uiso を解放すれば esd が大きいのは当然で、そこで凍結すると
       後段で座標が正しくなり Uiso が本来決まるようになっても**二度と解放されない**
       (不可逆なラチェット。実測: 拘束下で ``n_params`` が S2 で 7 → 3 まで落ちた)。
    2. **発火条件が逆だった** — ``not reverted`` = 物事がうまく行っている段でだけ刈っていた。
       プルーニングが要るのは悪条件で収束しない/特異行列のときである。
    3. 毎段凍結を必須にしていた根拠 (「``dlg`` スタブで GSAS 自身の自動パラメータ削除を失う」)
       は WS-2 の実測で**誤り**と判明した (requirements.md F5 / architecture.md D4-b:
       その再試行は ``'Hessian' not in deriv type`` の分岐にしかなく既定では到達しない。
       弱い変数のドロップは ``HessianLSQ.dropTerms`` にあり ``dlg`` を見ない)。

    :param record_weak_vars: **各段**で弱い変数を ledger (``m7_stage_weak_vars``) に
        **記録するだけ** — 凍結しない (観測)。revert された段でも記録する (その段が壊れた
        理由の一次証拠だから)。
    :param report_undetermined: **最終収束後**に残った弱い変数を「**決まらなかったパラメータ**」
        として結果 (`AutoRietveldResult.undetermined_parameters`) と ledger
        (``m7_undetermined``) に載せる。**弱い変数はそれ自体が価値ある所見**である
        (「このデータではこのパラメータは決まらない」= NaCuHCF の占有率発散が Ow 必要性の
        決め手になったのと同じ種類の診断信号)。**凍結して隠すのではなく報告する。**
    :param polish_frozen_undetermined: **最終研磨** (opt-in)。``report_undetermined`` が拾った
        変数を凍結して**もう 1 回だけ**精密化し、再報告する。要 ``report_undetermined``。
        ⚠ 有効にすると**出版値が「一部を凍結した fit」のものになる**ので、結果からそれと
        判別できるようにしてある (`AutoRietveldResult.final_polish` / `frozen_parameters` /
        末尾に付く ``final polish`` 段)。既定 False。
    :param prune_weak_vars_each_stage: **旧 ``prune_weak_vars``** — 受理された段のたびに弱い
        変数を永続凍結する (上記 1.2. の不可逆ラチェット)。削除ではなく **opt-in の逃げ道**
        として残す: 条件数が本当に進行を妨げるデータでは母数を毎段落とすしかないことがある。
        **既定 False で、通常は使わない** (まず ``rescue_freeze_on_failure`` を試すこと)。
        ⚠ 名前を変えたのは意味を変えたからである (旧名の JSON は未知キーとして大声で落ちる)。
    :param rescue_freeze_on_failure: **救済** — 段が (追加サイクルを使っても) 収束しない、
        または ``Rvals['SVD0'] > 0`` (特異な変数があった = 悪条件の直接証拠) のときに限り、
        **最弱の変数を凍結して再試行**する。GSAS 自身の ``HessianLSQ.dropTerms`` と同じ思想で、
        「うまく行っている段では刈らず、行き詰まったときだけ母数を落とす」。既定 False。
    :param rescue_max_freeze: 救済 1 回あたりに凍結する変数の最大数 (既定 1 = 最弱のみ)。
        まとめて刈ると「本当はどれが効いたのか」が分からなくなるので既定は 1。
    :param rescue_max_rounds: 1 段あたりの救済の最大回数 (既定 2)。0 で救済なし。
    :param esd_ratio_exempt_tokens: ``esd/|値|`` の比が**意味を持たない**変数名トークン
        (部分一致)。既定の ``dAx/dAy/dAz`` は座標そのものではなく**そのサイクルでのシフト量**
        で、GSAS は精密化のたびに 0 へ初期化する (``GSASIIstrIO``:1732) ため、
        **収束するほど分母が 0 に近づき比が発散する** = 「よく決まっている座標ほど
        『決まらなかった』と報告される」構造的な偽陽性になる。**最終判定だけにしても消えない**
        (むしろ収束点で最も強く出る) ので除外は維持する。除外された変数は捨てずに
        `AutoRietveldResult.undetermined_exempt` に別列で載る (何を見なかったかを隠さない)。
        ⚠ 旧名 ``prune_exempt_tokens`` — 凍結だけでなく**報告**からも外すので改名した。
    :param record_correlations: 共分散から測った ``|r| >= corr_threshold`` の変数ペアを ledger に
        記録する (REQ-SAR-104)。**この段階では検出と記録のみ**で自動凍結はしない (同時解放の
        回避はレシピ側の判断: Phase 2)。
    :param corr_threshold: 高相関とみなす ``|r|`` の閾値 (既定 0.9)。
    :param max_recorded_pairs: ledger に載せる相関ペアの上限。ペア数は O(n²) で増えるため、
        大きい配列を台帳へ流さない (② 境界の「大きい配列は ① 側で報告に畳む」と同じ規律)。

    ---- WS-2 拘束・境界 (REQ-SAR-201/202/203) ----

    ⚠ **構造パラメータ (占有率・Uiso・座標) に箱拘束を張るフィールドは意図的に存在しない**
    (P-SAR-1)。異常値は「モデルの誤り」の診断信号であり、クランプすると握り潰す。実証:
    NaCuHCF の model5 は占有率が Na>1 / O<0 に発散したこと自体が「Ow が必要」の決め手で、
    [0,1] に拘束していれば model5/model6 を判別できなかった。ここへ構造パラメータを足さないこと。

    :param bound_cell: 格子を**初期値の ±この割合**に閉じ込める (例 0.05 = ±5%)。GSAS が
        精密化するのは逆格子計量成分 ``A0..A5`` なので、常に正である対角 3 成分 ``A0,A1,A2``
        (= a*², b*², c*²) にのみ箱を張る (`bounds.cell_box_bounds`)。端で止まった格子は、後で ``cell`` を解放する
        段が止まる前の値からやり直す (note の ``cell_restarted=``)。None (既定) で無効。
    :param bound_displacement: 試料変位 (``Shift`` / ``DisplaceX,Y``, µm) の絶対値上限。
        変位は格子と強く相関し、暴走すると「格子が変位を吸収した自己整合な誤解」を作る
        (Rwp には現れない)。None (既定) で無効。
    :param bound_size_strain: 等方 Size/Mustrain に**正値性**と十分緩い上限を張る。
        ``Size;i`` は幅の式で分母に入るため 0/負は発散 = 数値的事故。異方成分 (``;a`` /
        generalized) は符号が物理的に自由なので**対象にしない**。既定 False。
    :param min_size: 等方サイズ下限 (µm)。既定 1e-3 µm = 10 Å (結晶と呼べる下限を更に下回る)。
    :param max_size: 等方サイズ上限 (µm)。既定 1e4 µm = 1 cm — 粉末回折で分離できるサイズ
        (< 数 µm) を**桁で上回る**。低い cap は境界不安定を生み偽の「改善せず」を作るため
        (NaCuHCF 実測: ADP cap を上げたら ND 18.0→14.7%)、上限は必ず余裕を持たせる。
    :param min_mustrain: 等方微小歪み下限 (×10⁻⁶)。既定 1e-3。
    :param max_mustrain: 等方微小歪み上限 (×10⁻⁶)。既定 1e5 = 10% 歪み (実在値の桁上)。
    :param enable_restraints: restraint (bond/ChemComp) を **``dlg`` スタブ経由で χ² に入れる**
        (REQ-SAR-203)。既定 False。本バージョンの GSAS-II は headless で penalty を目的関数から
        外す (`restraint_dlg` docstring) ため、有効にしない限り登録した拘束は**効かない**。
        ⚠ **``report_undetermined`` との併用が必須**: 拘束は実質的に母数を増やすので、
        「どのパラメータが決まらなかったか」を**見ないまま**回すことは認めない。単独指定は
        ``ValueError``。**旧版は ``prune_weak_vars`` (毎段凍結) を必須にしていたが、その根拠
        (GSAS の自動削除を失う) は D4-b の実測で誤りと判明したため、必須要件を「見ること」
        だけに落とした** — 拘束下で毎段凍結すると母数が不可逆に痩せる実害の方が大きい。

        **有効時の Rwp の扱い**: GSAS の ``Rvals['Rwp']`` は penalty 込みの値になるが、engine は
        `diagnostics.data_term_rwp` で**データ項だけの Rwp** を復元し、段の受理/revert も
        `StageResult.rwp` / `AutoRietveldResult.final_rwp` もそちらを使う。penalty 込みの生値は
        `rwp_penalized` / `final_rwp_penalized` に分けて載る。拘束は「引く力」であって適合の
        悪化ではないので、penalty の増減で段を revert してはならない (分離前は bond weight 1e5 で
        Rwp 3558 = **全段 revert** した)。
    """

    require_convergence: bool = False
    max_shift_esd: float = 1.0
    extra_cycles: int = 1
    detect_noop_stages: bool = False
    # --- 弱い変数 (esd >= |値|) の扱い: 記録 (観測) / 報告 / 凍結 (判断) を分ける ---
    record_weak_vars: bool = False
    report_undetermined: bool = False
    polish_frozen_undetermined: bool = False
    prune_weak_vars_each_stage: bool = False
    rescue_freeze_on_failure: bool = False
    rescue_max_freeze: int = 1
    rescue_max_rounds: int = 2
    esd_ratio_exempt_tokens: tuple[str, ...] = ("dAx", "dAy", "dAz")
    record_correlations: bool = False
    corr_threshold: float = 0.9
    max_recorded_pairs: int = 10
    # --- WS-2 拘束・境界 ---
    bound_cell: "float | None" = None
    bound_displacement: "float | None" = None
    bound_size_strain: bool = False
    min_size: float = 1.0e-3
    max_size: float = 1.0e4
    min_mustrain: float = 1.0e-3
    max_mustrain: float = 1.0e5
    enable_restraints: bool = False

    def __post_init__(self) -> None:
        """「見ないまま処置する」構成を**大声で**拒む (黙って片肺運転させない)。

        * ``enable_restraints``: 拘束は実質的に母数を増やすので、**決まらなかったパラメータを
          報告しない**まま回すことは認めない (REQ-SAR-203)。
        * ``polish_frozen_undetermined``: 研磨は「報告された変数を凍結する」操作なので、
          報告そのものが無効なら**凍結対象が定義されない**。

        いずれも ② では `StabilityOptions.from_dict` の ``ValueError`` → error dict に落ちる。
        """
        if self.enable_restraints and not self.report_undetermined:
            raise ValueError(
                "enable_restraints=True には report_undetermined=True が必須です "
                "(REQ-SAR-203: 拘束で増えた母数のうち何が決まらなかったかを必ず報告する)"
            )
        if self.polish_frozen_undetermined and not self.report_undetermined:
            raise ValueError(
                "polish_frozen_undetermined=True には report_undetermined=True が必須です "
                "(凍結対象は報告された『決まらなかったパラメータ』そのものである)"
            )

    @property
    def needs_diagnostics(self) -> bool:
        """**段ごとに**共分散を読む必要があるか。

        全部無効なら `read_diagnostics` を **1 度も呼ばない** — 既定経路に新しい失敗点を
        持ち込まないため (非回帰契約)。最終判定だけの項目 (`needs_final_diagnostics`) は
        **含めない** — 毎段の読み出しを要さないものを混ぜると、報告を足しただけで段ごとの
        コストと失敗点が増える。
        """
        return bool(
            self.require_convergence
            or self.record_correlations
            or self.record_weak_vars
            or self.prune_weak_vars_each_stage
            or self.rescue_freeze_on_failure
        )

    @property
    def needs_final_diagnostics(self) -> bool:
        """**最終収束後に 1 度だけ**共分散を読む必要があるか (REQ-SAR-103 の報告/研磨)。"""
        return bool(self.report_undetermined or self.polish_frozen_undetermined)

    @property
    def has_box_bounds(self) -> bool:
        """箱拘束 (REQ-SAR-201) を 1 つでも張るか。

        共分散 (`needs_diagnostics`) とは**別の情報源** (``Controls['parmFrozen']``) を使うので
        独立に判定する。全部無効なら Controls を 1 度も触らない = 現行と同一。
        """
        return bool(
            self.bound_cell is not None
            or self.bound_displacement is not None
            or self.bound_size_strain
        )

    def to_dict(self) -> dict[str, object]:
        """JSON spec へ (② 境界の往復用)。"""
        return {
            "require_convergence": self.require_convergence,
            "max_shift_esd": self.max_shift_esd,
            "extra_cycles": self.extra_cycles,
            "detect_noop_stages": self.detect_noop_stages,
            "record_weak_vars": self.record_weak_vars,
            "report_undetermined": self.report_undetermined,
            "polish_frozen_undetermined": self.polish_frozen_undetermined,
            "prune_weak_vars_each_stage": self.prune_weak_vars_each_stage,
            "rescue_freeze_on_failure": self.rescue_freeze_on_failure,
            "rescue_max_freeze": self.rescue_max_freeze,
            "rescue_max_rounds": self.rescue_max_rounds,
            "esd_ratio_exempt_tokens": list(self.esd_ratio_exempt_tokens),
            "record_correlations": self.record_correlations,
            "corr_threshold": self.corr_threshold,
            "max_recorded_pairs": self.max_recorded_pairs,
            "bound_cell": self.bound_cell,
            "bound_displacement": self.bound_displacement,
            "bound_size_strain": self.bound_size_strain,
            "min_size": self.min_size,
            "max_size": self.max_size,
            "min_mustrain": self.min_mustrain,
            "max_mustrain": self.max_mustrain,
            "enable_restraints": self.enable_restraints,
        }

    @classmethod
    def from_dict(cls, d: "Mapping[str, object] | None") -> "StabilityOptions":
        """JSON spec から組み立てる (② 到達可能性: ③ は JSON しか送れない)。

        **未知キーは ``ValueError``** — 黙って無視すると「有効にしたつもりのゲートが効いて
        いない」という最悪の静かな失敗になる (② ツールは例外を error dict へ縮退させる)。
        ``None``/空 dict は「診断ゲートなし」= 既定 (現行と同一挙動)。
        """
        if not d:
            return cls()
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(d) - known)
        if unknown:
            raise ValueError(
                f"stability に未知のキーがあります: {unknown} (既知: {sorted(known)})"
            )
        # 全フィールドを既定値の型で検査する (欠落/null は既定 — `spec_value`)。``bool("false")``
        # はゲートを**有効に**し、裸の文字列 "dAx" の exempt トークンは ("d","A","x") の部分一致で
        # ほぼ全変数を「決まらなかった」報告から外す。``int(2.5)`` は黙って 2 になる。
        # WS-2: ``bound_*`` は None (無効) と 0.0 (「幅ゼロの箱」= 誤設定) を潰さない (0.0 は
        # null ではないので `spec_value` が既定へ戻さない)。
        defaults = cls()
        kwargs: dict[str, object] = {}
        for f in fields(cls):
            default = getattr(defaults, f.name)
            check = _stability_check(f.name, f.type, default)
            kwargs[f.name] = spec_value(d, f.name, "stability", default, check)
        return cls(**kwargs)  # type: ignore[arg-type]


def _stability_check(
    name: str, annotation: object, default: object
) -> "Callable[[str, object], object]":
    """`StabilityOptions` の 1 フィールドを検査する ``check_*`` を既定値の型から選ぶ。

    既定 None のフィールドは現状 ``float | None`` (bound_*) だけ。対応表に無い型を足したら
    **そのフィールド名で** ValueError にする (黙って float として読まない・KeyError で
    `<class 'NoneType'>` とだけ言わない)。
    """
    if isinstance(default, bool):  # bool は int のサブクラスなので先に
        return check_bool
    if isinstance(default, int):
        return check_int
    if isinstance(default, float) or (default is None and "float" in str(annotation)):
        return check_float
    if isinstance(default, tuple) and "str" in str(annotation):
        return lambda n, v: check_str_tuple(n, v, item="変数名トークン")
    raise ValueError(
        f"stability.{name}: 型 {annotation} は from_dict が未対応です "
        "(_stability_check に検査を足してください)"
    )


@dataclass(frozen=True)
class StageResult:
    """段階実行の結果メトリクス。

    :param rwp: **データ項のみの Rwp** — 「観測パターンにどれだけ合っているか」。段の受理/revert
        判定に使うのもこの値である。拘束を χ² に入れていない既定経路では GSAS の
        ``Rvals['Rwp']`` と**ビット同一**なので、従来の意味は一切変わらない。
    :param rwp_penalized: restraint penalty を**含む** GSAS 生の ``Rvals['Rwp']``。
        ``StabilityOptions.enable_restraints`` で拘束を χ² に入れたときだけ非 ``None`` になる
        (``None`` = penalty なし = ``rwp`` と同義)。**出版値ではない** — 拘束の重みに依存する
        目的関数の値であって、データへの合わなさではない。拘束がどれだけ引いているかを
        ``rwp_penalized`` と ``rwp`` の差として読むための診断値として残す。
    :param revert_reason: revert した理由 (`stagepolicy.revert_reason`: ``worse`` /
        ``unconverged`` / ``non_finite`` / ``error`` / ``gate:cell`` / ``gate:profile`` /
        ``gate:size_clamp``)。
        ``None`` は「受理」か「理由を記録しない経路」— 必ず ``reverted`` と組で読む。
        **観測のみ** (判定には使わない)。
    :param is_noop: 受理されたが何も動いていない段か (REQ-SAR-102 の検出。ledger
        ``m7_stage_noop`` と同じ判定を結果にも載せる)。``None`` = **検査していない**
        (`StabilityOptions.detect_noop_stages` が無効、または検出しないバックエンド) — 検査して
        いないのに ``False`` (= 動いた) と答えない。**観測のみ**。
    :param cells_held: 格子が発散したため、格子を止めて受理した相の名前 (#190, GSAS)。段は受理されて
        いても、これらの相の格子はこの段で解けていない — 「段が通ったか」で格子の可否を決める側は
        ``reverted`` と併せて読む。
    """

    label: str
    rwp: float
    gof: float
    n_params: int
    converged: bool
    reverted: bool = False
    note: str = ""
    rwp_penalized: "float | None" = None
    revert_reason: "str | None" = None
    is_noop: "bool | None" = None
    cells_held: tuple[str, ...] = ()


@dataclass(frozen=True)
class FinalPolish:
    """最終研磨 (opt-in, REQ-SAR-103) の記録 — **出版値がどう作られたか**を明示する。

    研磨は「決まらなかったパラメータを凍結して 1 回だけ精密化し直す」操作なので、有効にすると
    ``final_rwp`` 以下は**一部の変数を凍結した fit** の値になる。黙って値だけ変えると、
    拘束なしの run と同じ列に並べて比較できなくなるため、**何を凍結して Rwp がどう動いたか**を
    結果に必ず残す。

    :param applied: 研磨後の状態を採用したか (False = 研磨しなかった / revert した)
    :param frozen: 研磨のために凍結した変数名 (= 研磨前に「決まらなかった」と報告された変数)
    :param rwp_before: 研磨前のデータ項 Rwp (段列の最終値)
    :param rwp_after: 研磨後のデータ項 Rwp。**凍結は自由度を減らすので普通わずかに悪化する** —
        悪化を理由に revert しないのが研磨の目的であり、コストはこの 2 値の差として見せる
    :param reverted: 研磨を試みたが破棄したか (非有限 Rwp / 格子崩壊 / GSAS 失敗)
    :param reason: revert あるいは非実施の理由 (空文字 = 通常適用)
    """

    applied: bool
    frozen: tuple[str, ...] = ()
    rwp_before: float = float("inf")
    rwp_after: float = float("inf")
    reverted: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "applied": self.applied,
            "frozen": list(self.frozen),
            "rwp_before": finite_or_none(self.rwp_before),
            "rwp_after": finite_or_none(self.rwp_after),
            "reverted": self.reverted,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ValidityReport:
    """物理的妥当性ゲートの判定結果。

    :param passed: 全必須チェック合格か
    :param checks: (項目名, 合格, 詳細) のタプル列
    :param warnings: 非致命の警告
    """

    passed: bool
    checks: tuple[tuple[str, bool, str], ...] = ()
    warnings: tuple[str, ...] = ()


#: 格子の標準不確かさ (a,b,c,α,β,γ)。``refined_cells`` と同一レイアウト (体積は含まない)。
#: **要素の `None` は「この精密化では決まっていない」** (格子を解放していない相・非有限値) を意味し、
#: ``0.0`` は「対称拘束で厳密に固定」(mono の α/γ = 90°) を意味する — 両者を潰さないための `| None`。
CellEsd = tuple[
    float | None, float | None, float | None, float | None, float | None, float | None
]


def coerce_cell_esd(values: object) -> CellEsd:
    """任意の 6 要素列を `CellEsd` へ正規化する (``None`` と非有限を潰さない共有ヘルパ)。

    **`float(x)` を直接使わないための関数**: `cell_esd` の要素は「格子を解放していない/値が無い」を
    表す ``None`` を取り得るため、素朴な ``tuple(float(x) for x in esd)`` は ``TypeError`` になる。
    貫通経路 (M10 `anchor.extract`/`anchor.segment`) が各自で float 化していると、**その TypeError を
    避けるために 0.0 へ丸める**誘惑が生まれる — それが本 esd の捏造そのものである。

    :param values: 6 要素の数値/None 列 (長さ 6 以外・非数値は `ValueError`/`TypeError`)
    :returns: 有限値は float、``None``/非有限は ``None``
    """
    items = list(values)  # type: ignore[call-overload]
    if len(items) != 6:
        raise ValueError(f"cell_esd は 6 要素 (a,b,c,α,β,γ) である必要があります: {values!r}")
    out = tuple(finite_or_none(x) for x in items)
    return out  # type: ignore[return-value]


#: 分率座標 (x,y,z)。**GSAS 原子行から読んだ値**であって ``dAx`` (シフト) ではない。
CoordTriple = tuple[float, float, float]

#: 座標の標準不確かさ (x,y,z)。``CellEsd`` と**同型の 3 状態**:
#: ``>0.0`` = ``dA{axis}`` の sig 由来の su / ``0.0`` = **対称拘束で厳密に固定** /
#: ``None`` = **この精密化では決まっていない**。三者を潰さないための ``| None``。
CoordEsd = tuple["float | None", "float | None", "float | None"]


def coerce_coord_esd(values: object) -> CoordEsd:
    """任意の 3 要素列を `CoordEsd` へ正規化する (`coerce_cell_esd` の 3 要素版)。

    存在理由も同じ: 要素が ``None`` を取り得るため素朴な ``tuple(float(x) for x in esd)`` は
    ``TypeError`` になり、**それを避けるために 0.0 へ丸める誘惑**が生まれる。0.0 は既に
    「対称拘束で固定」という別の意味を持っているので、丸めた瞬間に情報が壊れる。
    """
    items = list(values)  # type: ignore[call-overload]
    if len(items) != 3:
        raise ValueError(f"coord_esd は 3 要素 (x,y,z) である必要があります: {values!r}")
    out = tuple(finite_or_none(x) for x in items)
    return out  # type: ignore[return-value]


#: `AutoRietveldResult.hist_profile` の軸発散のキー (TOPAS 経路, #294)。TOPAS の
#: ``Simple_Axial_Model`` = **フィラメント長 [mm]** で、GSAS の ``SH/L`` (無次元) とは別の量 —
#: 単位を読む側 (`claims`) と書く側 (`topas.result_export`) が同じ名前を参照する。
AXIAL_PROFILE_KEY = "Simple_Axial_Model"


@dataclass(frozen=True)
class AutoRietveldResult:
    """自動 Rietveld 解析の総合結果。

    :param final_rwp: **データ項のみの Rwp** (= ``stage_results[-1].rwp``)。**これが出版値**であり、
        restraint の有無に関わらず「観測パターンへの合わなさ」だけを表す。拘束を χ² に入れて
        いない既定経路では GSAS の ``Rvals['Rwp']`` と**ビット同一** (意味は変わっていない)。
        penalty 込みの値が要るときは `final_rwp_penalized` を見ること。
    :param final_gof: GSAS の ``Rvals['GOF']`` を**そのまま**。拘束を χ² に入れた場合は
        ``√(χ²/(Nobs + RestraintTerms − Nvars))`` = **penalty 込みのまま**である。

        **これは分離し忘れではなく意図した非対称**である。Rwp は定義上「観測プロファイルとの
        一致度」なので拘束項を混ぜてはならないが、GOF は拘束付き精密化では**拘束項を観測と
        自由度の双方に数えるのが慣行**であり、GSAS の式 (分母に ``RestraintTerms`` を足す)
        はその慣行どおりに書かれている。加えて、GOF を penalty 込みで残すと**拘束がデータと
        争っている状態が値に現れる** (実測: S–O ターゲットを 2.3 Å に誤設定 + weight 1e5 で
        ``final_rwp`` 33.07 に対し ``final_gof`` 1641.8)。データ項 Rwp だけを見ていると
        見落とすこの警報を、わざと潰さない。
    """

    stage_results: tuple[StageResult, ...]
    final_rwp: float
    final_gof: float
    refined_cells: Mapping[str, tuple[float, float, float, float, float, float]]
    validity: ValidityReport
    gpx_path: str = ""
    # 【観測点数】: 精密化に用いた実観測点数 (全ヒストグラム総和, レンジ制限反映)。chi2/BIC の
    #   dof・n 罰に用いる。末尾・既定 0 で後方互換 (0=未設定; 利用側は代替源へフォールバック) 🔵 Issue #16
    n_obs: int = 0
    # 【相分率】: 相名→**HAP Scale を和=1 に正規化した値** (先頭ヒストグラム)。単相は {name: 1.0}。
    #   ⚠ これは**重量分率ではない**。Scale は単位胞の散乱能に対する比例係数であり、相間で単位胞質量
    #   が異なると重量分率と乖離する。乖離の**大きさ**は単位胞質量比 (例 K₂Mn[Fe(CN)₆] の
    #   cubic 1103.4 / tetra 517.8 amu = 2.13 倍) と**各フレームの分率**で決まるため**フレーム毎に
    #   違い**、単一の換算係数は無い (実測 tetra: 65.6 Scale% → 47.2 wt% [1.39 倍]、系列全体で
    #   1.39-1.62 倍)。**Scale に係数を掛けて wt% にはできない**。
    #   **出版値には `phase_weight_fractions` (GSAS-II calcMassFracs 由来の質量重み分率) を使うこと**。
    #   本フィールドは逐次解析 (M9) の新相の有意性判定・転移推定という**相対比較**用途に限る 🔵 M9
    phase_fractions: Mapping[str, float] = field(default_factory=dict)
    # 【残差パターン】: 先頭ヒストグラムの (2θ, Yobs−Ycalc, σ)。精密化レンジ内のみ。既存相で説明でき
    #   ない未モデル強度 = 未同定の少数相の寄与。σ は計数統計の標準偏差 (GSAS 重み由来)。逐次解析の
    #   **残差 S/N による2相目追加判定** (ノイズと本物の未説明ピークを区別) に用いる。既定空で後方互換 🔵
    residual_two_theta: tuple[float, ...] = ()
    residual_intensity: tuple[float, ...] = ()
    residual_sigma: tuple[float, ...] = ()
    # 【内省フィールド (refine-loop-diagnostics REQ-001)】: 残差以外の系統誤差を診断が「見える」ように
    #   露出する。すべて末尾追加・既定空で後方互換 (旧構築/スタブは空 → diagnose は該当シグナルを立てない,
    #   EDGE-001 縮退)。GSAS runner が gpx から算出して詰める。numpy コアは値を消費するのみ。🔵
    # per-atom: 相名→原子ラベル→値。Uiso 発散/負値 (REQ-105)・占有率 [0,1] 逸脱の検出源。
    atom_uiso: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    atom_occupancy: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    # 【ヒストグラム別の格子オフセット ε】: 相名 → ``"<軸>_h<索引>"`` → 値 (TOPAS の
    #   `hydrostatic_strain` / GSAS の HStrain Dij に相当)。**構造としての格子は 1 つ**
    #   (`refined_cells`) で、ε は「このヒストグラムでの実効セルは共有セルの (1+ε) 倍」を表す。
    #   温度差の吸収がどれだけ働いたかは**この値でしか読めない** — 出さないと段が効いた理由も、
    #   ε が箱に張り付いた (非物理) ことも結果から見えない。既定空 (張っていない/未対応経路)。
    cell_strain: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    #: ``cell_strain`` と**同一レイアウト**の標準不確かさ。**esd を伴わない精密化値は
    #: 出版できない** — ε が −0.115% ± 0.002% なのか ± 0.4% (未決定) なのかで意味が
    #: 反転する。取得できなければ欠落 (0.0 を捏造しない)。
    cell_strain_esd: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    # per-histogram (索引順): 現吸収値・現プロファイル値 (Zero/alpha/X/Y/U/V/W 等)。
    hist_absorption: tuple[float, ...] = ()
    hist_profile: tuple[Mapping[str, float], ...] = ()
    # per-histogram メトリクス: obs/calc FWHM 比 (幅ずれ REQ-103)・残差左右非対称度 (非対称 REQ-101)・
    #   系統 obs>calc 度 (選択配向 REQ-102)・背景極値数 (背景 overfit REQ-104)。
    peak_width_ratio: tuple[float, ...] = ()
    asymmetry_metric: tuple[float, ...] = ()
    intensity_bias_metric: tuple[float, ...] = ()
    bg_extrema: tuple[int, ...] = ()
    # 【出版用の標準不確かさ (esd)】: esd を伴わない精密化値は出版できないため、GSAS-II が共分散行列
    #   から算出した su を露出する。すべて末尾追加・既定空 dict で後方互換 (旧構築サイトは空に縮退)。
    #   共分散が得られない場合 (未収束/精密化未実行) も空 dict へ縮退し**例外を送出しない**
    #   (「バックエンド失敗は例外でなく結果に縮退」の不変条件)。🔵
    # 相名→格子 esd。`refined_cells` と**同一レイアウト** (a,b,c,α,β,γ の 6 要素; 体積は含まない)。
    #   出典 `G2Phase.get_cell_and_esd()` (第 2 要素)。**3 状態を区別する** (レビュー第5巡 HIGH):
    #   ``>0.0`` = 解放して精密化した項の su / ``0.0`` = **対称拘束で厳密に固定** (mono の α/γ=90°;
    #   真の陳述) / ``None`` = **この精密化では決まっていない** (格子を解放していない相 —
    #   `PhaseSpec.refine_cell=False`・`auto_freeze_minor_cells`・セル段の revert・未精密化)。
    #   相ごと欠落 = 抽出できなかった。**凍結セルに 0.0 を捏造しない** — GSAS は凍結セルでも例外を
    #   出さず 0.0 を返すため、素通しすると `a = 10.5200(0)` と読める値が出版経路へ流れる。
    cell_esd: Mapping[str, CellEsd] = field(default_factory=dict)
    # 相名→**重量 (質量) 分率**。出典 `G2PwdrData.ComputeMassFracs()` → GSAS-II
    #   `GSASIIstrMath.calcMassFracs` (wtSum=Σ mass[p]*Scale[p]; WgtFrac[j]=mass[j]*Scale[j]/wtSum)。
    #   mass は精密化された占有率を反映するため**フレーム毎に GSAS が算出**する (静的 CIF 質量では不可)。
    #   単相は {name: 1.0} (自明)。定量相分析の**出版値はこちら** (`phase_fractions` ではない)。
    phase_weight_fractions: Mapping[str, float] = field(default_factory=dict)
    # 相名→重量分率の esd。calcMassFracs が Jacobian + 共分散行列から伝播した値。**3 状態を区別する**
    #   (レビュー第6巡 HIGH; cell_esd と同型): ``>0.0`` = 分率を精密化した相の su / 単相は {name: 0.0}
    #   (自明な 1.0 に不確かさはない) / ``None`` = **多相なのにこの精密化から決まっていない**
    #   (相 Scale が最終共分散に無い = 全段 revert 等 → calcMassFracs が全相 su を厳密 0.0 にする)。
    #   相ごと欠落/空 dict = 分率非精密化・共分散なし。**多相の 0.0 を捏造しない** (無限精度の偽 su)。
    phase_weight_fraction_esd: Mapping[str, float | None] = field(default_factory=dict)
    # 【FR-318 電気化学制約向け (末尾追加・既定空で後方互換)】
    # 相名→原子ラベル→サイト多重度 (GSAS 原子行 cs+1)。`MobileSiteSpec.multiplicities` の照合材料
    #   (REQ-318-008: 呼び出し側指定の mult と GSAS 実値の不一致は静かに誤った x を作るため必ず照合する)。
    atom_multiplicity: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    # 相名→原子ラベル→占有率 esd。**2 状態を区別する** (cell_esd と同型の規律):
    #   ``>0.0`` = Afrac が最終共分散 varyList に載り精密化された su / ``None`` = この精密化では
    #   決まっていない (F フラグ無し・段 revert・共分散なし)。**0.0 を捏造しない**。
    atom_occupancy_esd: Mapping[str, Mapping[str, float | None]] = field(default_factory=dict)
    # 【restraint penalty 込みの Rwp (末尾追加・既定 None で後方互換)】: `StabilityOptions.
    #   enable_restraints` で拘束を χ² に入れたときだけ非 None。``None`` = penalty なし =
    #   `final_rwp` と同義。**`final_rwp` の意味は決して penalty 込みにしない** — 出版される
    #   数値の意味をオプションで切り替えると、同じ列に載った 2 つの Rwp が比較できなくなる。
    final_rwp_penalized: "float | None" = None
    # 【決まらなかったパラメータ (REQ-SAR-103, 末尾追加・既定空で後方互換)】: 最終収束後に残った
    #   ``esd >= |値|`` の変数。**これは失敗ではなく所見**である — 「このデータではこのパラメータは
    #   決まらない」という情報であり、握り潰すと NaCuHCF の Ow 判別 (占有率が Na>1/O<0 に発散した
    #   こと自体が決め手だった) と同種の診断信号を失う。`StabilityOptions.report_undetermined`
    #   を立てたときだけ埋まる (既定は空 = 診断を要求していない、であって「無かった」ではない)。
    undetermined_parameters: tuple[WeakVariable, ...] = ()
    # 上と同じ検出をしたが ``esd/|値|`` の比が**構造的に意味を持たない**ため判定対象外にした変数
    #   (既定 ``dAx/dAy/dAz`` = 座標シフト。`StabilityOptions.esd_ratio_exempt_tokens` 参照)。
    #   捨てずに別列で返すのは、報告が**何を見なかったか**を隠さないため。
    undetermined_exempt: tuple[WeakVariable, ...] = ()
    # この結果の fit で**凍結されていた**変数 (救済凍結 + 毎段プルーニング + 最終研磨の総和)。
    #   出版値がどの母数集合の上に載っているかを示す (空 = 何も凍結していない)。
    frozen_parameters: tuple[str, ...] = ()
    # 上下限の外へ出たので**境界値 (Size は置き直した値) で止めた**変数。値はデータが決めたものでは
    #   ないので、精密化結果や入力値と区別する (`claims` の出自 ``clamped``)。空 = 境界に達していない。
    clamped_parameters: tuple[str, ...] = ()
    # 最終研磨 (opt-in) の記録。None = 研磨を要求していない。`FinalPolish` 参照。
    final_polish: "FinalPolish | None" = None
    # 拘束の χ² 寄与 (``Rvals['RestraintSum']`` = pSum) の最終値。拘束が「どれだけ引いているか」を
    #   絶対量で見る唯一の窓 (0.0 = 拘束なし/無効)。
    #   【どの状態の値か】: `final_rwp` / `final_rwp_penalized` と**同じ「採用状態」**
    #   (最後の段が revert されたなら revert 後、最終研磨が適用されたならその後) の値であり、
    #   最終 gpx の ``Rvals`` から読む。
    #   **なぜ試行値ではなく採用状態なのか**: この 3 つは「出版される fit を説明する数字」の
    #   組であり、1 つだけ捨てた試行の値だと**存在しない状態**を報告してしまう。実測 (誤った
    #   S–O ターゲットで座標段が revert された run): ``final_rwp_penalized`` は penalty 込みの
    #   3876 (= penalty 3.687e9 の状態) なのに ``final_restraint_penalty`` は試行が最小化した
    #   後の 0.0845 で、この 2 つが両立する状態は存在しない。捨てた試行で拘束がどう振る舞ったかは
    #   ledger ``m7_stage_restraint_split`` の ``trial_*`` に段ごとに残る — 報告を混ぜるのではなく
    #   層を分けて両方見えるようにする。
    final_restraint_penalty: float = 0.0
    # 【構造の一致判定に必要な精密化座標 (末尾追加・既定空で後方互換)】: 2 つの精密化手順が
    #   **同じ解に収束したか**は Rwp では判定できない (T3 実測: Rwp 差 0.361 で格子 0.161% 違い)。
    #   座標は今まで結果に一切載っておらず、`_extract_state` は validity 用の位置リストを作って
    #   捨てていたため、③ は構造を報告することも比較することもできなかった。
    # 相名→原子ラベル→(x,y,z) 分率座標。出典は GSAS 原子行 ``row[cx..cx+2]``
    #   (`atomrows.atom_row`)。**``dAx`` の値ではない** — あれは精密化ごとに 0 へ再初期化される
    #   シフトである (`GSASIIstrIO.py:1732`)。**精密化したかどうかによらず全原子の 3 軸が載る**
    #   (解放しなかった軸も 0.0 で埋めず実際の値)。TOPAS 経路は最後に受理した run の ``Out()``
    #   (``coord`` / ``coord_unrefined``) から採る (`topas.engine._atom_coord_maps`)。例外は
    #   **3 軸の値が揃わなかった原子**で、0.0 で埋めずに載せない代わりに ``validity.warnings`` と
    #   ledger ``m12_topas_coord_gaps`` に名前を残す (ラベルの存在を前提に引かないこと)。
    atom_coords: Mapping[str, Mapping[str, CoordTriple]] = field(default_factory=dict)
    # 相名→原子ラベル→座標 esd。**3 状態を区別する** (`cell_esd` と同型):
    #   ``>0.0`` = ``dA{axis}`` の sig (独立軸と、``depSigDict`` 経由の結束軸の双方) /
    #   ``0.0`` = **対称拘束で厳密に固定** (GSAS は変数にすらしない = 真の陳述) /
    #   ``None`` = この精密化では決まっていない (座標段未解放・段 revert・共分散なし)。
    #   **0.0 を捏造しない** — 0.0 は既に「対称固定」の意味を持つため、混同すると
    #   「厳密に固定された座標」と「決まらなかった座標」が区別できなくなる。
    atom_coord_esd: Mapping[str, Mapping[str, CoordEsd]] = field(default_factory=dict)
    # 相名→原子ラベル→``GetCSxinel(sytsym)[0]`` の生値 (`atomrows.FreeIndex`)。
    #   ``0``=対称固定 / 三つ組内で一意な正値=独立 / 他軸と一致する正値=**結束**。
    #   bool へ潰すと結束軸が独立に見えるので生の整数で運ぶ (一致判定が「片方だけ対称固定」を
    #   `INCOMPARABLE` と言い切るための根拠)。
    atom_coord_free_index: Mapping[str, Mapping[str, tuple[int, int, int]]] = field(
        default_factory=dict
    )
    # 相名→原子ラベル→Uiso esd。**2 状態** (`atom_occupancy_esd` と同型): ``>0.0`` / ``None``。
    #   異方性原子 (``row[cia] == "A"``) はキーごと欠落する (`atom_uiso` と同じ規律)。
    atom_uiso_esd: Mapping[str, Mapping[str, "float | None"]] = field(default_factory=dict)
    # per-histogram (索引順): プロファイル項の**解放フラグ**。`_extract_profile` が既に読みながら
    #   捨てていた第 3 要素 (`inst[key][2]`)。esd の有無とは別の問いに答える —
    #   esd は「最後の精密化で決まったか」、フラグは「この手順がそもそも解放を試みたか」。
    #   手順ごとに解放集合が違う (default と serious) ため、両方ないと「凍結していた」と
    #   「試したが決まらなかった」が区別できない。
    hist_profile_refined: tuple[Mapping[str, bool], ...] = ()
    # per-histogram (索引順): プロファイル項の esd。**2 状態** (``>0.0`` / ``None``)。
    #   装置パラメータに対称固定は無いので ``0.0`` 状態は存在しない。
    hist_profile_esd: tuple[Mapping[str, "float | None"], ...] = ()
    # 【微細構造 (結晶子サイズ / 微小歪み)】: 相名 → ``"hist{i}"`` → 値。HAP パラメータなので
    #   `hist_profile` (装置パラメータ) には入らず、これまで結果に一切載っていなかった。
    #   **収束の判定対象は「構造 + 歪」**であり、Caglioti U/V/W のような装置側の nuisance とは
    #   区別する必要がある (プロファイルは最良フィットを選べば足りるが、歪は物理量)。
    #   異方 (uniaxial/generalized) の場合は代表成分 (等方相当) のみを載せる。
    hap_size: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    hap_mustrain: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    # 同型の 2 状態 esd (``>0.0`` / ``None``)。
    hap_size_esd: Mapping[str, Mapping[str, "float | None"]] = field(default_factory=dict)
    hap_mustrain_esd: Mapping[str, Mapping[str, "float | None"]] = field(default_factory=dict)
    # 【どのエンジンで精密化したか】: "gsasii" (既定) / "topas" (M12)。**Rwp や BIC を跨いで
    #   比較するときの前提条件**なので結果に常設する。両バックエンドは rwp/chi2 のセマンティクスを
    #   揃えてあるが (TOPAS は背景込みの `r_wp` を採る — `r_wp_dash` は背景差引きで非互換)、
    #   出所を隠すと「同じ数字だから同じ条件」と読まれてしまう。
    backend: str = "gsasii"
    # 【バックエンド中立の成果物ハンドル】: GSAS は `gpx_path` と同じ .gpx、TOPAS は
    #   INP/.out/results.txt を残したディレクトリ。`gpx_path` は GSAS 専用のまま残す
    #   (MEM 経路が .gpx を要求するため; TOPAS では空文字となり MEM は適用できない)。
    project_path: str = ""
    # 【ヒストグラム別 Rwp】: 索引順の (2θ ヒストグラムごとの) Rwp。joint では放射源ごとに
    #   当てはまりが大きく違うのが普通なので、総合値だけでは**どちらが悪いのか分からない**。
    #   総合値 (`final_rwp`) と混同しないこと — TOPAS 経路では `.out` の総合値を `final_rwp`
    #   に採り、ここには各 `xdd` の値を入れる。空 = 未計測 (バックエンドが出さない)。
    histogram_rwp: tuple[float, ...] = ()
    # 【相ごとの積分計算強度】(fit-then-judge P1a): 相名 → ヒストグラム索引順の Σ Fc²·Icorr
    #   (GSAS の反射リスト。Icorr はスケール・多重度・偏光・選択配向・吸収・Lorentz・体積の
    #   補正 Vst を含むので、相の**散乱寄与**そのもの)。テンプレートが対象相を「潰れうる段 0 の
    #   相分率」ではなくこれで決めるための観測。その相がヒストグラムに無い/反射リストが空なら
    #   要素が None。**フィールド全体が None = 計測していない** (例: TOPAS 経路)。観測のみ。
    phase_integrated_intensity: "Mapping[str, tuple[float | None, ...]] | None" = None
    # 【座標の自由度の食い違い】(fit-then-judge P1a): 相名 → (原子ラベル, 原子行の site symmetry,
    #   座標から再計算した site symmetry) の列。engine は原子行の site symmetry で座標を解放するか
    #   決めるが、解釈できないと**黙って凍結する**。再計算 (`SytSym`) と独立変数の並びが違う原子を
    #   ここに出す (再計算できなければ "?")。空 = 食い違いなし、**None = 計測していない**
    #   (例: TOPAS 経路 — 空と混同させない)。観測のみ。
    coordinate_freedom_mismatches: "Mapping[str, tuple[tuple[str, str, str], ...]] | None" = None
    # 【書き出した精密化後の構造】(fit-then-judge P1a): 相名 → CIF パス。
    #   GSAS 経路は `run_auto_rietveld(export_cif_dir=)` を指定したときだけ埋まる。TOPAS 経路
    #   (#294) は ``export_cif_dir`` があればそこへ、無ければ成果物 (`project_path`) の中へ書く
    #   (結果に載せた格子・座標・占有率・Uiso の値)。空 = 書き出していない。
    exported_cifs: Mapping[str, str] = field(default_factory=dict)
    # 【成果物の退避理由】: 頼まれた根 (`gpx_dir` / env / データ隣接) に run ディレクトリを
    #   作れず、成果物 (`gpx_path` / `project_path`) を**一時領域へ退避して保存した**ときの理由
    #   (`gpxstore.ArtifactPlan.fallback_reason`)。"" = 退避していない (保存しなかった・保存に
    #   失敗した場合も "" — そちらは台帳の ``m7_gpx_error`` / ``m12_project_error``)。
    #   台帳の ``m7_gpx_fallback`` / ``m12_project_fallback`` と同じ値だが、台帳は任意で
    #   ② の単発経路は台帳を返さないので、**結果に載せないと ③ には %TEMP% を指すパスしか
    #   見えない** (gpx-retention 設計 §5)。エンジンが自分で run ディレクトリを解決した
    #   単発経路でだけ非空になる — 系列・探索等の入口が解決した文脈の下では、理由はその入口が
    #   1 度だけ記録する (結果ごとに繰り返さない)。
    artifact_fallback_reason: str = ""
    # 【座標ジッタで engine が**実際に動かした**軸数】(マルチスタートの構造軸)。摂動を要求して
    #   いない run は 0。対称固定の軸・結束軸の従属側・``frozen_coord_labels`` の原子は数えない。
    #   マルチスタートはこれを傍証の条件 (`perturbation_had_no_effect`) に使う — 結果の自由度指標
    #   から数え直すと、engine が動かさなかった軸を「試験した」と数える余地が残る。
    coord_jitter_axes_moved: int = 0
    # 【座標ジッタ/プローブで実際に動かした座標のキー】(fit-then-judge P1-1B): ``"<相>.<ラベル>.<x|y|z>"``。
    #   結束軸の従属側を含む。値ごとの証人 (`claims`) が「この座標は試験した」を判定する — 件数だけでは
    #   「どの軸を試験したか」が分からず、振っていない軸まで `determined`/`locally_stable` にしうる。
    coord_jitter_moved: tuple[str, ...] = ()
    # 【各座標を実際に何だけ動かしたか】(分率の絶対値; キーは ``coord_jitter_moved`` と同じ)。結束の組の
    #   従属軸は係数比ぶんしか動かない ((x,2x,z) のプローブでは x は amp の半分) ので、claims は「振った量が
    #   一致の許容幅を超えたか」を**軸ごとにこの値で**判定する。記録の無い座標には証人を付けない (fail closed)
    coord_jitter_shift: Mapping[str, float] = field(default_factory=dict)
    # 【最終の共分散の記録】(fit-then-judge P1-1A): 最終段の varyList・従属変数・|ρ|≥0.9 の対。
    #   値の出自 (`claims`) の典拠 — esd の三状態は「未解放・revert・共分散なし」を区別しない。
    #   **None = 共分散が無い/計測していない** (TOPAS 経路・精密化の失敗)。観測のみ。
    final_covariance: "CovarianceRecord | None" = None
    # 【値のキー → 依存する GSAS 変数名】(fit-then-judge P1-1A): `claim_variables.claim_variable_names`。
    #   相 id・原子行の添字を知っているのが engine だけなので engine が作る。None = 計測していない。
    claim_variables: "Mapping[str, tuple[str, ...]] | None" = None
    # 【計算反射の位置】(fit-then-judge P1-1A): 先頭ヒストグラムの全相の反射の 2θ (精密化範囲内、
    #   昇順)。相集合の完全性の証人 (反射から離れた窓の残差) の入力。None = 計測していない
    #   (反射リストが無い・TOPAS 経路)。空タプルは「範囲内に反射が無い」。観測のみ。
    reflection_two_theta: "tuple[float, ...] | None" = None
    # 【残差の点ごとのピーク幅】 (2026-12-02): `residual_two_theta` の各点での FWHM [°2θ] を
    #   **バックエンド自身のピーク形状の式**で出したもの。空なら証人は `hist_profile[0]` (GSAS の
    #   U,V,W,X,Y) から幅を作る (GSAS 経路)。TOPAS の TCHZ はガウス分散に Abs() を掛け、
    #   CS_L/Strain_L が別に幅を足すので、GSAS の式へ換算して通すと幅が変わる — だから幅そのものを運ぶ。
    residual_fwhm: tuple[float, ...] = ()
    # 【系列で固定する量の値】(#249 受け入れ条件 3): 代表フレームで決めた値を、系列の全フレームの
    #   `PhaseSpec.fixed_preferred_orientation` / `fixed_crystallite_size_nm` へそのまま渡すための出力。
    #   レイアウトは `cell_strain` と同じ (相名 → ``"h<索引>"`` → 値)。**TOPAS 経路だけが埋める**
    #   (GSAS 経路は空 — 固定の入力も GSAS は拒否する)。ゼロ点は `hist_profile[i]["Zero"]`。
    #   選択配向は `FixedPreferredOrientation.to_dict` の形 (``{"order", "coefficients"}``,
    #   0 次の ``y00``/``k00`` を除く)。段に preferred_orientation / size_strain が無く張られていない相は載らない。
    preferred_orientation: Mapping[str, Mapping[str, Mapping[str, object]]] = field(
        default_factory=dict
    )
    crystallite_size_nm: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    # 【電池セルの層補正】(`HistogramSpec.cell_layers`, TOPAS 経路だけが埋める): ヒストグラム順。
    #   s₀ = 先頭層の入射面の変位 [mm] (層を持たないヒストグラムは None)。esd は解放して精密化した
    #   ときだけ (固定・未精密化は None — 0.0 を捏造しない)。系列ではこの値を
    #   `CellLayerStack.with_fixed` で全フレームへ配る。層ごとの位置は厚みから導けるので載せない。
    hist_cell_displacement_mm: tuple["float | None", ...] = ()
    hist_cell_displacement_esd: tuple["float | None", ...] = ()
    # 層ごとに解いた µ [1/cm] と出どころ (ヒストグラム → 層 → (層名, µ, 出どころ))。µ は入力から
    #   導かれる量だが相の構造と波長にも依存するので監査のために残す。
    hist_cell_layer_mu: tuple[tuple[tuple[str, float, str], ...], ...] = ()
    # 【相ごとの装置プロファイル】(#294, TOPAS 経路だけが埋める): 相名 → ``"h<索引>"`` →
    #   {U,V,W,X,Y} (**GSAS の語彙と単位**; `topas.instrument.tchz_to_gsas_cw_profile`)。TOPAS は
    #   ``TCHZ_Peak_Type`` を相ごとに持つ (GSAS はヒストグラムに 1 つ)。全相で値が一致するときだけ
    #   `hist_profile` にも U..Y を載せる — 相で違う値のどれかを黙ってヒストグラムの値と名乗らない。
    phase_profile: Mapping[str, Mapping[str, Mapping[str, float]]] = field(default_factory=dict)
    # 【幅を全部サイズとみなした下限】 (TOPAS 経路だけが埋める): 相名 → ``"h<索引>"`` → [nm]。
    #   装置・歪みの広がりを引いていないので**結晶子サイズとして引用しない** — 幅が数 nm 相当の
    #   偽の相を見つけるための量 (`topas.result_export.width_size_bounds_nm`)。
    width_size_bound_nm: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    # 【段列の後の最終検査】 (`topas.finalize`, TOPAS 経路だけが埋める; 回さなかった解析は空):
    #   ``retested`` = 再試験した段 [{stage, adopted, rwp}]、``false_minimum`` = 偽極小の検査
    #   {performed, adopted, rwp_before, rwp_after, reset, reason}、``occupancy_adp_correlations`` =
    #   [{occupancy, adp, correlation_percent}]、``pawley`` = 構造を反射ごとの自由な強度に替えた
    #   フィットの {performed, rwp, gap, histogram_rwp, reason} (gap = 構造の足りない分)。**問題が無くても検査した事実を残す**。
    final_checks: Mapping[str, object] = field(default_factory=dict)
    # 【計算パターン】(#294, TOPAS 経路だけが埋める): ヒストグラム順のファイルパス。タブ区切りで
    #   先頭行が見出し ``#x yobs ycalc ydiff weight ycalc_nonphase ycalc[<相名>]…``。最後に受理した
    #   段の tc.exe が書いた値 (``xdd_out`` / ``phase_out_X``)。``ycalc_nonphase`` = Ycalc − Σ相
    #   (背景など相以外の寄与)。成果物 (`project_path`) の中に置くので、成果物を保存しなかった
    #   解析・受理した段が無い解析は空。GSAS 経路は ``gpx_path`` の .gpx が Ycalc を持つので空。
    fit_pattern_paths: tuple[str, ...] = ()
    # 【相に属する変数の数】(#262): 相名 → 最終状態で実際に精密化した、その相の変数の数 (格子・座標・
    #   Uiso・サイズ/歪みなど)。**相分率 (Scale) は数えない** — 和=1 の拘束の下では GSAS が相に属さない
    #   名前 (``::constr0``) に置き換えるので、有無が拘束の書き方で変わる。相集合の違う fit を bic で
    #   比べるとき、足した相の罰の下限に使う。空 = 数えられなかった (共分散なし/スタブ)。
    phase_n_params: Mapping[str, int] = field(default_factory=dict)
    # 相名 → 解放したが上下限で止まって、最後の精密化の変数から外れた数 (`clamped_parameters` のうちその
    #   相のもの。上の ``phase_n_params`` には入らない)。止まった値もデータが選んだものなので、相を足した
    #   罰に数える — 数えないと、余分な相ほど変数が端で止まりやすい分だけ採られやすくなる。
    phase_n_clamped: Mapping[str, int] = field(default_factory=dict)
    # 【格子を止めたまま終わった相 (#190)】: 格子が発散したので、出発値 (または発散する前の値) で固定した
    #   相の名前。``refined_cells`` の値はデータが決めたものではない。相を足すかどうかの判定はこれを見る —
    #   見ないと、格子の決まらない余分な相でも他の相が普通に解けた分だけ Rwp が良くなり、採られてしまう。
    held_cells: tuple[str, ...] = ()
    # 【除外窓の外だけで測り直した Rwp (#192)】: GSAS-II は除外した点を分母から外さないので、``final_rwp`` は
    #   窓に強いピークがあるほど小さく出る。除外窓を使った fit の受理基準と、窓の違う fit どうしの比較には
    #   こちらを使う。``None`` = 補正が要らない (除外窓が無い・TOPAS は元から残した点だけで計算する) か、
    #   測り直せなかった (``validity.warnings`` に出る)。
    rwp_included: "float | None" = None

    @property
    def failed_stages(self) -> tuple[str, ...]:
        """計算が成り立たずに revert された段のラベル (#190)。「改善しなかった」段は含まない。

        これらの段が解放したパラメータは結果に入っていないので、件数の違う結果どうしの Rwp は
        「同じ手順を最後まで回した」比較ではない。
        """
        from .stagepolicy import failed_stages

        return tuple(s.label for s in failed_stages(self.stage_results))
