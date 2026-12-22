"""装置パラメータ + 観測データの TOPAS 向け変換 (M12 T4) — 純関数。

GSAS-II の装置ファイル 2 形式を読む:

- **``.instprm``** (新形式): ``Key:value`` 行。``Lam``/``Lam1``/``Lam2``・``Zero``・
  ``U,V,W,X,Y,SH/L``・TOF の ``difC``/``difA``/``difB``/``Zero``・``Type`` (``PXC``/``PNC``/``PNT``)。
- **``.PRM``** (旧形式): 固定桁。``INS   HTYPE`` で種別、``INS  1 ICONS`` に λ1/λ2/Zero。

観測データは `reference.io.load_pattern_with_esd` で読み、TOPAS が確実に読める ``.xye``
(2θ, 強度, σ の 3 列) へ書き出す。これで ``.XRA``/``.fxye``/``.gsa``/``.xrdml`` などの
入力形式差を TOPAS へ持ち込まない。

**【プロファイル係数の換算】**: TOPAS の ``TCHZ_Peak_Type(u,v,w,z,x,y)`` は GSAS と同じ
Thompson-Cox-Hastings 擬 Voigt だが、**同名の係数が同じ意味とは限らない**。両者の定義を
突き合わせると (GSAS-II ``GSASIImath.getCWsig``/``getCWgam`` 対 ``topas.inc`` の
``TCHZ_Peak_Type``):

======================  ===========================  ===========================
量                      GSAS-II                      TOPAS
======================  ===========================  ===========================
ガウス                  σ² = U tan²θ + V tanθ + W    FWHM² = u tan²θ + v tanθ + w + z/cos²θ
(単位)                  センチ度² の**分散**         度² の **FWHM²**
ローレンツ              FWHM = X/cosθ + Y tanθ + Z   FWHM = x tanθ + y/cosθ
(単位)                  センチ度                     度
======================  ===========================  ===========================

したがって ``u,v,w = U,V,W × 8ln2/10⁴`` (分散→FWHM² と センチ度→度)、
``x = Y/100`` かつ ``y = X/100`` — **X と Y は入れ替わる** (size 由来と歪み由来が逆)。
GSAS の ``Z`` はローレンツ幅の定数項、TOPAS の ``z`` はガウスの 1/cos²θ 項で**別物**なので
写さない。:func:`gsas_cw_profile_to_tchz` がこの換算を持つ。

**種付けの既定 (engine 側, #221 で ON)**: この換算関数と :func:`histogram_to_topas` は
``seed_profile`` を明示で受けるだけで、既定は `engine.run_topas_rietveld` が持つ。
以下は 2026-08 に既定 OFF とした当時の根拠で、#218 後は再現しない (下の ⚠)。
TCHZ マクロの箱 ``min = Max(-1, Val-.1); max = Min(2, Val+.1)`` は **``Val`` を毎回評価する
移動する箱**なので、汎用初期値 (w=0.003) から出発しても十分遠くまで歩ける (実 garnet で
w 0.003 → 0.143)。一方 GSAS が配る装置ファイルは "DUMMY" と自称する**公称値**のことがあり、
実 D1A では較正値 w=0.361 が実データの好む 0.143 の 2.5 倍だった。そこから出発すると
移動箱が届かず、種付けの方が悪くなる (garnet 12.3% → 14.9%)。ラボ X 線 (T1/T3) は
公称値が汎用初期値とほぼ同じで差が出ない。**較正済みの実装置ファイルを持つ呼び出し側が
明示的に有効化する**のが正しい使い方。

⚠ **#218 (段の間の値の持ち越し) 後の再測では garnet の悪化は消えた** (5.557 → 5.557%)。
以前は種付けた S1 profile が悪化 → revert され、後段が公称値のプロファイルのまま解かれて
いた (段を出発値から解き直していたため)。2026-10-20 にベンチ全体 (T1/T2/T3/T3-joint/
T4×2・実 CaTeO3・放射光 CeO2/NaCuHCF の公称装置ファイル) を種付けあり/なしで測り直し、
validity を変える構成も目立って悪化する構成も無かったので engine の既定を ON にした (#221,
`docs/benchmark/m12-topas/README.md` §#221)。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

from ..autorietveld.model import (
    AXIAL_PROFILE_KEY,
    BackgroundPeak,
    Geometry,
    HistogramSpec,
    Radiation,
)
from .inp import _NUMBER, Param, TopasHistogram

__all__ = [
    "GSAS_SIGMA_TO_TCHZ",
    "HISTOGRAM_SPEC_FIELDS",
    "InstrumentSpec",
    "TOF_RELATIVE_RESOLUTION",
    "ZERO_POINT_LIMIT_DEG",
    "check_histogram_specs_supported",
    "gsas_cw_profile_to_tchz",
    "histogram_to_topas",
    "read_instrument",
    "released_tchz_names",
    "repair_tchz_seed",
    "tchz_gaussian_width_sq_min",
    "tchz_line",
    "tchz_to_gsas_cw_profile",
    "tchz_values",
    "tchz_width_sq_tolerance",
    "tof_peak_type",
    "toggle_tchz_declarations",
    "write_xye",
]

TOF_RELATIVE_RESOLUTION: float = 1.4e-3
"""TOF の初期ピーク幅を置くための相対分解能 Δd/d。

GSAS の ``sig-1``/``sig-2`` は**分散**の d²/d⁴ 係数、TOPAS は **FWHM** の d/d² 係数で
**関数形が違う** (√の中の和 対 和)。加えて実 POWGEN の ``sig-1`` は**負** (-167.4) なので
平方根が取れず、素直な写像が存在しない。そこで物理的に意味のある量から置き直す:
``FWHM[µs] ≈ (Δd/d)·difC·d`` なので d の係数が ``(Δd/d)·difC`` になる。

0.14% は実 POWGEN の GSAS 係数から d≈1Å で復元した値 (FWHM 30.7 µs / difC 22600)。
以降は ``tof_profile`` 段が実測へ寄せる。
"""

_LN_ONE_THOUSAND: float = math.log(1000.0)
"""``exp_conv_const`` の値は「0.001 まで減衰する距離」= 時定数 × ln(1000) (`tof_peak_type`)。"""

GSAS_SIGMA_TO_TCHZ: float = 8.0 * math.log(2.0) / 1.0e4
"""GSAS の U,V,W (センチ度² の**分散**係数) → TOPAS の u,v,w (度² の **FWHM²** 係数)。

``FWHM = √(8ln2)·σ`` と センチ度 → 度 の ``/100`` を合わせて ``8ln2/10⁴``。
"""

ZERO_POINT_LIMIT_DEG: float = 0.5
"""2θ ゼロ点を装置の宣言値から動かしてよい幅 [度]。

``ZE`` マクロ内蔵の箱は ``±100 × データ刻み`` で、刻み 0.05° の CW 中性子では **±5°**。
実 garnet (プロファイル種付けを有効にした構成) ではこの緩さで格子解放段のゼロ点が **+1.16°**
まで暴走し Rwp 18.5 → 51.3 になった。1° を超える 2θ ゼロ点は「ゼロ点」ではなく波長か指数付けの
誤りであり、**数値的事故であって情報ではない** (GSAS 経路の
`autorietveld.bounds.displacement_box_bounds` と同じ論法)。

実測で ±0.1/±0.2/±0.5 はいずれも同じ解 (ze = −0.0406°, Rwp 19.384) に収束し、±1.0 だけが
暴走側の谷に落ちる。物理的に緩く、かつ事故を除ける側として 0.5 を採る。**既定構成
(種付け off) では現に binding していない** (T1/T2/T3 とも値が変わらない) が、束縛を外すと
再現する失敗経路が実在するので恒久的に張る。
"""

_ICONS = re.compile(r"^INS\s+\d*\s*ICONS(.*)$")
_HTYPE = re.compile(r"^INS\s+HTYPE\s+(\S+)")
_PRCF_HEAD = re.compile(r"^INS\s+\d*PRCF1\s+(.*)$")
_PRCF_LINE = re.compile(r"^INS\s+\d*PRCF1(\d)(.*)$")


@dataclass(frozen=True)
class InstrumentSpec:
    """装置記述 (放射源に依らない共通形)。"""

    lam1: "float | None" = None
    lam2: "float | None" = None
    lam_ratio: float = 0.5
    zero: float = 0.0
    difc: "float | None" = None
    difa: float = 0.0
    difb: float = 0.0
    """GSAS の TOF 位置式 ``Zero + difC·d + difA·d² + difB/d`` の 1/d 係数 (#179)。"""
    tof_zero: float = 0.0
    is_tof: bool = False
    is_neutron: bool = False
    profile: "dict[str, float] | None" = None
    """GSAS の U,V,W,X,Y,SH/L (**GSAS の単位系のまま**)。

    TOPAS へ渡す前に必ず :func:`gsas_cw_profile_to_tchz` を通すこと。
    """
    polarization: "float | None" = None
    """GSAS の ``Polariz.`` (0.5 = 無偏光 / 1 = 完全偏光)。ファイルに無ければ None。

    実験室 X 線の偏光因子はここから :func:`lab_lp_factor_line` で組む (推測で埋めない)。
    """
    azimuth: float = 0.0
    """GSAS の ``Azimuth`` (偏光面に対する検出器の方位角, °)。偏光因子の式に入る。"""


def _read_instprm(text: str) -> InstrumentSpec:
    values: dict[str, float] = {}
    type_token = ""
    for raw in text.splitlines():
        key, sep, value = raw.partition(":")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if key == "Type":
            type_token = value
            continue
        try:
            values[key] = float(value)
        except ValueError:
            continue
    is_tof = "difC" in values or type_token.endswith("T")
    is_neutron = type_token.startswith("PN")
    # 【TOF の係数も残す】: alpha/beta を捨てると TOPAS 側は汎用初期値からピーク形状を
    #   作ることになる。**ピークはどこかに立つので tc.exe は正常終了し Rwp だけが悪い**
    #   (#179 の T4 で TOF 側が 49% で頭打ちだった主因候補)。
    keys = ("U", "V", "W", "X", "Y", "SH/L", "alpha", "beta-0", "beta-1", "beta-q",
            "sig-0", "sig-1", "sig-2")
    profile = {k: values[k] for k in keys if k in values}
    return InstrumentSpec(
        lam1=values.get("Lam1", values.get("Lam")),
        lam2=values.get("Lam2"),
        lam_ratio=values.get("I(L2)/I(L1)", 0.5),
        zero=values.get("Zero", 0.0) if not is_tof else 0.0,
        difc=values.get("difC"),
        difa=values.get("difA", 0.0),
        difb=values.get("difB", 0.0),
        tof_zero=values.get("Zero", 0.0) if is_tof else 0.0,
        is_tof=is_tof,
        is_neutron=is_neutron,
        profile=profile or None,
        polarization=values.get("Polariz."),
        azimuth=values.get("Azimuth", 0.0),
    )


#: 旧 ``.PRM`` の ``ICONS`` 値 (12 桁目以降) で偏光が入る固定桁。GSAS-II ``GSASIIfiles``
#: (``sfloat(s[40:50])`` → ``Polariz.``) と同じ。空白分割は空欄の桁で番号がずれる。
_ICONS_KEY_WIDTH = 12
_ICONS_POLARIZATION = slice(40, 50)
_DETAZM = re.compile(r"^INS\s+\d*DETAZM(.*)$")


def _fixed_float(text: str) -> "float | None":
    token = text.strip()
    return float(token) if token and _is_number(token) else None


def _read_prm(text: str) -> InstrumentSpec:
    """旧 GSAS ``.PRM``。``INS  1 ICONS  <λ1> <λ2> <Zero> …`` と ``INS   HTYPE  PXCR``。

    プロファイル係数は ``INS  1PRCF1 `` (型・係数個数) と ``INS  1PRCF11``/``12`` から拾う。
    写像は GSAS-II ``GSASIIfiles`` の CW 分岐に合わせる:

    - ``PRCF11`` の先頭 3 つが **GU, GV, GW** (常にここ)
    - ``PRCF12`` を **LX, LY, S, H** と読んでよいのは**型 3 のときだけ**。型 1/2 の
      ``PRCF12`` は別の量なので、読むとローレンツ幅を捏造することになる。
    """
    lam1 = lam2 = None
    zero = 0.0
    polarization: "float | None" = None
    azimuth = 0.0
    htype = ""
    profile_type: "int | None" = None
    coefficients: dict[int, list[float]] = {}
    for raw in text.splitlines():
        htype_match = _HTYPE.match(raw)
        if htype_match:
            htype = htype_match.group(1)
            continue
        icons = _ICONS.match(raw)
        if icons:
            numbers = [float(t) for t in icons.group(1).split() if _is_number(t)]
            if len(numbers) >= 1:
                lam1 = numbers[0]
            if len(numbers) >= 2 and numbers[1] > 0:
                lam2 = numbers[1]
            if len(numbers) >= 3:
                zero = numbers[2]
            # 【偏光は固定桁で読む】: 空白分割の番号は空欄の桁でずれる (11-BM の .prm)。
            polarization = _fixed_float(raw[_ICONS_KEY_WIDTH:][_ICONS_POLARIZATION])
            continue
        detazm = _DETAZM.match(raw)
        if detazm:
            azimuth = _fixed_float(detazm.group(1)) or 0.0
            continue
        line = _PRCF_LINE.match(raw)
        if line:
            coefficients[int(line.group(1))] = [
                float(t) for t in line.group(2).split() if _is_number(t)
            ]
            continue
        head = _PRCF_HEAD.match(raw)
        if head:
            tokens = [t for t in head.group(1).split() if _is_number(t)]
            if tokens:
                profile_type = abs(int(float(tokens[0])))
    return InstrumentSpec(
        lam1=lam1,
        lam2=lam2,
        zero=zero,
        is_neutron=htype.startswith("PN"),
        is_tof=htype.endswith("T"),
        profile=_prm_profile(profile_type, coefficients),
        polarization=polarization,
        azimuth=azimuth,
    )


def _prm_profile(
    profile_type: "int | None", coefficients: "dict[int, list[float]]"
) -> "dict[str, float] | None":
    """``PRCF11``/``PRCF12`` を GSAS の U,V,W,X,Y,SH/L へ写す。"""
    gaussian = coefficients.get(1, [])
    if len(gaussian) < 3:
        return None
    profile = {"U": gaussian[0], "V": gaussian[1], "W": gaussian[2]}
    lorentzian = coefficients.get(2, [])
    if profile_type == 3 and len(lorentzian) >= 4:
        profile["X"] = lorentzian[0]
        profile["Y"] = lorentzian[1]
        profile["SH/L"] = lorentzian[2] + lorentzian[3]
    return profile


_TCHZ_FROM_GSAS_GAUSSIAN = (("u", "U"), ("v", "V"), ("w", "W"))
#: ローレンツ項は**名前が入れ替わる** — GSAS は ``X/cosθ + Y tanθ``、TOPAS は
#: ``x tanθ + y/cosθ``。取り違えると size 由来と歪み由来が逆になる。
_TCHZ_FROM_GSAS_LORENTZIAN = (("x", "Y"), ("y", "X"))


def gsas_cw_profile_to_tchz(profile: "Mapping[str, float]") -> "dict[str, float]":
    """GSAS の CW プロファイル係数を TOPAS ``TCHZ_Peak_Type`` の単位系へ換算する。

    換算則はモジュール docstring の表を参照。装置ファイルに無い係数は**入れない**。
    GSAS の ``Z`` は TOPAS の ``z`` と別物なので写さない。

    **ローレンツ項が 0 のときも種にしない**: GSAS が配る DUMMY 装置ファイルは LX/LY を 0 で
    埋めているが、それは「測って 0 だった」ではなく**情報が無い**という意味である。0 を種に
    するとピークが純ガウスの初期形になり、既定値から始めるより悪い出発点になる
    (実 fluoroapatite で初期段 45.4 → 54.2)。ガウス項は 0 が意味を持つので区別しない。
    """
    seed: dict[str, float] = {}
    for topas_key, gsas_key in _TCHZ_FROM_GSAS_GAUSSIAN:
        if gsas_key in profile:
            seed[topas_key] = float(profile[gsas_key]) * GSAS_SIGMA_TO_TCHZ
    for topas_key, gsas_key in _TCHZ_FROM_GSAS_LORENTZIAN:
        if profile.get(gsas_key):
            seed[topas_key] = float(profile[gsas_key]) / 100.0
    return seed


def tchz_to_gsas_cw_profile(tchz: "Mapping[str, float]") -> "dict[str, float]":
    """TOPAS ``TCHZ_Peak_Type`` の係数を GSAS の CW プロファイル係数 (GSAS の単位) へ戻す (#294)。

    :func:`gsas_cw_profile_to_tchz` の逆 (換算は線形なので **esd も同じ関数で戻せる**)。
    ``x``/``y`` は ``Y``/``X`` へ**入れ替わる**。``z`` は GSAS に対応物が無いので写さない。
    結果を GSAS の語彙 (`AutoRietveldResult.hist_profile`) で返すので、標準試料で決めた値を
    GSAS 経路の装置ファイルや `resolution.InstrumentProfile` へそのまま渡せる。
    """
    gsas: dict[str, float] = {}
    for topas_key, gsas_key in _TCHZ_FROM_GSAS_GAUSSIAN:
        if topas_key in tchz:
            gsas[gsas_key] = float(tchz[topas_key]) / GSAS_SIGMA_TO_TCHZ
    for topas_key, gsas_key in _TCHZ_FROM_GSAS_LORENTZIAN:
        if topas_key in tchz:
            gsas[gsas_key] = float(tchz[topas_key]) * 100.0
    return gsas


def _is_number(token: str) -> bool:
    try:
        float(token)
    except ValueError:
        return False
    return True


def read_instrument(path: "str | Path") -> InstrumentSpec:
    """``.instprm`` / ``.PRM`` を読み分けて装置記述を返す。"""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    if "INS " in text and ":" not in text.split("\n")[0]:
        return _read_prm(text)
    return _read_instprm(text)


def write_xye(
    path: "str | Path", x: np.ndarray, y: np.ndarray, esd: "np.ndarray | None" = None
) -> Path:
    """(x, y, σ) を TOPAS が読む ``.xye`` (3 列) へ書き出す。

    :param esd: ファイルから読んだ σ。None なら計数統計の推定 √max(y,1) を書く (σ を
        持たない形式)。**TOPAS は σ 列から 1/σ² で重みを付ける** (`inp._weighting_line`) ので、
        ここで書く σ がそのまま点の重みになる。

    決定論的な書式で書く (NFR-102)。
    """
    out = Path(path)
    if esd is None:
        sigma = np.sqrt(np.maximum(np.asarray(y, dtype=float), 1.0))
    else:
        sigma = np.asarray(esd, dtype=float)
    lines = [
        f"{float(xi):.6f} {float(yi):.6f} {float(si):.6f}"
        for xi, yi, si in zip(np.asarray(x, dtype=float), np.asarray(y, dtype=float), sigma)
    ]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def lab_lp_factor_line(spec: InstrumentSpec, *, source: str = "") -> str:
    """実験室 X 線の Lorentz-偏光因子を装置ファイルの ``Polariz.``/``Azimuth`` から組む。

    GSAS-II が強度に掛ける偏光因子 (``GSASIIpwd.Polarization``) は
    ``a·cos²2θ + b`` (``a = (1−P)cos²φ + P sin²φ``・``b = (1−P)sin²φ + P cos²φ``、
    P = ``Polariz.``・φ = ``Azimuth``)。TOPAS の ``LP_Factor(c)`` の偏光部分は
    ``1 + cos²c·cos²2θ`` なので、**cos²c = a/b** と置けば定数倍 (scale が吸収する) を除いて
    同じ式になる。P = 0.5 (無偏光 = モノクロメータ無し) → c = 0°、P = 1 → c = 90°
    (Lorentz のみ)、グラファイト 2θm = 26.4° は P = 1/(1 + cos²26.4°) ≈ 0.555。

    以前は ``Polariz.`` を読まず一律 ``LP_Factor(26.4)`` を書いていた (フィルタのみの装置でも
    グラファイトモノクロメータの補正になり、同じ装置ファイルで GSAS-II と強度の 2θ 依存が
    違った)。**推測で埋めない**: ``Polariz.`` が無い (GSAS-II もそのファイルでは精密化できない
    — 実測 ``':0:Polariz.'`` の KeyError で停止)、または ``LP_Factor`` で表せない偏光
    (a/b > 1・b ≤ 0) は :class:`TopasInputError` で止める。

    :param source: エラーメッセージに出す装置ファイル名
    """
    from ..errors import TopasInputError

    where = f" ({source})" if source else ""
    if spec.polarization is None:
        raise TopasInputError(
            f"実験室 X 線の装置ファイル{where}に Polariz. がありません。TOPAS 経路は偏光因子を "
            "Polariz. から組みます (モノクロメータの有無は装置ファイルからしか分かりません。"
            "GSAS-II もこのファイルでは精密化できません — 実測 ':0:Polariz.' で停止)。"
            "モノクロメータ無し (Kβ フィルタのみ) なら Polariz.:0.5、GSAS-II の既定は 0.7 です。"
            "create_instrument_params(polarization=…) で書くか、ファイルに 1 行足してください"
        )
    p = float(spec.polarization)
    phi = math.radians(float(spec.azimuth))
    a = (1.0 - p) * math.cos(phi) ** 2 + p * math.sin(phi) ** 2
    b = (1.0 - p) * math.sin(phi) ** 2 + p * math.cos(phi) ** 2
    ratio = a / b if b > 0.0 else math.inf
    if not (math.isfinite(p) and math.isfinite(ratio) and -1e-12 <= ratio <= 1.0 + 1e-12):
        raise TopasInputError(
            f"装置ファイル{where}の偏光 Polariz.={p!r} (Azimuth={spec.azimuth!r}°) は TOPAS の "
            "LP_Factor(c) で表せません (cos²c = a/b が [0, 1] の外)。GSAS-II の偏光因子 "
            "a·cos²2θ + b と同じ式を作れないので止めます。値を確かめるか backend='gsasii' で回してください"
        )
    angle = math.degrees(math.acos(math.sqrt(min(max(ratio, 0.0), 1.0))))
    text = f"{angle:.6f}".rstrip("0").rstrip(".")
    return f"LP_Factor({text})"


def _emission_lines(spec: InstrumentSpec, radiation: Radiation) -> list[str]:
    """放射源の記述行を組む。"""
    if spec.is_tof:
        return []
    lam1 = spec.lam1
    if lam1 is None or not math.isfinite(lam1) or lam1 <= 0.0:
        raise ValueError(
            "装置ファイルから波長を読めませんでした。Cu Kα で埋める既定は行いません "
            "(誤った波長はピーク位置を系統的にずらし、格子がそれを吸収してしまうため)。"
        )
    lines = ["lam", "   ymin_on_ymax 0.0001"]
    if radiation.is_neutron or spec.is_neutron or spec.lam2 is None:
        lines.append(f"   la 1 lo {lam1!r} lh 0.1")
    else:
        # Kα1/Kα2 の二重線。比は装置ファイルの I(L2)/I(L1) (既定 0.5)。
        lines.append(f"   la 1 lo {lam1!r} lh 0.1")
        lines.append(f"   la {spec.lam_ratio!r} lo {spec.lam2!r} lh 0.1")
    return lines


#: `HistogramSpec` の各フィールドを TOPAS 経路がどう扱うか (**単一の真実源**)。値は (分類, 説明)。
#: 分類の意味は `structure.PHASE_SPEC_FIELDS` と同じ (``honored`` / ``refused`` / ``unused``)。
#:
#: **HistogramSpec にフィールドを足したら、ここで分類しない限りテストが落ちる**
#: (`tests/topas/test_histogram_spec_fields.py`)。以前の TOPAS 経路は ``absorption`` /
#: ``instrument_profile`` / ``profile_bounds`` / ``bank`` を一度も読まず、渡しても何もせずに
#: 完走していた — 装置分解能を固定したつもりで U,V,W が解放される・2 番目のバンクを頼んで
#: 先頭のバンクを解く、が Rwp にも note にも現れない。③ の手順書 (`skills/analyze`) もこの表と
#: 突き合わせる。
HISTOGRAM_SPEC_FIELDS: "dict[str, tuple[str, str]]" = {
    "data_path": ("honored", "`load_pattern_with_esd` で読み .xye に書き出す"),
    "instrument_path": ("honored", "波長・ゼロ点・TOF の difC/difA/difB・プロファイル係数を読む"),
    "radiation": ("honored", "放射源 (X 線/中性子/TOF) で INP の装置行を変える"),
    "geometry": ("honored", "Bragg-Brentano は LP 係数と吸収段の可否を変える"),
    "data_format": ("honored", "`load_pattern_with_esd` の読み方"),
    "bank": (
        "refused",
        "TOPAS 経路はバンクを選べず 1 バンクのファイルしか受けない (省略/1 は通る。複数バンクの"
        "ファイルは変換の時点で止まる)。2 以降は GSAS で回すか、そのバンクだけのファイルにして渡す",
    ),
    "two_theta_limits": ("honored", "start_X / finish_X"),
    "excluded_regions": ("honored", "exclude"),
    "temperature": ("honored", "ヒストグラム間の温度差で hydrostatic_strain 段を入れる (レシピ)"),
    "weight": ("honored", "weighting を係数倍する"),
    "absorption": (
        "refused",
        "吸収の**初期値**は読まない (absorption 段は µR=0.5 から始める)。GSAS は段を回さなくても"
        "この値で補正を掛けるので、0 以外は意味が変わる",
    ),
    "instrument_profile": (
        "honored",
        "TCHZ をこの値 (GSAS の U,V,W,X,Y を換算) で全段固定し、試料の広がりは CS_L/Strain_L が担う。"
        "CW のみ。Zero は出発値。軸発散は Simple_Axial_Model [mm] があればそれで固定し、無ければ "
        "peak_shape 段が合わせる (GSAS の SH/L は別の量なので写せない)",
    ),
    "profile_bounds": (
        "refused", "装置パラメータの物理拘束 (GSAS parmMin/parmMax) は GSAS 経路だけが張る",
    ),
    "absorber_layers": (
        "refused",
        "operando セルの吸収層補正 (#54) は未実装 — 高角の強度が補正されないまま完走する。"
        "TOPAS では cell_layers の相を持たない層 (純吸収体) として書く (上位互換)",
    ),
    "background_peaks": (
        "honored", "観測空間の固定擬 Voigt (PV マクロ = fit_obj)。精密化変数を増やさない。CW のみ (#249)",
    ),
    "fixed_zero_deg": (
        "honored", "th2_offset の定数 (prm を宣言しない = どの段も解放しない)。CW のみ (#249)",
    ),
    "cell_layers": (
        "honored",
        "電池セルの層ごとの位置 (入射面の変位 s₀ を cell_displacement 段で解放) と吸収を、共有 prm と"
        "相ごとの th2_offset / scale_pks / user_defined_convolution で張る (`topas.cell_layers`)",
    ),
}

#: 既定値ではないが**既定と同じ意味**になる値。``bank`` は TOPAS 経路が先頭のバンクを読むので 1 と同じ。
_SAME_AS_DEFAULT: "dict[str, tuple[object, ...]]" = {"bank": (1,)}


def _differs_from_default(name: str, value: object, default: object) -> bool:
    # bool は int の子なので ``True in (1,)`` が真になる — bank=True を bank 1 と読まない。
    same = () if isinstance(value, bool) else _SAME_AS_DEFAULT.get(name, ())
    if value == default or value in same:
        return False
    # 空の拘束・空の層は「指定なし」と同じ (None/() の既定と型が違うだけ)。
    if default in (None, ()) and isinstance(value, (Mapping, tuple, list)) and not value:
        return False
    return True


def _field_defaults(spec: HistogramSpec) -> "dict[str, object]":
    """フィールド名 → 既定値。``default_factory`` の欄も評価する (飛ばすと検査から漏れる)。"""
    from dataclasses import MISSING, fields

    defaults: dict[str, object] = {}
    for f in fields(spec):
        if f.default is not MISSING:
            defaults[f.name] = f.default
        elif f.default_factory is not MISSING:
            defaults[f.name] = f.default_factory()
    return defaults


def unsupported_histogram_fields(spec: HistogramSpec) -> "list[str]":
    """``refused`` に分類した欄のうち、既定値でないもの (``"名前 (説明)"`` の列)。"""
    defaults = _field_defaults(spec)
    return [
        f"{name} ({note})"
        for name, (kind, note) in HISTOGRAM_SPEC_FIELDS.items()
        if kind == "refused" and name in defaults
        and _differs_from_default(name, getattr(spec, name), defaults[name])
    ]


def check_histogram_specs_supported(histograms: "Sequence[HistogramSpec]") -> None:
    """TOPAS 経路が実装していないヒストグラムの指定を、**データを読む前に**拒否する。

    全ヒストグラムの該当欄を 1 度に全部名指す (直して回して次の欄・次のヒストグラムで止まる、を
    繰り返させない)。

    :raises TopasInputError: ``refused`` に分類したフィールドが既定値でないとき
        (② は error dict へ縮退する)
    """
    from ..errors import TopasInputError

    problems = [
        f"ヒストグラム {index}: " + " / ".join(used)
        for index, spec in enumerate(histograms)
        if (used := unsupported_histogram_fields(spec))
    ]
    if problems:
        raise TopasInputError(
            "TOPAS バックエンドはこの指定を実装していません — "
            + "; ".join(problems)
            + "。黙って捨てて精密化しないよう止めます。backend='gsasii' を使うか、指定を外してください"
        )


def _bank_count(text: str) -> int:
    """FXYE の ``BANK`` レコードの数。"""
    return sum(1 for line in text.splitlines() if line.lstrip().upper().startswith("BANK"))


def _check_single_bank(spec: HistogramSpec) -> None:
    """データ・装置ファイルが**1 バンク**であることを確かめる。

    TOPAS 経路の読み手はバンクを選べない: FXYE は全 ``BANK`` のデータ行を 1 本に**連結**し、
    ``.instprm`` は同じキーを後のバンクで上書きする (= 最後のバンクの校正になる)。GSAS は
    ``bank`` (省略時は 1) の 1 本だけを読むので、複数バンクのファイルを渡すと**両エンジンが
    別のデータを解いたまま完走する**。

    :raises TopasInputError: 複数バンクのファイルのとき
    """
    from ..errors import TopasInputError

    found: list[str] = []
    # GSAS (STD) 形式は先頭の BANK の npts 点だけを読むので連結は起きない (FXYE だけ検める)。
    if spec.data_format.upper() == "FXYE":
        text = Path(spec.data_path).read_text(encoding="utf-8", errors="replace")
        if (count := _bank_count(text)) > 1:
            found.append(f"データ {spec.data_path} に BANK が {count} 本")
    path = Path(spec.instrument_path)
    if path.suffix.lower() == ".instprm":
        keys = [
            line.partition(":")[0].strip()
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if ":" in line and not line.lstrip().startswith("#")
        ]
        repeated = sorted({k for k in keys if keys.count(k) > 1})
        if repeated:
            found.append(f"装置ファイル {spec.instrument_path} に同じキーが複数 ({', '.join(repeated)})")
    if found:
        raise TopasInputError(
            "TOPAS 経路は 1 バンクのファイルしか読めません (バンクを選べず、データは全バンクを連結・"
            "装置は最後のバンクの値になる): " + " / ".join(found)
            + "。そのバンクだけのファイルにして渡すか、backend='gsasii' で bank を指定してください"
        )


def _check_measured_profile(
    values: "Mapping[str, float]", index: int, *, is_tof: bool
) -> None:
    """実測の装置分解能 (`HistogramSpec.instrument_profile`) を TCHZ で表せるか確かめる。

    :raises TopasInputError: TOF のヒストグラム、または幅の項が 1 つも無い (幅 0 の装置になる)
    """
    from ..errors import TopasInputError

    if is_tof:
        raise TopasInputError(
            f"ヒストグラム {index}: instrument_profile は角度分散 (CW) の分解能で、TOF には当てられ"
            "ません。指定を外してください (TOF の幅は tof_profile 段が合わせます)"
        )
    if not any(values.get(key) for key in ("U", "V", "W", "X", "Y")):
        raise TopasInputError(
            f"ヒストグラム {index}: instrument_profile に U,V,W,X,Y の 0 でない値がありません "
            f"(キー: {sorted(values)})。このまま固定すると装置の幅が 0 になります"
        )
    axial = values.get(AXIAL_PROFILE_KEY)
    if axial is not None and not (math.isfinite(axial) and axial > 0.0):
        raise TopasInputError(
            f"ヒストグラム {index}: instrument_profile の {AXIAL_PROFILE_KEY}={axial!r} は正の長さ "
            "[mm] ではありません"
        )


def histogram_to_topas(
    spec: HistogramSpec,
    *,
    workdir: "str | Path",
    index: int = 0,
    background_coeffs: int = 6,
    seed_profile: bool,
) -> TopasHistogram:
    """`HistogramSpec` を TOPAS 用に変換する (データを ``.xye`` へ落とし装置行を組む)。

    :param workdir: ``.xye`` を書き出す作業ディレクトリ (driver の cwd と同じ)
    :param seed_profile: 装置ファイルの Caglioti 係数を TCHZ の初期値へ換算して渡すか。
        **既定を持たない** (必須) — 既定の所在は `engine.run_topas_rietveld` (True, #221)
        の 1 か所だけにする。ここにも既定を置くと、直接呼んだ経路だけが黙って種付けなしに
        なる。TOF は Caglioti でないので対象外。
    """
    from ..reference.io import load_pattern_with_esd

    work = Path(workdir)
    _check_single_bank(spec)
    instrument = read_instrument(spec.instrument_path)
    # 【σ はファイルのものを使う】: 捨てて √y を書くと、σ ≠ √y のデータ (ビン幅で割った
    #   GSAS 形式の TOF・規格化済みデータ) で GSAS-II と重みが食い違う (#179)。
    x, y, esd = load_pattern_with_esd(spec.data_path, spec.data_format)
    data_name = f"hist{index}.xye"
    write_xye(work / data_name, x, y, esd)

    preamble = list(_emission_lines(instrument, spec.radiation))
    if instrument.is_tof:
        # 【TOF の Lorentz 因子は d⁴】: 固定検出器角なので sinθ は定数に吸収され、残るのが
        #   ``D_spacing^4``。落とすと長 d 側の強度が系統的に足りなくなる (CW 中性子で
        #   Lorentz を落としていたのと同じ病理)。Tutorial の ZrW2O8.inp と同じ式。
        preamble.append("TOF_LAM(0.001)")
        preamble.append("scale_pks = D_spacing^4;")
    if not instrument.is_tof:
        if spec.radiation is Radiation.XRAY_SYNCHROTRON:
            # 【放射光は Lorentz のみ】: 散乱面内でほぼ完全偏光しているので偏光因子は ~1。
            #   ラボ管球用の ``LP_Factor(26.4)`` (グラファイトモノクロメータの偏光項) を
            #   当てると強度の 2θ 依存が系統的に狂う。topas.inc の
            #   ``LP_Factor_Synchrotron_Simple`` はまさに ``Lorentz_Factor`` だけである。
            preamble.append("Lorentz_Factor")
        elif spec.radiation.is_neutron:
            # 【中性子にも Lorentz 因子は要る】: 無いのは**偏光**因子だけ。
            #   1/(sin²θ·cosθ) は 2θ=24° と 158° で 2 桁変わるので、落とすとピーク位置は
            #   合うのに強度の 2θ 依存が系統的にずれ、Rwp が 3 倍近く悪いところで頭打ちになる
            #   (実 garnet 12.3% 対 GSAS 4.33%、実 PbSO4 joint の中性子側 14.4%)。
            #   TOPAS Tutorial (Magnetic Refinement/lamno3.inp) は偏光項が消える
            #   ``LP_Factor(90)`` で同じ式を作っている。
            preamble.append("Lorentz_Factor")
        else:
            # 【偏光は装置ファイルの Polariz. から】 (2026-12-02): 以前は一律 26.4°
            #   (グラファイトモノクロメータ) で、フィルタのみの装置でも GSAS-II と違う強度の
            #   2θ 依存になっていた。同じ装置ファイルは両エンジンで同じ物理にする。
            preamble.append(
                lab_lp_factor_line(instrument, source=Path(spec.instrument_path).name)
            )
    if instrument.is_tof and (spec.fixed_zero_deg is not None or spec.background_peaks):
        from ..errors import TopasInputError

        used = [name for name, value in (("fixed_zero_deg", spec.fixed_zero_deg),
                                         ("background_peaks", spec.background_peaks))
                if value not in (None, ())]
        raise TopasInputError(
            f"ヒストグラム {index}: {' / '.join(used)} は 2θ (CW) の量で、TOF のヒストグラムには"
            "当てられません (TOF のゼロ点は装置ファイルの Zero = t0)。指定を外してください"
        )
    if spec.instrument_profile is not None:
        _check_measured_profile(spec.instrument_profile.values, index, is_tof=instrument.is_tof)
    if not instrument.is_tof and spec.fixed_zero_deg is not None:
        # 【固定ゼロ点は定数で書く】 (#249): prm を宣言しなければ、どの段 (displacement /
        #   freeze_others の解放) も解放しようがない。値は装置ファイルの Zero より優先する。
        preamble.append(f"th2_offset = {float(spec.fixed_zero_deg)!r};")
        preamble.append(f"One_on_X(!oox{index}, 0)")
    elif not instrument.is_tof:
        # 【ZE マクロを使わず箱を自前で張る】: マクロ内蔵の箱 (±100 ステップ) は緩すぎて
        #   ゼロ点が暴走する (ZERO_POINT_LIMIT_DEG 参照)。マクロの実体は th2_offset への
        #   代入だけなので、束縛付きの prm を宣言して同じ式を書く。
        measured_zero = (spec.instrument_profile.values if spec.instrument_profile else {}).get("Zero")
        zero = float(instrument.zero if measured_zero is None else measured_zero)
        #   微分ステップ (``del``) は ``ZE`` マクロの中身をそのまま写す。**``X1`` であって
        #   ``Xo`` ではない** — TOF の ``x_calculation_step`` で使う ``Yobs_dx_at(Xo)`` とは
        #   別物で、こちらはデータ範囲の左端での刻み。topas.inc の ZE が
        #   ``del = .01 Yobs_dx_at(X1);`` と書いているのに合わせる (見た目が揃わないのは
        #   意図的)。
        preamble.append(
            f"prm !ze{index} {zero!r} "
            f"min {zero - ZERO_POINT_LIMIT_DEG!r} max {zero + ZERO_POINT_LIMIT_DEG!r} "
            f"del = .01 Yobs_dx_at(X1);"
        )
        preamble.append(f"th2_offset = ze{index};")
        preamble.append(f"One_on_X(!oox{index}, 0)")
    tof_cal = None
    if instrument.is_tof and instrument.difc:
        tof_cal = {
            "difc": instrument.difc,
            "difa": instrument.difa,
            "difb": instrument.difb,
            "zero": instrument.tof_zero,
        }

    # 【測定範囲は 1 回だけ測る】: 種の修復と結果の検査 (#291) が同じ範囲を使う。
    two_theta_span = None
    if not instrument.is_tof:
        measured = x
        if spec.two_theta_limits is not None:
            low, high = spec.two_theta_limits
            measured = x[(x >= low) & (x <= high)]
        if measured.size:
            two_theta_span = (float(measured.min()), float(measured.max()))

    seed = None
    seed_notes: tuple[str, ...] = ()
    measured = spec.instrument_profile
    if measured is not None:
        # 【実測の分解能は全項を書く】: 値の無い項は 0 (= その広がりは無い)。汎用初期値の
        #   y = 0.03 などを混ぜると、装置分解能ではない幅を固定してしまう。
        seed = {**dict.fromkeys(_TCHZ_KEYS, 0.0), **gsas_cw_profile_to_tchz(measured.values)}
        if two_theta_span is not None:
            seed, note = repair_tchz_seed(seed, two_theta_span)
            if note:
                seed_notes = (f"ヒストグラム {index} の instrument_profile: {note}",)
        axial = measured.values.get(AXIAL_PROFILE_KEY)
        if axial is not None:
            # 【軸発散も装置の値】: 動かすとサイズの広がりを低角の非対称で説明し始める。
            preamble.append(f"Simple_Axial_Model(!axial_h{index}, {float(axial)!r})")
    elif seed_profile and not instrument.is_tof and instrument.profile:
        seed = gsas_cw_profile_to_tchz(instrument.profile) or None
        if seed and two_theta_span is not None:
            seed, note = repair_tchz_seed(seed, two_theta_span)
            if note:
                seed_notes = (f"ヒストグラム {index}: {note}",)

    # 【計算格子は必ず明示する】: TOPAS の既定は
    #   ``x_calculation_step too small or not defined`` で異常終了することがある — 実測で
    #   11BM 放射光 (0.001° 刻み・鋭いピーク) と実 POWGEN TOF の双方が該当した。
    #   ``Yobs_dx_at(Xo)`` のような適応式も、計算ピークがデータ範囲の外へ出た瞬間に同じ
    #   エラーになるので使えない。データの**最小**ビン幅を採る (中央値だと SLOG ビンで
    #   FWHM あたり 1 点しか置けず形状が粗くなる)。
    step = _minimum_step(x)

    return TopasHistogram(
        data_path=data_name,
        preamble=tuple(preamble),
        profile_seed=seed,
        fixed_profile=measured is not None,
        fixed_axial=measured is not None and AXIAL_PROFILE_KEY in measured.values,
        seed_notes=seed_notes,
        two_theta_span=two_theta_span,
        background=Param(0.0, refine=True),
        background_coeffs=background_coeffs,
        two_theta_limits=spec.two_theta_limits,
        excluded_regions=tuple(spec.excluded_regions),
        weight=spec.weight,
        is_neutron=spec.radiation.is_neutron,
        is_tof=spec.radiation.is_tof,
        is_bragg_brentano=spec.geometry is Geometry.BRAGG_BRENTANO,
        calculation_step=step,
        tof_calibration=tof_cal,
        extras=tuple(background_peak_line(peak) for peak in spec.background_peaks),
    )


def background_peak_line(peak: "BackgroundPeak") -> str:
    """固定の背景ピーク 1 本を ``xdd`` 直下の ``PV(area, xo, fwhm, g)`` (``topas.inc``) で書く。

    マクロの実体は ``fit_obj`` = **観測パターンの空間に足す関数**で、Lorentz-偏光因子・相の
    スケール・放射の二重線の畳み込みを受けない (実 tc.exe で積分強度が 25°/60° とも指定値 500 に
    一致することを確認, 2026-10-27)。値はすべて定数なので精密化変数は増えない。``g`` は
    **ガウス**成分の割合 (= 1 − ``lorentzian_fraction``)。
    """
    gauss = 1.0 - peak.lorentzian_fraction
    return f"PV({peak.area!r}, {peak.position!r}, {peak.fwhm!r}, {gauss!r})"


_TCHZ_KEYS = ("u", "v", "w", "z", "x", "y")
_TCHZ_DEFAULTS = {"u": 0.0, "v": 0.0, "w": 0.003, "z": 0.0, "x": 0.0, "y": 0.03}


def tchz_line(
    index: int,
    seed: "Mapping[str, float] | None" = None,
    *,
    refine: bool = False,
    phase_key: str = "",
) -> str:
    """``TCHZ_Peak_Type`` 行 (名前付き 12 引数形) を組む。

    TOPAS の TCHZ は GSAS と同じ Thompson-Cox-Hastings 擬 Voigt
    (ガウス幅² = u·tan²θ + v·tanθ + w + z/cos²θ、ローレンツ幅 = x·tanθ + y/cosθ) で
    U,V,W,Z,X,Y が 1:1 に対応する。名前を付けておくと後段 (`topas.flags`) が ``!`` の
    有無だけで解放/凍結を切り替えられる。

    **この行は ``str`` ブロックの中に置くこと** — xdd 直下だと
    ``Cannot locate pk_type from gen_fit_obj`` で異常終了する (実測)。

    :param seed: 初期値。**キーは TOPAS 側の ``u,v,w,z,x,y``** であり GSAS の U,V,W,X,Y では
        ない (同名でも意味と単位が違う)。換算は `gsas_cw_profile_to_tchz` の責務。
    :param phase_key: パラメータ名に混ぜる相の識別子。**TOPAS のパラメータ名は大域**なので、
        多相で同じ名前を複数の ``str`` ブロックに宣言すると衝突する (エラーか、全相が 1 つの
        ピーク形状を強制的に共有する)。相ごとに別のピーク形状を持てるよう名前を分ける。
    """
    tag = f"{index}{'_' + phase_key if phase_key else ''}"
    parts: list[str] = []
    for topas_key in _TCHZ_KEYS:
        value = (seed or {}).get(topas_key, _TCHZ_DEFAULTS[topas_key])
        name = f"pk{topas_key}{tag}"
        prefix = "" if refine else "!"
        text = repr(float(value))
        if topas_key == "w":
            text = f"{text} {_tchz_w_bounds(tag)}"
        parts.append(f"{prefix}{name}, {text}")
    return f"TCHZ_Peak_Type({', '.join(parts)})"


#: TCHZ マクロが値に付ける移動箱と微分刻み (``topas.inc`` の ``If_Prm_Eqn_Rpt``)。
_TCHZ_BOX_MIN = "Max(-1, Val-.1)"
_TCHZ_BOX_MAX = "Min(2, Val+.1)"
_TCHZ_DEL = "del 1.0e-4"


def _tchz_gaussian_floor(tag: str) -> str:
    """測定範囲 ``[X1, X2]`` (2θ, 度) でガウス幅² ≥ 0 にする ``w`` の下限式 (#291)。

    幅² q(t) = u t² + v t + w + z (1 + t²) (t = tanθ; ``z/cos²θ = z(1+tan²θ)``) は t の
    二次式なので、区間 [a, b] での最小は端点か頂点 t* = -v / 2U (U = u + z > 0 かつ a < t* < b
    のとき) にある。``w ≥ max_t -(U t² + v t) - z`` がその必要十分条件:

    - 端点: ``-(U a² + v a)`` と ``-(U b² + v b)``
    - 頂点: ``v² / 4U`` (= ``-(U t*² + v t*)``)

    頂点の分母は ``Max(U, 1e-12)`` — ``IF`` が両分岐を評価しても U = 0 (既定の種) で 0/0 にしない。

    **名前の直後に ``,`` を置かない** — `topas.flags._toggle_profile_names` は「``(`` か ``,`` の
    直後で ``,`` が続く名前」を宣言と読んで ``!`` を付け外しする。
    """
    big_u = f"(pku{tag} + pkz{tag})"
    v = f"pkv{tag}"
    # 【単項マイナスは比較より弱い】 (実測): ``-v > x`` は ``-(v > x)`` と読まれて常に偽になり、
    #   頂点の分岐が一度も効かなかった (端点でしか幅² ≥ 0 にならない)。``(0 - v)`` と書く。
    #   範囲の向きに依らないよう両端は Min/Max で取る (Python 側の検査は並べ替えて読む)。
    ta, tb = "Tan(Min(X1, X2) Deg .5)", "Tan(Max(X1, X2) Deg .5)"
    fa = f"-({big_u} {ta}^2 + {v} {ta})"
    fb = f"-({big_u} {tb}^2 + {v} {tb})"
    vertex = (
        f"IF And({big_u} > 0, (0 - {v}) > 2 {big_u} {ta}, (0 - {v}) < 2 {big_u} {tb}) "
        f"THEN {v}^2 / (4 Max({big_u}, 1e-12)) ELSE {fa} ENDIF"
    )
    return f"(Max(Max({fa}, {fb}), {vertex}) - pkz{tag})"


def _tchz_w_bounds(tag: str) -> str:
    """``w`` の値に続ける ``min``/``max``/``del`` (#291)。

    **値を複数語にすると TCHZ マクロ自身の箱と刻みが落ちる** (``If_Prm_Eqn_Rpt`` は値が 1 語の
    ときだけ ``min = Max(-1, Val-.1); max = Min(2, Val+.1); del 1.0e-4`` を足す)。そこで同じ
    移動箱と刻みを自分で書き、下限だけを幅² ≥ 0 の式で持ち上げる。上限は下限を下回らないように
    する (出発値が下限より遠いと箱が空になる)。

    固定 (``!pkw…``) のとき TOPAS は値の先頭の語しか使わない (同マクロ) ので、凍結しても害は無い。
    u, v を動かす段でも w が解放されていれば、tc.exe は毎反復この下限へ w を押し上げる
    (実測: 全域で負の出発値 u,v,w = -0.004, 0.002, -0.003 から q ≥ 0 の解へ, Rwp 7.17 → 7.18)。
    """
    floor = _tchz_gaussian_floor(tag)
    return (
        f"min = Max({_TCHZ_BOX_MIN}, {floor}); "
        f"max = Max({_TCHZ_BOX_MAX}, {floor} + .1); {_TCHZ_DEL}"
    )


#: TCHZ の**宣言** = マクロ引数の ``名前, 値`` (``(`` か ``,`` の直後で ``,`` が続く名前)。
#: 下限式 (`_tchz_gaussian_floor`) の中の参照は名前の直後に ``,`` を置かないので当たらない。
#: 解放/凍結 (`toggle_tchz_declarations`) と値の読み取り (`tchz_values`) が**同じ定義**を使う。
_TCHZ_NAME = r"(?<=[(,])(\s*)(!?)(pk([uvwzxy])\w*)(?=\s*,)"
_TCHZ_DECLARATION = re.compile(_TCHZ_NAME + rf"\s*,\s*({_NUMBER})")


def toggle_tchz_declarations(line: str, keys: "Sequence[str]", enable: bool) -> str:
    """TCHZ 行の ``keys`` (``u``,``v``,… ) の宣言だけ ``!`` を付け外しする (式中の参照は触らない)。"""
    def substitute(match: "re.Match[str]") -> str:
        space, _, name, key = match.groups()
        if key not in keys:
            return match.group(0)
        return f"{space}{'' if enable else '!'}{name}"

    return re.sub(_TCHZ_NAME, substitute, line)


def released_tchz_names(peak_type: str) -> "tuple[tuple[str, str], ...]":
    """``TCHZ_Peak_Type`` 行で**解放中の** (パラメータ名, 項 ``u``…``y``)。z は解放しないので含めない。"""
    if "TCHZ_Peak_Type(" not in peak_type:
        return ()
    return tuple(
        (name, key) for _, bang, name, key in re.findall(_TCHZ_NAME, peak_type)
        if not bang and key != "z"
    )


def tchz_values(
    peak_type: str, carried: "Mapping[str, float] | None" = None
) -> "dict[str, float] | None":
    """``TCHZ_Peak_Type`` 行の u,v,w,z,x,y の値 (持ち越し値 `TopasDocument.carried_values` が優先)。

    TCHZ の行でなければ ``None``。
    """
    if "TCHZ_Peak_Type(" not in peak_type:
        return None
    values: dict[str, float] = {}
    for _, _, name, key, number in _TCHZ_DECLARATION.findall(peak_type):
        values[key] = float((carried or {}).get(name, float(number)))
    return values


def tchz_gaussian_width_sq_min(
    u: float, v: float, w: float, z: float, two_theta_range: "tuple[float, float]"
) -> float:
    """2θ の範囲 [度] でのガウス幅² ``u t² + v t + w + z(1+t²)`` (t = tanθ) の最小値 (#291)。

    INP 側の下限式 (`_tchz_gaussian_floor`) と同じ「端点か頂点」の厳密な最小。GSAS 経路の
    物理性検査と**同じ実装** (`autorietveld.validity._gauss_min_over_range`) に z を畳んで渡す
    (``z/cos²θ = z + z tan²θ`` なので u → u+z, w → w+z)。
    """
    from ..autorietveld.validity import _gauss_min_over_range

    low, high = two_theta_range
    return _gauss_min_over_range(u + z, v, w + z, low, high)


#: 幅² の許容: 係数の桁に対する相対値と絶対の床 [度²]。tc.exe の下限式に張り付いた解は真の最小が
#: 0 で、.out の有効数字で丸めた値・下限を評価した時点の u,v と最終値のずれで負の端数が出る。
#: 1e-4 は FWHM² の 0.01% — 分解能関数として区別できない。
_WIDTH_SQ_REL_TOL = 1e-4
_WIDTH_SQ_ABS_TOL = 1e-12


def tchz_width_sq_tolerance(
    u: float, v: float, w: float, z: float, two_theta_range: "tuple[float, float]"
) -> float:
    """幅² を「負」と判定しない許容 (正の数)。種の修復と結果の検査が同じ値を使う。"""
    high_t = math.tan(math.radians(max(two_theta_range) / 2))
    magnitude = abs(u) * high_t**2 + abs(v) * high_t + abs(w) + abs(z) * (1 + high_t**2)
    return max(_WIDTH_SQ_ABS_TOL, _WIDTH_SQ_REL_TOL * magnitude)


def tof_peak_type(
    index: int,
    *,
    difc: float,
    refine: bool = False,
    phase_key: str = "",
    lorentzian: float = 0.1,
    alpha: "float | None" = None,
    beta0: "float | None" = None,
    beta1: "float | None" = None,
    beta_q: "float | None" = None,
) -> str:
    """TOF の ``peak_type`` ブロック (幅と立ち上がり/減衰の宣言を含む複数行)。

    TOPAS の TOF ピーク幅は ``FWHM = f1*d + f2*d^2`` (Tutorial ZrW2O8.inp と同じ形)。
    初期値は :data:`TOF_RELATIVE_RESOLUTION` から置く (GSAS の sig-1/sig-2 とは関数形が
    違い、しかも実測 sig-1 が負なので直接は写せない)。

    **α/β は写せる** (幅と違って関数形が解ける)。``topas.inc`` の実体は
    ``exp_conv_const = lr Constant(t1) / (a0 + a1 / d^wexp)`` で、``exp_conv_const`` の値 m は
    **時定数ではなく 0.001 まで減衰する距離** (``A = exp(ln(0.001)·x/m)``; 時定数 = m/ln1000。
    実 tc.exe で `tests/topas/test_tof_shape_tc.py` が固定)。GSAS の速度定数 (1/µs) は時定数の
    逆数なので ``m = ln(1000)/rate`` (t1 = difC):

    - 減衰 (Tutorial ZrW2O8 と同じ ``+`` 側 = 高 x 側): ``β = β₀ + β₁/d⁴`` →
      ``a0 = difC*β₀/ln1000``, ``a1 = difC*β₁/ln1000``, ``wexp = 4``
    - 立ち上がり (``-`` 側 = 低 x 側): ``α = α₁/d`` → ``a0 = 0``, ``a1 = difC*α₁/ln1000``,
      ``wexp = 1``

    ⚠ #179 以前は ln(1000) を落としていた (= テールが 6.9 倍短かった)。GSAS の ``beta-q``
    (1/d² 項) は 1 本の ``TOF_Exponential`` に載らないので、**非 0 なら黙って落とさず
    `ValueError`** (実 POWGEN は 0)。

    係数が読めない装置ファイルでは**でっち上げず**幅だけを置く。

    :param phase_key: パラメータ名に混ぜる相の識別子。**TOPAS のパラメータ名は大域**なので、
        分けないと全相が 1 つのピーク幅を強制的に共有する。
    :param alpha: GSAS の ``alpha`` (立ち上がりの速度定数 α₁)。
    :param beta0: GSAS の ``beta-0``。
    :param beta1: GSAS の ``beta-1``。
    :param beta_q: GSAS の ``beta-q``。非 0 は写せないので `ValueError`。
    :raises ValueError: ``beta_q`` が非 0 のとき (落とすと減衰テールが黙って変わる)
    """
    tag = f"{index}{'_' + phase_key if phase_key else ''}"
    prefix = "" if refine else "!"
    first = float(difc) * TOF_RELATIVE_RESOLUTION
    lines = [
        f"prm {prefix}tofw1{tag} {first!r} min 0.0001 max = 2 Val + 1;",
        f"prm {prefix}tofw2{tag} 0.0001 min 0.0001 max = 2 Val + 1;",
    ]
    # 【difC が無ければ α/β は出さない】: 係数は difC 倍で時間定数へ写すので、difC=0 だと
    #   ``exp_conv_const = Constant(0)/(0 + 0/d^4)`` = 0 除算になり tc.exe が落ちる。
    #   装置ファイルが壊れているときは**幅だけ**置いて先へ進む (でっち上げない)。
    if beta_q is not None and float(beta_q) != 0.0:
        raise ValueError(
            f"GSAS の beta-q = {beta_q!r} (減衰の 1/d² 項) は TOPAS の TOF_Exponential へ写せません。"
            "落とすと TOF の減衰テールが黙って変わるため止めます (#179)。"
        )
    has_difc = float(difc) > 0.0
    # 速度定数 → 「0.001 まで減衰する距離」の係数 (docstring 参照)。
    to_decay_length = float(difc) / _LN_ONE_THOUSAND
    if has_difc and beta0 is not None and beta1 is not None:
        lines.append(
            f"TOF_Exponential({prefix}tofb0{tag}, "
            f"{round(to_decay_length * float(beta0), 4)!r}, "
            f"{prefix}tofb1{tag}, {round(to_decay_length * float(beta1), 4)!r}, "
            f"4, difc_h{index}, +)"
        )
    if has_difc and alpha is not None:
        lines.append(
            f"TOF_Exponential({prefix}tofa0{tag}, 0.0, "
            f"{prefix}tofa1{tag}, {round(to_decay_length * float(alpha), 4)!r}, "
            f"1, difc_h{index}, -)"
        )
    lines.append(
        f"peak_type pv pv_lor !tofl{tag} {float(lorentzian)!r} "
        f"pv_fwhm = tofw1{tag} D_spacing + tofw2{tag} D_spacing^2;"
    )
    return "\n".join(lines)


def _minimum_step(x: np.ndarray) -> float:
    """観測 x 軸の最小ビン幅 (計算格子の既定)。1 点以下なら 1.0 を返す。"""
    values = np.asarray(x, dtype=float)
    if values.size < 2:
        return 1.0
    widths = np.diff(values)
    positive = widths[widths > 0.0]
    return float(positive.min()) if positive.size else 1.0


def repair_tchz_seed(
    seed: "Mapping[str, float]", two_theta_range: "tuple[float, float]"
) -> "tuple[dict[str, float], str | None]":
    """測定範囲でガウス幅² が負になる種を、幅² ≥ 0 の種へ直す (#291)。``(種, 説明 | None)``。

    種のまま精密化を始めると、TCHZ の ``Abs`` のせいで**負の種が物理的な解と同じだけ当てはまる**。
    すると ``profile`` 段の幅² ≥ 0 の解 (`_tchz_w_bounds`) は出発点よりわずかに悪くなり、段が
    ``worse`` で revert されて負の値が残る (実測: 7.195 対 7.174)。そこで基準そのものを物理側へ置く:

    - **範囲の全域で負**: u, v, w, z の符号を反転する。``Abs`` の下では**同じピーク形**なので
      フィットは変わらない (GSAS の装置ファイルの U,V,W が全部負 = 符号の取り違えと同じ)
    - **範囲の一部で負**: w を最小値ぶん持ち上げる (= INP 側の下限と同じ値)。**全角度で幅が
      広がる** (負の区間だけでなく) — 意図した代償: 折れ曲がった (幅が 0 を通る) 分解能関数は
      どの補正でも元の装置を再現しないので、``profile`` 段で動ける物理側の出発点を優先した。
      GSAS は分散を負の区間だけ 0.001 へ丸めるので、この場合の 2 エンジンの Rwp は一致しない
    - 許容 (`tchz_width_sq_tolerance`) 以内の負は丸めとして直さない (毎フレーム警告しない)
    """
    values = {key: float(seed.get(key, _TCHZ_DEFAULTS[key])) for key in ("u", "v", "w", "z")}
    u, v, w, z = (values[key] for key in ("u", "v", "w", "z"))
    minimum = tchz_gaussian_width_sq_min(u, v, w, z, two_theta_range)
    if minimum >= -tchz_width_sq_tolerance(u, v, w, z, two_theta_range):
        return dict(seed), None
    maximum = -tchz_gaussian_width_sq_min(-u, -v, -w, -z, two_theta_range)
    repaired = dict(seed)
    before = f"u,v,w = {u:.4g}, {v:.4g}, {w:.4g}"
    low, high = sorted(two_theta_range)
    if maximum < 0:
        # 【4 項すべてを書く】: 種に無い項は既定値 (w=0.003 など) で判定したので、反転も既定値ごと
        #   行う — 種にある項だけ反転すると別の形になる。
        repaired.update({key: -value for key, value in values.items()})
        how = "符号を反転しました (TCHZ は幅を Abs で計算するのでピーク形は同じ)"
    else:
        repaired["w"] = w - minimum
        how = f"w を {w - minimum:.4g} へ持ち上げました"
    return repaired, (
        f"装置ファイルから種付けした TCHZ のガウス幅² が 2θ {low:g}–{high:g}° で負です ({before} 度², "
        f"最小 {minimum:.4g})。{how}。装置ファイルの U,V,W を確かめてください"
    )
