"""相集合の完全性の証人 (残差窓) の入力を TOPAS 経路で作る (2026-12-02)。

GSAS 経路は gpx から (2θ, Yobs−Ycalc, σ)・反射リスト・装置プロファイルを読み、
`claims.witness.residual_window_witness` が「反射から離れた窓に残差が立っていないか」を見る。
TOPAS 経路はこれを 1 つも埋めていなかったので ``phase_set_completeness`` が常に
``unevaluated`` で、**出版値 (`publishable_values`) が常に空**だった。

- **段の INP には何も足さない**。``phase_out`` は以降の ``Out(...)`` の書き先を奪う (実測) ので、
  採用状態 (持ち越し済みの文書) を ``iters 0`` で**評価し直す別の INP** にだけ出力を付ける
  (`TopasDocument.witness_dump`)。段の Rwp・母数は構成的に変わらない。
- **再評価が採用状態そのものであることを確かめる**: ダンプから再計算した Rwp が報告値と
  相対 :data:`WITNESS_RWP_TOLERANCE` 以内で一致しなければ (持ち越せていない値がある等) 残差を
  **捨てる** — 別の状態の残差で「欠落相なし」と言わない。
- **幅は TOPAS 自身の式で点ごとに出す** (`residual_fwhm`)。TOPAS の TCHZ はガウス分散に
  ``Abs()`` を掛ける (GSAS は下限で切る) ので、U,V,W へ換算して GSAS の式に通すと幅が変わる。
  ``CS_L``/``Strain_L`` のローレンツ幅も足し、多相は点ごとに最も広い相を採る (除外域を広く取る側)。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

from .inp import (
    WITNESS_FIT_FILE,
    WITNESS_FIT_TAG,
    WITNESS_REFLECTION_TAG,
    TopasDocument,
    witness_reflection_file,
)

__all__ = [
    "WITNESS_RWP_TOLERANCE",
    "WitnessInputs",
    "parse_witness_fit",
    "parse_witness_reflections",
    "tchz_fwhm_deg",
    "witness_inputs_from_files",
]

#: 再評価の Rwp と報告値の許容差 (**相対**)。完全一致にはならない (実測): ``.out`` は精密化値を
#: 有効桁を落として書き (garnet の O1 x = −0.02955)、報告の ``r_wp`` は最後に評価したサイクルの
#: 値なので、印字された状態をそのまま評価すると僅かに違う (T2 garnet: 5.5472 対 5.5567 = 0.17%)。
#: 持ち越せていない値があれば Rwp はこれより大きく動く (同じ garnet の採用状態で実測: 最小の
#: 背景係数 1 つを 0 → +2.2%、Fe/Al 占有率を 0.5 へ → +11%、軸発散を種の値へ → ×2.8)。
WITNESS_RWP_TOLERANCE = 0.01

_TCHZ_CALL = re.compile(r"TCHZ_Peak_Type\((.*)\)")
_TCHZ_KEYS = ("u", "v", "w", "z", "x", "y")


@dataclass(frozen=True)
class WitnessInputs:
    """証人の入力 (`AutoRietveldResult` の同名フィールドへそのまま入れる)。

    ``warning`` が空でなければ入力は作れなかった (各列は空・反射は None) — 理由を結果の
    警告に載せる (黙って ``unevaluated`` にしない)。
    """

    two_theta: tuple[float, ...] = ()
    residual: tuple[float, ...] = ()
    sigma: tuple[float, ...] = ()
    fwhm: tuple[float, ...] = ()
    reflections: "tuple[float, ...] | None" = None
    warning: str = ""


def _tagged_rows(text: str, tag: str) -> list[list[float]]:
    rows: list[list[float]] = []
    for line in text.splitlines():
        fields = line.strip().split("\t")
        if not fields or fields[0] != tag:
            continue  # 後続の Out(...) が同じファイルへ流れてくることがある (印で選ぶ)
        try:
            rows.append([float(v) for v in fields[1:]])
        except ValueError:
            continue
    return rows


def parse_witness_fit(text: str) -> "tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]":
    """``fit`` 印の行を (x, Yobs, Ycalc, σ) の配列で返す (4 列でない行は捨てる)。"""
    rows = [r for r in _tagged_rows(text, WITNESS_FIT_TAG) if len(r) == 4]
    data = np.asarray(rows, dtype=float).reshape(-1, 4)
    return data[:, 0], data[:, 1], data[:, 2], data[:, 3]


def parse_witness_reflections(text: str) -> list[float]:
    """``refl`` 印の行の反射位置 (``Xo``, x 軸の単位 = 2θ°)。"""
    return [r[0] for r in _tagged_rows(text, WITNESS_REFLECTION_TAG) if len(r) == 1]


def weighted_rwp(yobs: np.ndarray, ycalc: np.ndarray, sigma: np.ndarray) -> float:
    """``100·sqrt(Σw(yo−yc)²/Σw·yo²)``、w = 1/σ² (σ ≤ 0 の点は重み 0 — INP の重み式と同じ)。"""
    w = np.where(sigma > 0.0, 1.0 / np.where(sigma > 0.0, sigma, 1.0) ** 2, 0.0)
    denom = float(np.sum(w * yobs**2))
    return 100.0 * math.sqrt(float(np.sum(w * (yobs - ycalc) ** 2)) / denom) if denom > 0 else math.inf


def _tchz_values(line: str, carried: Mapping[str, float]) -> "dict[str, float] | None":
    match = _TCHZ_CALL.search(line)
    if not match:
        return None
    args = [a.strip() for a in match.group(1).split(",")]
    if len(args) != 2 * len(_TCHZ_KEYS):
        return None
    out: dict[str, float] = {}
    for key, name, literal in zip(_TCHZ_KEYS, args[0::2], args[1::2]):
        bare = name.lstrip("!")
        try:
            out[key] = float(carried.get(bare, float(literal)))
        except ValueError:
            return None
    return out


def tchz_fwhm_deg(
    two_theta: np.ndarray,
    tchz: Mapping[str, float],
    *,
    lorentzian_extra: "np.ndarray | float" = 0.0,
) -> np.ndarray:
    """TOPAS ``TCHZ_Peak_Type`` の FWHM (°2θ) を topas.inc の式そのままで計算する。

    ガウス幅 ``sqrt(|u tan²θ + v tanθ + w + z/cos²θ|)``・ローレンツ幅 ``x tanθ + y/cosθ``
    (+ ``lorentzian_extra``: CS_L / Strain_L のローレンツ幅) を TCH の 5 次式で合成する。
    """
    th = np.radians(np.asarray(two_theta, dtype=float) / 2.0)
    tan, cos = np.tan(th), np.cos(th)
    g = np.sqrt(np.abs(tchz["u"] * tan**2 + tchz["v"] * tan + tchz["w"] + tchz["z"] / cos**2))
    lor = tchz["x"] * tan + tchz["y"] / cos + lorentzian_extra
    return (
        g**5 + 2.69269 * g**4 * lor + 2.42843 * g**3 * lor**2 + 4.47163 * g**2 * lor**3
        + 0.07842 * g * lor**4 + lor**5
    ) ** 0.2


def _witness_fwhm(doc: TopasDocument, two_theta: np.ndarray, lam1: float) -> "np.ndarray | None":
    """先頭ヒストグラムの各相の FWHM の点ごとの最大。どの相も TCHZ で無ければ None。"""
    hist = doc.histograms[0]
    carried = doc.carried_values
    th = np.radians(two_theta / 2.0)
    widest: "np.ndarray | None" = None
    for phase in doc.phases:
        terms = hist.phase_terms.get(phase.phase_name)
        if terms is None or not terms.peak_type:
            continue
        tchz = _tchz_values(terms.peak_type, carried)
        if tchz is None:
            return None  # TCHZ でない形状 (TOF 等) の相があれば幅を作らない
        extra = np.zeros_like(two_theta)
        if terms.size_lorentzian is not None:
            p = terms.size_lorentzian
            size_nm = float(carried.get(p.name, p.value) if p.name else p.value)
            if size_nm > 0:
                # topas.inc CS_L: lor_fwhm = 0.1 Rad Lam / (Cos(Th) CS)
                extra = extra + 0.1 * math.degrees(1.0) * lam1 / (np.cos(th) * size_nm)
        if terms.strain_lorentzian is not None:
            p = terms.strain_lorentzian
            strain = float(carried.get(p.name, p.value) if p.name else p.value)
            extra = extra + strain * np.tan(th)  # topas.inc Strain_L: lor_fwhm = e Tan(Th)
        fwhm = tchz_fwhm_deg(two_theta, tchz, lorentzian_extra=extra)
        widest = fwhm if widest is None else np.maximum(widest, fwhm)
    return widest


def witness_inputs_from_files(
    workdir: "str | Path",
    doc: TopasDocument,
    *,
    reported_rwp: float,
    two_theta_limits: "tuple[float, float] | None",
    excluded_regions: Sequence[tuple[float, float]],
    lam1: float,
    lam2: "float | None",
    zero_shift: float = 0.0,
) -> WitnessInputs:
    """再評価 (`witness_dump`) が書いたファイルから証人の入力を組む。

    :param zero_shift: ゼロ点 [°2θ] (``th2_offset``)。**``Xo`` はゼロ点を含まない素の Bragg 角**
        (実測: 精密化した ze を入れても ``Xo`` は λ と d からの 2θ に 1e-4° で一致し、計算
        ピークは ``Xo + ze`` に立つ)。足さないと、ゼロ点の大きい鋭いピークのデータで反射の
        除外域がずれ、合っているピークの裾を「反射から離れた残差」と読む。Kα2 は素の Bragg 角
        から計算してから同じだけずらす。
    """
    from ..autorietveld.claim_variables import kalpha2_positions

    work = Path(workdir)
    fit_path = work / WITNESS_FIT_FILE
    if not fit_path.is_file():
        return WitnessInputs(warning="証人用の再評価が点ごとの出力を書きませんでした")
    x, yobs, ycalc, sigma = parse_witness_fit(fit_path.read_text(encoding="utf-8", errors="replace"))
    if x.size == 0:
        return WitnessInputs(warning="証人用の再評価の点ごとの出力が空です")
    dump_rwp = weighted_rwp(yobs, ycalc, sigma)
    if not (
        math.isfinite(dump_rwp)
        and abs(dump_rwp - reported_rwp) <= WITNESS_RWP_TOLERANCE * abs(reported_rwp)
    ):
        # 【別の状態の残差で判定しない】: 採用状態を再現できていない (持ち越せていない値がある等)。
        return WitnessInputs(
            warning=(
                f"証人用の再評価が採用状態を再現しません (Rwp {dump_rwp:.6g} 対 報告値 "
                f"{reported_rwp:.6g}) — 残差を捨てました (相集合の完全性は未評価のまま)"
            )
        )
    keep = np.ones(x.size, dtype=bool)
    if two_theta_limits is not None:
        keep &= (x >= two_theta_limits[0]) & (x <= two_theta_limits[1])
    sig = np.where(sigma > 0.0, sigma, np.inf)
    for low, high in excluded_regions:
        sig = np.where((x >= low) & (x <= high), np.inf, sig)  # 除外点は重み 0 (GSAS と同じ扱い)

    reflections: list[float] = []
    seen = False
    for k in range(len(doc.phases)):
        path = work / witness_reflection_file(k)
        if path.is_file():
            seen = True
            reflections.extend(parse_witness_reflections(path.read_text(encoding="utf-8", errors="replace")))
    if lam2 is not None and reflections:
        reflections.extend(kalpha2_positions(reflections, lam1, lam2))
    reflections = [p + float(zero_shift) for p in reflections]
    lim = two_theta_limits
    refl = tuple(sorted(
        p for p in reflections if math.isfinite(p) and (lim is None or lim[0] <= p <= lim[1])
    )) if seen else None

    xs = x[keep]
    fwhm = _witness_fwhm(doc, xs, lam1)
    return WitnessInputs(
        two_theta=tuple(map(float, xs)),
        residual=tuple(map(float, (yobs - ycalc)[keep])),
        sigma=tuple(map(float, sig[keep])),
        fwhm=tuple(map(float, fwhm)) if fwhm is not None else (),
        reflections=refl,
        warning="" if seen else "証人用の再評価が反射位置を書きませんでした",
    )
