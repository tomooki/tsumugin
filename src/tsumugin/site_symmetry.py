"""サイト対称による特殊位置の扱い — バックエンド非依存 (純 numpy)。

CIF の対称操作から**サイト対称群**を作り、許される変位方向を線形代数で求める:

1. サイト対称群 ``G = {(R, t) : R·p + t ≡ p (mod 1)}``
2. 許される変位は ``G`` の全 ``R`` で不変なベクトル。射影子 ``P = (1/|G|)·Σ R`` の像が
   その部分空間になる。
3. 軸 ``e_i`` を**独立に**解放してよいのは ``P`` が第 i 行・列で対角 (``P[i,i]≈1`` かつ
   非対角が ``0``) のときだけ。三方晶の ``(x, -x, z)`` のように軸が**結束**している場合は
   独立には動かせない。結束した部分空間が 1 次元なら「主軸 1 変数 + 従属軸 = 係数·主軸 + 定数」
   で書ける (:func:`site_coord_classes` の ``ties``, #250)。2 次元以上は書けないので
   ``unresolved`` として呼び出し側に返す (黙って固定しない)。

例: Pnma の Pb (0.188, 1/4, 0.167) は ``x, -y+1/2, z`` で不変 → ``P = diag(1, 0, 1)`` →
x と z のみ解放、y は 1/4 に固定。

元は TOPAS 経路 (`topas.symmetry`) にあったが、GSAS 経路も同じ射影を要する
(:func:`snap_to_special_position` の「なぜ必要か」) ので、どちらのバックエンドも import
しないここへ移した。`topas.symmetry` は同じ実体を再エクスポートする。
"""

from __future__ import annotations

import re
from fractions import Fraction
from typing import NamedTuple, Sequence

import numpy as np

__all__ = [
    "CoordTie",
    "SiteCoordClasses",
    "fixed_coord_axes",
    "free_coord_axes",
    "is_cubic_symmetry",
    "orbit_size",
    "parse_symop",
    "site_coord_axes",
    "site_coord_classes",
    "site_symmetry_projector",
    "site_symmetry_residual",
    "snap_to_special_position",
]

_AXES = ("x", "y", "z")
_TERM = re.compile(r"([+-]?)\s*(\d+/\d+|\d*\.?\d+)?\s*\*?\s*([xyz])?")


def parse_symop(text: str) -> "tuple[np.ndarray, np.ndarray]":
    """``"1/2-x,1/2+y,z"`` → (回転行列 R, 並進 t)。

    CIF / TOPAS の ``.sg`` 双方の書き方 (``-x+1/2`` と ``1/2-x``) を扱う。
    """
    rotation = np.zeros((3, 3), dtype=float)
    translation = np.zeros(3, dtype=float)
    parts = [p.strip() for p in text.replace(" ", "").split(",")]
    if len(parts) != 3:
        raise ValueError(f"対称操作の成分が 3 つではありません: {text!r}")
    for row, component in enumerate(parts):
        for sign, number, axis in _TERM.findall(component):
            if not number and not axis:
                continue
            factor = -1.0 if sign == "-" else 1.0
            magnitude = float(Fraction(number)) if number else 1.0
            if axis:
                rotation[row, _AXES.index(axis)] += factor * magnitude
            else:
                translation[row] += factor * magnitude
    return rotation, translation


def is_cubic_symmetry(symops: "Sequence[str]") -> "bool | None":
    """対称操作の並びが立方晶の群 (Laue 群 m-3 / m-3m) か。判定できなければ ``None``。

    回転部 (反転を掛けて真性回転にしたもの) に次の 2 つが**両方**あれば立方晶:

    1. 体対角方向の 3 回軸 — 座標の巡回置換 (``z,x,y`` 型; 符号は問わない)
    2. 座標軸方向の 2 回軸 — ``diag(1,-1,-1)`` など (4 回軸・-4 があっても群なので 2 乗が含まれる)

    2. を課すのは、**菱面体晶の菱面体軸設定** (R-3m の rhombohedral axes) も ``z,x,y`` を持つが
    立方晶ではないため。空間群の記号ではなく操作で決めるのは、記号の文字列解析 (``P2_13``・
    ``Ia-3d``・原点選択の ``:2`` …) が誤判定で正しい入力を拒否しうるため (#287)。

    読めない操作は飛ばす。1 つも読めなければ ``None`` (呼び手は判定しない)。
    """
    rotations = []
    for op in symops:
        try:
            rotation, _ = parse_symop(op)
        except ValueError:
            continue
        rounded = np.rint(rotation)
        if not np.allclose(rotation, rounded, atol=1e-6) or not np.any(rounded):
            continue  # 整数でない・零行列 (読み違いの行) は回転として扱わない
        det = round(float(np.linalg.det(rounded)))
        if det not in (1, -1):
            continue
        rotations.append(rounded * det)  # 反転を掛けて真性回転に揃える (Laue 群で見る)
    if not rotations:
        return None
    three_fold = any(
        np.array_equal(np.abs(r), np.roll(np.eye(3), shift, axis=1))
        for r in rotations for shift in (1, 2)
    )
    two_fold = any(
        np.array_equal(r, np.diag(signs))
        for r in rotations for signs in ((1, -1, -1), (-1, 1, -1), (-1, -1, 1))
    )
    return three_fold and two_fold


def orbit_size(symops: "Sequence[str]", point: "Sequence[float]", tol: float = 1e-4) -> int:
    """点の軌道の大きさ = 単位胞内の等価位置の数 (サイトの多重度)。

    全対称操作 (centering を含む一般位置の並び) で点を写し、格子並進を法として**異なる像**を数える。
    特殊位置では像が重なるので一般位置より小さくなる。読めない操作は飛ばす (`_site_symmetry_images`
    と同じ)。操作が 1 つも読めなければ 1 (恒等だけ)。
    """
    p = np.asarray(point, dtype=float)
    images: list[np.ndarray] = []
    for text in symops:
        try:
            rotation, translation = parse_symop(text)
        except ValueError:
            continue
        image = rotation @ p + translation
        image = image - np.floor(image)
        if not any(
            np.all(np.abs((image - seen) - np.round(image - seen)) < tol) for seen in images
        ):
            images.append(image)
    return max(len(images), 1)


def _site_symmetry_images(
    symops: "tuple[str, ...]",
    point: np.ndarray,
    tol: float,
    coord_error: "tuple[float, float, float] | None" = None,
) -> "list[tuple[np.ndarray, np.ndarray]]":
    """サイト対称群 ``G = {(R, t) : R·p + t ≡ p (mod 1)}`` の (R, 像) を集める。

    像は**格子並進を解いて** ``p`` の最近接になるよう戻す (``mod 1`` の折り返しをそのまま
    平均すると 0 と 1 が混ざって重心がずれるため)。

    ``coord_error`` (各軸の座標の丸め誤差の上限) を渡すと、成分 i の許容差を
    ``max(tol, Σ_j |(R − I)_ij|·coord_error_j)`` に広げる — 書かれた桁数では特殊位置と
    区別できない点を、区別できないとおりに扱う (:func:`snap_to_special_position`)。
    """
    found: list[tuple[np.ndarray, np.ndarray]] = []
    error = None if coord_error is None else np.asarray(coord_error, dtype=float)
    for text in symops:
        try:
            rotation, translation = parse_symop(text)
        except ValueError:
            continue
        image = rotation @ point + translation
        delta = image - point
        if error is None:
            limit: "float | np.ndarray" = tol
        else:
            # 境界 (ちょうど丸め誤差ぶん) は特殊位置側に含める — 浮動小数の誤差で落とさない。
            limit = np.maximum(tol, np.abs(rotation - np.eye(3)) @ error * (1.0 + 1e-9))
        if np.all(np.abs(delta - np.round(delta)) < limit):
            found.append((rotation, image - np.round(delta)))
    return found


def site_symmetry_projector(
    symops: "tuple[str, ...]",
    position: "tuple[float, float, float]",
    *,
    tol: float = 1e-4,
    coord_error: "tuple[float, float, float] | None" = None,
) -> np.ndarray:
    """サイト対称群の射影子 ``P = (1/|G|)·Σ R`` を返す。

    許される変位方向はこの ``P`` の像である (``P·v = v`` なら全 ``R`` で不変)。
    ``coord_error`` は :func:`snap_to_special_position` と同じ意味 (同じサイト対称群を引く)。
    """
    point = np.asarray(position, dtype=float)
    matrices = [
        rotation for rotation, _ in _site_symmetry_images(symops, point, tol, coord_error)
    ]
    if not matrices:
        return np.eye(3)
    return np.mean(np.stack(matrices, axis=0), axis=0)


def snap_to_special_position(
    symops: "tuple[str, ...]",
    position: "tuple[float, float, float]",
    *,
    tol: float = 1e-4,
    coord_error: "tuple[float, float, float] | None" = None,
) -> "tuple[float, float, float]":
    """座標をサイト対称群の**不変部分空間へ射影**する (機械精度で特殊位置に載せる)。

    厳密な特殊位置は ``(R − I)·p = −t`` を全操作について満たす点なので、これを**最小ノルム
    最小二乗**で解いて元の座標からの変位が最小になる解を採る。``0.333333`` →
    ``0.3333333333333333``。有理数の当てずっぽう (「1/3 に近いから 1/3」) ではなく対称操作
    そのものから導くため、``(x, 2x, 1/4)`` のような**軸が結束した拘束**もそのまま正しく扱える。

    軌道の重心 (=不動点) を採る手もあるが、それは対称操作の集合が**群として閉じている**ことを
    前提にする。最小二乗ならその前提を要らない — CIF が一般位置を一部しか列挙していなくても
    生成される群の不動点へ落ちる。

    なぜ必要か: どちらのバックエンドも多重度を**座標の一致**で決め、外れると特殊位置が一般位置へ
    化けて**単位胞に存在しない原子が増えたまま完走する** (Rwp は良いまま)。

    - TOPAS の許容差は約 1e-8 (`topas.symmetry.SITE_MERGE_TOLERANCE`)。CIF の 5-8 桁では
      1/3 が届かない。
    - GSAS-II の ``GSASIIspc.SytSym`` も同じ種類の判定で、**4 桁の 1/3 を取りこぼす**
      (2026-10-15 実測: P6₃mc の ``(0.3333, 0.6667, 0)`` が ``('m(110)', 6)``、
      ``0.33333`` なら ``('3m(100)', 2)``)。合成 ZnO で Rwp 6.37% のまま、対称で固定される
      軸の esd が 0.7・4.5、正しい構造の GII が ~0.5、組成が 3 倍になった。以前この docstring は
      「GSAS-II は特殊位置を拘束として扱うので問題にならない」と書いていたが、**誤り**である。

    ``coord_error`` は各軸の座標の丸め誤差の上限 (4 桁なら ``0.5e-4``)。渡すと、操作ごとの
    許容差を「その桁数では特殊位置と区別できない」範囲まで広げる (:func:`_site_symmetry_images`)。
    4 桁の 1/3 は既定の ``tol=1e-4`` ちょうどの境界に落ち (``-y, x-y`` の像のずれが
    ``1.0e-4``)、拾えるかは浮動小数の丸め次第、3 桁 (``0.667``) は既定では拾えない。
    渡さなければ従来どおり ``tol`` だけで判定する。

    自由軸 (:func:`free_coord_axes` が返す軸) は射影で動かない — 変位が ``range(Aᵀ)`` =
    ``null(A)`` (許される変位方向) の直交補空間に入るという最小ノルム解の性質による。どちらも
    **同じサイト対称群**から出るので、基準がずれて矛盾することはない。対称操作が無い /
    サイト対称群が単位元だけのときは座標をそのまま返す。
    """
    if not symops:
        return position
    point = np.asarray(position, dtype=float)
    images = _site_symmetry_images(symops, point, tol, coord_error)
    if len(images) <= 1:
        return position
    # A·δ = r₀ (r₀ = 各操作の残差) を最小ノルム最小二乗で解く。
    matrix = np.concatenate([rotation - np.eye(3) for rotation, _ in images], axis=0)
    residual = np.concatenate([point - image for _, image in images], axis=0)
    shift, *_ = np.linalg.lstsq(matrix, residual, rcond=None)
    snapped = point + shift
    return (float(snapped[0]), float(snapped[1]), float(snapped[2]))


def free_coord_axes(
    symops: "tuple[str, ...]",
    position: "tuple[float, float, float]",
    *,
    tol: float = 1e-4,
) -> tuple[str, ...]:
    """独立に解放してよい座標軸 (``"x"``/``"y"``/``"z"``) を返す。

    対称操作が与えられない場合は **空タプル** を返す — 「判定できないので触らない」。
    誤って解放すると Rwp が下がりながら構造が壊れる (対称性の破れは Rwp に現れにくい) ため、
    分からないときは動かさないのが安全側である。
    """
    return site_coord_axes(symops, position, tol=tol)[0]


def fixed_coord_axes(
    symops: "tuple[str, ...]",
    position: "tuple[float, float, float]",
    *,
    tol: float = 1e-4,
) -> tuple[str, ...]:
    """サイト対称で**値が厳密に固定される**座標軸を返す (GSAS の ``GetCSxinel`` の ``0``)。

    許される変位はすべて ``P`` の像 ``P·w`` なので、その第 i 成分が常に 0 になる
    (= ``P`` の第 i 行が 0) とき、かつそのときだけ軸 i の値は動けない。
    :func:`free_coord_axes` の補集合**ではない** — 三方晶の ``(x, x, 0)`` の x/y のように
    他軸と結束した軸は独立に解放できないだけで動く。固定と名乗ると座標 esd が ``0.0``
    (「厳密にこの値」) を主張してしまう。

    対称操作が無ければ空 — 判定できないものを固定とは言わない。
    """
    return site_coord_axes(symops, position, tol=tol)[1]


def site_coord_axes(
    symops: "tuple[str, ...]",
    position: "tuple[float, float, float]",
    *,
    tol: float = 1e-4,
    coord_error: "tuple[float, float, float] | None" = None,
) -> "tuple[tuple[str, ...], tuple[str, ...]]":
    """``(自由軸, 固定軸)`` を **1 回の射影子計算**で返す (:func:`free_coord_axes` /
    :func:`fixed_coord_axes` の本体)。

    射影子は全対称操作をパースして作るので安くない (192 操作 × 20 原子で 1 相 ~70 ms)。
    `backends.topas` は simulate/refine のたびに相を組み直すので、サイトごとに 2 回作らない。

    ``coord_error`` を :func:`snap_to_special_position` に渡したなら**同じ値をここにも渡す** —
    射影だけ桁数を見ると、(1/3, 2/3, z) へ載せた原子を既定の 1e-4 で m サイトと読み、対称で
    値が固定される x/y を固定と言えない (3 桁の 1/3 で起きる)。
    """
    classes = site_coord_classes(symops, position, tol=tol, coord_error=coord_error)
    return classes.free, classes.fixed


class CoordTie(NamedTuple):
    """結束した座標 1 本: ``dependent = coefficient · lead + offset`` (#250)。

    ``offset`` は分類に渡した座標を**特殊位置へ吸着してから**決めた定数 (``(x, -x, z)`` を
    ``(0.2, 0.8, z)`` と書いた CIF なら格子並進ぶんの ``1.0``)。
    """

    dependent: str
    lead: str
    coefficient: float
    offset: float


class SiteCoordClasses(NamedTuple):
    """座標軸の分類 (:func:`site_coord_classes`)。各軸はどれか 1 つに入る (``lead`` は ``ties`` 側)。

    - ``free``: 独立に解放してよい軸
    - ``fixed``: サイト対称で値が厳密に固定される軸
    - ``ties``: 主軸 1 本に結束した従属軸 (主軸は ``tie.lead``; free にも fixed にも入らない)
    - ``unresolved``: 結束しているが主軸 1 本では書けない軸 (結束が 2 次元以上 — 稀)
    """

    free: tuple[str, ...]
    fixed: tuple[str, ...]
    ties: tuple[CoordTie, ...]
    unresolved: tuple[str, ...]


def _simple_ratio(value: float) -> float:
    """射影子から出た比を、近い単純な分数に揃える (``0.49999999999999994`` → ``0.5``)。

    比は回転行列 (整数行列) の平均から出るので本来は有理数。浮動小数の末尾を INP の式に
    持ち込まない。近い分数が無ければ値のまま返す。
    """
    fraction = Fraction(value).limit_denominator(12)
    return float(fraction) if abs(float(fraction) - value) < 1e-9 else value


def site_coord_classes(
    symops: "tuple[str, ...]",
    position: "tuple[float, float, float]",
    *,
    tol: float = 1e-4,
    coord_error: "tuple[float, float, float] | None" = None,
) -> SiteCoordClasses:
    """座標軸を ``(自由, 固定, 結束, 書けない結束)`` に分ける (**1 回の射影子計算**)。

    自由軸の行と列は他軸と混ざらず、固定軸の行は 0 なので、残りの軸 T の変位は
    ``P[T, :]`` の列空間に閉じる。その階数が 1 なら基底 ``v`` で
    ``d_j = (v_j / v_lead)·d_lead`` と書ける — 主軸は ``|v|`` 最大の軸 (係数が 1 を超えない;
    同じ大きさなら x→y→z の順の先)。定数は ``position`` を吸着した点 ``p`` から
    ``p_j − 係数·p_lead`` (:func:`snap_to_special_position` と同じ ``tol``/``coord_error``)。

    GSAS-II の ``GetCSxinel`` が返す結束 (シフトの等値 ``dAy = (cy/cx)·dAx``) と同じ自由度で、
    TOPAS 経路はこれを ``=主軸 * 係数 + 定数;`` の参照式で書く (#250)。以前は結束した軸を
    解放せず、``(x,x,x)`` の座標を CIF の値に固定したまま占有率を精密化していた。

    階数が 2 以上 (3 軸が平面に結束する等) は主軸 1 本で書けないので ``unresolved`` に入れる —
    呼び出し側が「解放できなかった軸」として警告に残す。対称操作が無ければ全部空。
    """
    if not symops:
        return SiteCoordClasses((), (), (), ())
    projector = site_symmetry_projector(symops, position, tol=tol, coord_error=coord_error)
    free: list[str] = []
    fixed: list[str] = []
    for index, axis in enumerate(_AXES):
        row = projector[index, :]
        diagonal = projector[index, index]
        off_row = np.abs(np.delete(row, index)).max()
        off_col = np.abs(np.delete(projector[:, index], index)).max()
        # 独立に動かせるのは「自分自身に完全に射影され、他軸と混ざらない」軸だけ。
        if abs(diagonal - 1.0) < 1e-6 and off_row < 1e-6 and off_col < 1e-6:
            free.append(axis)
        # 値が動けないのは、許される変位の第 i 成分が常に 0 (= 行が 0) のときだけ。
        if np.abs(row).max() < 1e-6:
            fixed.append(axis)
    tied = [i for i, axis in enumerate(_AXES) if axis not in free and axis not in fixed]
    if not tied:
        return SiteCoordClasses(tuple(free), tuple(fixed), (), ())
    basis, singular, _ = np.linalg.svd(projector[tied, :])
    if int((singular > 1e-6).sum()) != 1:
        return SiteCoordClasses(
            tuple(free), tuple(fixed), (), tuple(_AXES[i] for i in tied)
        )
    vector = basis[:, 0]
    magnitudes = np.abs(vector)
    # 【同じ大きさなら軸順の先】: (x,x,x) の基底は 3 成分が浮動小数の末尾だけ違う — argmax に
    #   任せると主軸が y/z に揺れて INP が非決定的になる。
    lead_pos = next(k for k, m in enumerate(magnitudes) if m >= magnitudes.max() - 1e-9)
    lead = tied[lead_pos]
    # 【定数は特殊位置へ吸着した座標から】: 4 桁の CIF の端数 (``(0.2000, 0.8001)``) で決めると
    #   定数が 1.0001 になり、主軸を動かした瞬間に従属軸が特殊位置から外れる。同じ許容差で
    #   吸着するので、呼び出し側が先に吸着していても結果は変わらない。
    point = np.asarray(
        snap_to_special_position(symops, position, tol=tol, coord_error=coord_error),
        dtype=float,
    )
    ties = []
    for k, index in enumerate(tied):
        if index == lead:
            continue
        coefficient = _simple_ratio(float(vector[k] / vector[lead_pos]))
        offset = round(float(point[index] - coefficient * point[lead]), 10) + 0.0
        ties.append(CoordTie(_AXES[index], _AXES[lead], coefficient, offset))
    return SiteCoordClasses(tuple(free), tuple(fixed), tuple(ties), ())



def site_symmetry_residual(
    symops: "tuple[str, ...]",
    position: "tuple[float, float, float]",
    *,
    tol: float = 1e-4,
) -> float:
    """サイト対称群の各操作で写した点と元の点との**最大ずれ** (格子並進を除く)。

    これは `topas.symmetry.SITE_MERGE_TOLERANCE` で TOPAS が測っている量そのものである。
    ``SITE_MERGE_TOLERANCE`` を超えると TOPAS は写像先を別原子とみなし、特殊位置が
    一般位置へ展開されて**単位胞に存在しない原子が増える** (#172)。

    :func:`snap_to_special_position` を通した座標ならこの残差は機械精度に落ちるので、
    「吸着が効いているか」を tc.exe を起動せずに検算できる。
    """
    point = np.asarray(position, dtype=float)
    images = _site_symmetry_images(symops, point, tol)
    if not images:
        return 0.0
    return float(max(np.abs(image - point).max() for _, image in images))
