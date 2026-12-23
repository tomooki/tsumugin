"""フィット範囲を狭めて始める段 (``restrict_d_min``) の 2θ 上限を決める — 純関数。

高角は反射が密で、出発格子が 1〜3% ずれているだけで計算ピークが隣の観測ピークに重なり、最小二乗が
その誤った対応のまま止まる。**低角だけで格子と形を合わせてから全域へ広げる** (TopasAId の Rietveld
規則 R13/R14/R83)。実測: 出発格子を +2〜3% ずらした PbSO4 は全域から始めると Rwp 60〜64% で止まり、
狭い範囲から始めると 8.55% (真の格子) に届く。良い出発点では結果は変わらない。

範囲は Å で書く (Cu Kα の 2θ 70° ≈ 1.34 Å) — 波長の違う装置に同じ段列を使えるように。
"""

from __future__ import annotations

import math
from typing import Sequence

from ..autorietveld.model import HistogramSpec
from .inp import TopasDocument

__all__ = ["DEFAULT_RESTRICT_D_MIN", "MIN_LINES", "count_lines", "restricted_limits"]

#: 既定レシピが使う下限の d [Å]。
DEFAULT_RESTRICT_D_MIN = 1.343

#: 狭めた範囲に残すべき独立な d の数 (消滅則は数えない)。小さい胞では反射が数本になり、
#: 背景・幅・格子・ADP を決められないので狭めない。
MIN_LINES = 20


def count_lines(cell: "Sequence[float]", d_min: float, *, enough: int = MIN_LINES) -> int:
    """``d ≥ d_min`` の異なる d の数 (``enough`` に達したら数えるのを止める)。

    :param cell: a, b, c [Å], α, β, γ [°]
    """
    a, b, c = (float(v) for v in cell[:3])
    ca, cb, cg = (math.cos(math.radians(float(v))) for v in cell[3:6])
    volume_sq = 1.0 - ca * ca - cb * cb - cg * cg + 2.0 * ca * cb * cg
    if min(a, b, c) <= 0.0 or volume_sq <= 0.0:
        return 0
    g11, g22, g33 = (1.0 - ca * ca) / a**2, (1.0 - cb * cb) / b**2, (1.0 - cg * cg) / c**2
    g12, g13, g23 = (ca * cb - cg) / (a * b), (ca * cg - cb) / (a * c), (cb * cg - ca) / (b * c)
    top = (1.0 + 1e-9) / d_min**2
    seen: set[int] = set()
    hmax, kmax, lmax = (int(edge / d_min) for edge in (a, b, c))
    for h in range(hmax + 1):
        for k in range(-kmax, kmax + 1):
            for l_ in range(-lmax, lmax + 1):
                q = (
                    h * h * g11 + k * k * g22 + l_ * l_ * g33
                    + 2.0 * (h * k * g12 + h * l_ * g13 + k * l_ * g23)
                ) / volume_sq
                if 1e-12 < q <= top:
                    seen.add(round(q * 1e6))
                    if len(seen) >= enough:
                        return len(seen)
    return len(seen)


def restricted_limits(
    doc: TopasDocument,
    specs: "Sequence[HistogramSpec]",
    wavelengths: "Sequence[float | None]",
    cells: "Sequence[Sequence[float]]",
    d_min: float,
) -> "dict[int, tuple[float, float]]":
    """``{ヒストグラム番号: 狭めた (下限, 上限) [°2θ]}``。狭める意味が無いものは載せない。

    載せないもの: TOF・波長が無い・上限がもともと測定範囲の外・残る反射が `MIN_LINES` 本未満
    (どの相でも。1 相でも足りていれば、その相が格子とゼロ点を決める)。
    """
    if not any(count_lines(cell, d_min) >= MIN_LINES for cell in cells):
        return {}
    limits: dict[int, tuple[float, float]] = {}
    for index, (hist, spec) in enumerate(zip(doc.histograms, specs)):
        wavelength = wavelengths[index]
        if hist.is_tof or wavelength is None or hist.two_theta_span is None:
            continue
        sine = wavelength / (2.0 * d_min)
        if sine >= 1.0:
            continue
        top = 2.0 * math.degrees(math.asin(sine))
        low, high = hist.two_theta_span
        if low < top < high:
            start = spec.two_theta_limits[0] if spec.two_theta_limits is not None else low
            limits[index] = (float(start), top)
    return limits
