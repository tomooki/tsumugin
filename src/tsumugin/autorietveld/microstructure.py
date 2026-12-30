"""結晶子サイズ/微小歪みを**そのまま物理量と読めない**ときの警告 (GSAS 経路, stdlib-only)。

GSAS-II の Lorentzian 幅は、装置の X,Y と試料の Size/Mustrain が**同じ関数**で足し合わさる:

- 角度分散: ``X/cosθ + Y·tanθ`` に Size 由来の ``∝ 1/cosθ`` と Mustrain 由来の ``∝ tanθ``
- TOF: ``X·d + Y·d²`` に Mustrain 由来の ``∝ d`` と Size 由来の ``∝ d²`` (**組が入れ替わる**)

同時に解くと和しか決まらない。実データの相関係数は |ρ| = 1.0000 で、しかも **esd は膨らまない** —
GSAS は特異な組を擬似逆行列で解くため、値も esd も決まったように見える (測定と、既定レシピを
変えずに警告を選んだ理由は `docs/benchmark/gsas-width-degeneracy/README.md`)。

TOPAS 側の対応物は `topas.finalize.size_strain_warnings`。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

__all__ = ["DEFAULT_MUSTRAIN", "DEFAULT_SIZE_UM", "WidthHistogram", "microstructure_warnings"]

#: GSAS が保存時にサイズを丸める範囲 [µm] (``GSASIIstrIO.SetHistogramPhaseData``)
_SIZE_RANGE_UM = (0.001, 10.0)
#: 一度も解いていない相の HAP 初期値。測定値ではなく、この幅が固定で足されている
DEFAULT_SIZE_UM = 1.0
DEFAULT_MUSTRAIN = 1000.0

_CW_PAIRS = (("X", "Size"), ("Y", "Mustrain"))
_TOF_PAIRS = (("Y", "Size"), ("X", "Mustrain"))
_WIDTH_KEYS = frozenset(
    ("U", "V", "W", "X", "Y", "Z", "sig-0", "sig-1", "sig-2", "sig-q",
     "alpha", "beta-0", "beta-1", "beta-q")
)


@dataclass(frozen=True)
class WidthHistogram:
    """ヒストグラム 1 つの列挙位置・GSAS の id・幅の扱い。"""

    index: int
    hid: int
    is_tof: bool = False
    #: ``HistogramSpec.instrument_profile`` (実測の装置分解能) を与えて幅を固定したか
    fixed_profile: bool = False


def microstructure_warnings(
    values: Mapping[str, float],
    phases: Sequence[tuple[int, str]],
    histograms: Sequence[WidthHistogram],
) -> tuple[str, ...]:
    """解いた変数の値から警告を作る (ヒストグラムごと・種類ごとに 1 行)。

    :param values: 解いた GSAS 変数名 → **丸める前の**値 (例 ``"0:0:Size;i"``, ``":0:X"``)
    :param phases: (GSAS の相 id, 相名)
    :param histograms: 各ヒストグラムの情報
    """
    out: list[str] = []
    for hist in histograms:
        where = f"ヒストグラム {hist.index}"
        solved = {
            (name, item): {
                key: value for key, value in values.items()
                if key.startswith(f"{pid}:{hist.hid}:{item};")
            }
            for pid, name in phases
            for item in ("Size", "Mustrain")
        }
        for instrument, item in _TOF_PAIRS if hist.is_tof else _CW_PAIRS:
            names = [n for _, n in phases if solved[n, item]]
            if names and f":{hist.hid}:{instrument}" in values:
                out.append(
                    f"{where}: 装置の {instrument} と {item} ({', '.join(names)}) は同じ角度依存なのに"
                    "同時に解きました。和しか決まりません — 個々の値は引用できません "
                    "(esd は小さく出ますが、決まった証拠ではありません)"
                )
        names = [n for _, n in phases if solved[n, "Size"] or solved[n, "Mustrain"]]
        if names and not hist.fixed_profile:
            fitted = any(f":{hist.hid}:{key}" in values for key in _WIDTH_KEYS)
            out.append(
                f"{where}: 装置分解能 (instrument_profile) を与えずにサイズ/歪み ({', '.join(names)}) を"
                "解きました。" + (
                    "装置の幅も同じデータに合わせたので、結晶子サイズ・微小歪みとして引用できません"
                    if fitted else
                    "装置ファイルの幅が標準試料で測ったものでなければ、結晶子サイズ・微小歪みとして引用できません"
                )
            )
        low, high = _SIZE_RANGE_UM
        names = [
            n for _, n in phases
            if any(not (low < v < high) for k, v in solved[n, "Size"].items()
                   if k.endswith((";i", ";a")))
        ]
        if names:
            out.append(
                f"{where}: 結晶子サイズ ({', '.join(names)}) は感度の外です。hap_size の "
                f"{low:g} / {high:g} µm は GSAS が範囲へ丸めた値で、測定値ではありません "
                "(0.001 でも「1 nm の結晶子」とは読めません)"
            )
        names = [
            n for _, n in phases
            if any(not (v > 0 and math.isfinite(v)) for k, v in solved[n, "Mustrain"].items()
                   if k.endswith((";i", ";a")))
        ]
        if names:
            out.append(
                f"{where}: 微小歪みが 0 以下です ({', '.join(names)})。装置の幅を引きすぎた分を"
                "打ち消しているだけで、歪みとして読めません"
            )
    return tuple(out)

