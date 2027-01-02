"""精密化後の座標で、原子どうしが近すぎないかを見る (#198) — 純 numpy・バックエンド非依存。

座標を解放した段は、O を Si から 0.6 Å の所へ動かして Rwp を少しだけ下げることがある。X 線は軽元素の
座標を弱くしか決めないので珍しくない。

**``validity.passed`` には入れず、警告だけを出す。** 妥当性ゲートは M9/M10 (逐次・アンカー) の受理判定が
使うので、化学の検査には依存させない (`validity.check_validity` の docstring)。値を出版してよいかは
`claims.chemistry.crystal_chemistry` が決める。ここは「どんな化学でもあり得ない近さ」だけを、解析の出力
そのもの (pymatgen が無くても、① から使っても) に残す。そのため閾値は緩い。
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import NamedTuple

import numpy as np

__all__ = ["COVALENT_RADII", "SHORT_CONTACT_RATIO", "SiteAtom", "short_contact_warnings"]

#: 共有結合半径 [Å] (Cordero et al., Dalton Trans. 2008, 2832)。スピン状態で 2 値ある Mn/Fe/Co は小さい方。
_RADII_TEXT = """
H .31 He .28 Li 1.28 Be .96 B .84 C .76 N .71 O .66 F .57 Ne .58 Na 1.66 Mg 1.41 Al 1.21 Si 1.11 P 1.07
S 1.05 Cl 1.02 Ar 1.06 K 2.03 Ca 1.76 Sc 1.70 Ti 1.60 V 1.53 Cr 1.39 Mn 1.39 Fe 1.32 Co 1.26 Ni 1.24
Cu 1.32 Zn 1.22 Ga 1.22 Ge 1.20 As 1.19 Se 1.20 Br 1.20 Kr 1.16 Rb 2.20 Sr 1.95 Y 1.90 Zr 1.75 Nb 1.64
Mo 1.54 Tc 1.47 Ru 1.46 Rh 1.42 Pd 1.39 Ag 1.45 Cd 1.44 In 1.42 Sn 1.39 Sb 1.39 Te 1.38 I 1.39 Xe 1.40
Cs 2.44 Ba 2.15 La 2.07 Ce 2.04 Pr 2.03 Nd 2.01 Pm 1.99 Sm 1.98 Eu 1.98 Gd 1.96 Tb 1.94 Dy 1.92 Ho 1.92
Er 1.89 Tm 1.90 Yb 1.87 Lu 1.87 Hf 1.75 Ta 1.70 W 1.62 Re 1.51 Os 1.44 Ir 1.41 Pt 1.36 Au 1.36 Hg 1.32
Tl 1.45 Pb 1.46 Bi 1.48 Po 1.40 At 1.50 Rn 1.50 Fr 2.60 Ra 2.21 Ac 2.15 Th 2.06 Pa 2.00 U 1.96 Np 1.90
Pu 1.87 Am 1.80 Cm 1.69
"""
_TOKENS = _RADII_TEXT.split()
COVALENT_RADII: dict[str, float] = dict(zip(_TOKENS[::2], map(float, _TOKENS[1::2])))

#: 共有結合半径の和に対する比がこれ未満なら報告する。実在する最短の結合はこれより長い
#: (ウラニル U=O 0.67・V=O 0.72・C≡N 0.78)。
SHORT_CONTACT_RATIO = 0.6

#: 同じ原子の像どうしがこれより近ければ、特殊位置に乗った 1 つの原子とみなす [Å]。
_SAME_ATOM = 0.05
#: 2 つのサイトの占有率の和がこれ以下なら、同時には居ない (混合占有・分割サイト)。
_EXCLUSIVE_OCCUPANCY = 1.05
#: 警告に書く対の数。
_MAX_LISTED = 5


class SiteAtom(NamedTuple):
    """非対称単位の原子 1 つ (``element`` は CIF/GSAS/TOPAS の元素記号。価数が付いていてもよい)。"""

    label: str
    element: str
    coords: tuple[float, float, float]
    occupancy: float


def _radius(symbol: str) -> float | None:
    found = re.match(r"[A-Za-z]{1,2}", symbol.strip())
    if found is None:
        return None
    text = found[0].capitalize()
    if text == "D":
        text = "H"
    return COVALENT_RADII.get(text) or COVALENT_RADII.get(text[:1] if len(text) == 2 else "")


def _metric(cell: Sequence[float]) -> "np.ndarray | None":
    """格子の計量テンソル。有限でない・体積が正でない格子は ``None``。"""
    values = [float(v) for v in cell[:6]]
    if len(values) < 6 or not all(math.isfinite(v) for v in values):
        return None
    a, b, c = values[:3]
    if min(a, b, c) <= 0 or not all(0.0 < v < 180.0 for v in values[3:]):
        return None
    ca, cb, cg = (math.cos(math.radians(v)) for v in values[3:])
    metric = np.array(
        [[a * a, a * b * cg, a * c * cb], [a * b * cg, b * b, b * c * ca],
         [a * c * cb, b * c * ca, c * c]]
    )
    return metric if np.linalg.det(metric) > 0 else None


def short_contact_warnings(
    phase: str,
    atoms: Sequence[SiteAtom],
    symops: "Sequence[tuple[np.ndarray, np.ndarray]]",
    cell: Sequence[float],
) -> tuple[str, ...]:
    """近すぎる原子の対を 1 相につき 1 つの警告にまとめて返す (無ければ空)。

    :param phase: 相名
    :param atoms: 非対称単位の原子 (**精密化後の座標と占有率**)
    :param symops: 一般位置の対称操作 ``(R, t)`` の全部 (格子心・反転を含む)
    :param cell: 精密化後の格子 (a, b, c, α, β, γ)
    :returns: 近すぎる対の警告と、検査できなかったものの警告。**検査できないことも黙らない**
    """
    present = [at for at in atoms if not at.occupancy <= 0.0]
    if not present:
        return ()
    metric = _metric(cell)
    coords = np.array([at.coords for at in present], dtype=float)
    occupancy = np.array([at.occupancy for at in present], dtype=float)
    if metric is None or not (np.isfinite(coords).all() and np.isfinite(occupancy).all()):
        return (f"相 {phase!r}: 格子か座標が有限でない・成り立たないため、原子間距離を検査できません",)
    warnings: list[str] = []
    radii = [_radius(at.element) for at in present]
    unknown = [f"{at.label} ({at.element})" for at, r in zip(present, radii) if r is None]
    if unknown:
        warnings.append(
            f"相 {phase!r}: 元素が分からない原子の距離は検査していません: {', '.join(unknown[:_MAX_LISTED])}"
            + (f" ほか {len(unknown) - _MAX_LISTED} 個" if len(unknown) > _MAX_LISTED else "")
        )
    radius = np.array([math.nan if r is None else r for r in radii])

    rotations = np.array([np.asarray(r, dtype=float) for r, _ in symops])
    translations = np.array([np.asarray(t, dtype=float) for _, t in symops])
    shifts = np.array(np.meshgrid(*[(-1, 0, 1)] * 3, indexing="ij"), dtype=float).reshape(3, -1).T
    worst: dict[tuple[int, int], float] = {}
    for j in range(len(present)):
        images = rotations @ coords[j] + translations
        for i in range(j + 1):
            limit = SHORT_CONTACT_RATIO * (radius[i] + radius[j])
            if math.isnan(limit):
                continue
            if occupancy[i] + occupancy[j] <= _EXCLUSIVE_OCCUPANCY:
                continue  # 同時には居ない (混合占有・分割サイト)
            delta = images - coords[i]
            delta = ((delta - np.round(delta))[:, None, :] + shifts[None, :, :]).reshape(-1, 3)
            distance = np.sqrt(np.einsum("ij,jk,ik->i", delta, metric, delta).clip(min=0.0))
            if i == j:
                distance = distance[distance > _SAME_ATOM]
            if distance.size and float(distance.min()) < limit:
                worst[(i, j)] = float(distance.min())
    if worst:
        ranked = sorted(worst.items(), key=lambda kv: kv[1] / (radius[kv[0][0]] + radius[kv[0][1]]))
        listed = ", ".join(
            f"{present[i].label}–{present[j].label} {d:.3f} Å"
            f" (共有結合半径の和 {radius[i] + radius[j]:.2f} Å)"
            for (i, j), d in ranked[:_MAX_LISTED]
        )
        more = f" ほか {len(ranked) - _MAX_LISTED} 対" if len(ranked) > _MAX_LISTED else ""
        warnings.append(
            f"相 {phase!r}: 原子どうしが近すぎます — {listed}{more}。座標が物理的でない所へ動いています。"
            "Rwp が良くても、この相の座標・Uiso・占有率を結果として報告しない "
            "(この検査は validity.passed には入りません)"
        )
    return tuple(warnings)
