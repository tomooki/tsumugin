"""原点の選択が 2 通りある空間群の設定判定 (#293) — バックエンド非依存。

ITA で原点の選び方が 2 通りある中心対称の 24 群 (Pnnn … Fd-3c) は、**同じ記号・同じ座標でも
原点の設定が違えば別の構造**になる。読み手の既定は食い違う (実測 2026-11-21):

- TOPAS: 記号だけなら**原点 1**、``<記号>:2`` で原点 2。``:1`` は tc.exe が異常終了する
  (24 群と斜方晶の非標準軸設定 9 つ — Pncb/Pcna/Pnmm/Pmnm/Cccb/Abaa/Acaa/Bbcb/Bbab — で同じ。``Ccce`` は受け付けず ``Ccca`` なら通る)。
- GSAS-II: **常に原点 2**。対称操作ループがあれば原点 1 を見抜いて座標をずらすが、無ければ
  ``F d -3 m :1`` も原点 2 として読む (接尾辞を見ない)。

設定は次の順で決める。決められなければ :class:`~tsumugin.errors.OriginChoiceError` で止める
(推測で片方に寄せると、もう片方の CIF が**警告なしに**別の構造になる):

1. 記号の接尾辞 ``:1`` / ``:2`` (ICSD の末尾 ``S`` / ``Z`` も同じ意味)
2. 対称操作ループ: **原点 2 は反転中心が原点にある** (``-x,-y,-z`` か、中心並進ぶんずれた反転を
   含む)。反転はあるが原点に無ければ原点 1。反転を 1 つも含まない (不完全な) ループからは言えない。

接尾辞とループの両方があって食い違うときも止める。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Sequence

import numpy as np

__all__ = [
    "TWO_ORIGIN_IT_NUMBERS",
    "OriginChoice",
    "resolve_origin_choice",
    "suffix_origin",
    "two_origin_standard",
]


# 記号の綴り (空白を除き小文字) → TOPAS が受け付ける短縮記号、と**原点 1 の反転の並進**
# (``-x+t, -y+t, -z+t`` の t; 中心並進ぶんの差は同じとみなす)。斜方晶の非標準軸設定は GSAS-II の
# ``spg2origins`` に載るものを入れる (TOPAS で 9 つとも接尾辞なし=原点 1・:2=原点 2 を実測)。
# t は TOPAS 自身の ``Sg/<記号>.sg`` (原点 1) から読んだ値で、GSAS-II の ``spg2origins`` の
# ずらし T とも ``t = -2T`` で一致する (実測; ``tests/topas/test_origin_choice_tc.py`` が照合)。
_H = (0.5, 0.5, 0.5)
_Q = (0.25, 0.25, 0.25)
_SHORT: dict[str, tuple[tuple[str, ...], tuple[float, float, float]]] = {
    "Pnnn": (("p2/n2/n2/n",), _H),
    "Pban": (("p2/b2/a2/n",), (0.5, 0.5, 0.0)),
    "Pncb": ((), (0.0, 0.5, 0.5)),
    "Pcna": ((), (0.5, 0.0, 0.5)),
    "Pmmn": (("p21/m21/m2/n",), (0.5, 0.5, 0.0)),
    "Pnmm": ((), (0.0, 0.5, 0.5)),
    "Pmnm": ((), (0.5, 0.0, 0.5)),
    "Ccca": (("c2/c2/c2/a",), (0.0, 0.5, 0.5)),
    "Cccb": (("c2/c2/c2/b",), (0.0, 0.5, 0.5)),
    "Abaa": ((), (0.5, 0.0, 0.5)),
    "Acaa": ((), (0.5, 0.0, 0.5)),
    "Bbcb": ((), (0.0, 0.5, 0.5)),
    "Bbab": ((), (0.0, 0.5, 0.5)),
    "Fddd": (("f2/d2/d2/d",), _Q),
    "P4/n": ((), (0.5, 0.5, 0.0)),
    "P42/n": ((), _H),
    "I41/a": ((), (0.0, 0.5, 0.25)),
    "P4/nbm": (("p4/n2/b2/m",), (0.5, 0.5, 0.0)),
    "P4/nnc": (("p4/n2/n2/c",), _H),
    "P4/nmm": (("p4/n21/m2/m",), (0.5, 0.5, 0.0)),
    "P4/ncc": (("p4/n21/c2/c",), (0.5, 0.5, 0.0)),
    "P42/nbc": (("p42/n2/b2/c",), _H),
    "P42/nnm": (("p42/n2/n2/m",), _H),
    "P42/nmc": (("p42/n21/m2/c",), _H),
    "P42/ncm": (("p42/n21/c2/m",), _H),
    "I41/amd": (("i41/a2/m2/d",), (0.0, 0.5, 0.25)),
    "I41/acd": (("i41/a2/c2/d",), (0.0, 0.5, 0.25)),
    "Pn-3": (("p2/n-3", "pn3"), _H),
    "Fd-3": (("f2/d-3", "fd3"), _Q),
    "Pn-3n": (("p4/n-32/n", "pn3n"), _H),
    "Pn-3m": (("p42/n-32/m", "pn3m"), _H),
    "Fd-3m": (("f41/d-32/m", "fd3m"), _Q),
    "Fd-3c": (("f41/d-32/c", "fd3c"), (0.25, 0.25, 0.75)),
}
_CANONICAL: dict[str, str] = {
    spelling: short
    for short, (aliases, _t) in _SHORT.items()
    for spelling in (short.lower(), *aliases)
}

# 【e 映進の記号は原点 2 を決められない】: 2002 年以降の記号 (Ccce / Aeaa / Bbeb) は 2 つの旧記号
#   (Ccca と Cccb 等) をまとめたもの。原点 1 は 2 つとも同じ操作だが、**原点 2 は操作が違う**
#   (TOPAS の Sg/ で実測)。どちらの原点 2 かを記号から言えないので、原点 2 なら止める。
_E_GLIDE: dict[str, str] = {
    "ccce": "Ccca", "c2/c2/c2/e": "Ccca", "aeaa": "Abaa", "bbeb": "Bbcb",
}

# IT 番号 → 標準設定の短縮記号 (番号で書かれた群の格子記号と原点 1 の反転を引くため)。
_BY_NUMBER: dict[int, str] = {
    48: "Pnnn", 50: "Pban", 59: "Pmmn", 68: "Ccca", 70: "Fddd", 85: "P4/n", 86: "P42/n",
    88: "I41/a", 125: "P4/nbm", 126: "P4/nnc", 129: "P4/nmm", 130: "P4/ncc", 133: "P42/nbc",
    134: "P42/nnm", 137: "P42/nmc", 138: "P42/ncm", 141: "I41/amd", 142: "I41/acd",
    201: "Pn-3", 203: "Fd-3", 222: "Pn-3n", 224: "Pn-3m", 227: "Fd-3m", 228: "Fd-3c",
}
TWO_ORIGIN_IT_NUMBERS: frozenset[int] = frozenset(_BY_NUMBER)
"""ITA で原点の選択が 2 通りある空間群の番号 (GSAS-II ``GSASIIspc.spg2origins`` と同じ 24 群)。"""
# 軸設定の違う記号が表にある番号 (Pban/Pncb/Pcna・Pmmn/Pnmm/Pmnm・Ccca/Cccb/Abaa/…)。
_AXIS_VARIANTS: frozenset[int] = frozenset({50, 59, 68})

# ``:1`` / ``:2`` (``:S`` / ``:Z`` も) か、ICSD 流の末尾の単独トークン ``S`` / ``Z``。
_COLON_SUFFIX = re.compile(r"^(?P<base>.*?)\s*:\s*(?P<code>[12SZsz])\s*$")
_BARE_SUFFIX = re.compile(r"^(?P<base>.*\S)\s+(?P<code>[SZ])\s*$")
_CODE = {"1": 1, "S": 1, "2": 2, "Z": 2}
_ORIGIN_NOTE = re.compile(r"[(]\s*origin\s*(?:choice\s*)?([12])\s*[)]", re.IGNORECASE)

# 中心並進 (格子記号の先頭文字)。反転の並進がこれらの 1 つと一致すれば反転中心は原点にある。
_CENTRING: dict[str, tuple[tuple[float, float, float], ...]] = {
    "P": (),
    "I": ((0.5, 0.5, 0.5),),
    "F": ((0.0, 0.5, 0.5), (0.5, 0.0, 0.5), (0.5, 0.5, 0.0)),
    "C": ((0.5, 0.5, 0.0),),
    "A": ((0.0, 0.5, 0.5),),
    "B": ((0.5, 0.0, 0.5),),
}


@dataclass(frozen=True)
class OriginChoice:
    """空間群の原点設定の判定結果。

    :ivar base: 接尾辞を除いた記号 (原点が 2 通りの群は TOPAS の短縮記号へ揃えたもの、
        IT 番号で書かれていれば番号。それ以外は空白を除いた CIF の記号そのまま)
    :ivar choice: 1 / 2。原点の選択が 1 通りの群は ``None``
    :ivar source: 何で決めたか (``"single"`` = 選択の無い群 / ``"suffix"`` / ``"symops"``)
    :ivar symops_choice: 対称操作ループ**だけ**から読めた原点 (ループが無い・反転を含まないなら
        ``None``)。
    :ivar standard: 原点が 2 通りの群の短縮記号 (``base`` が IT 番号なら標準設定の記号)。
        原点が 1 通りの群は ``None``。
    """

    base: str
    choice: "int | None"
    source: Literal["single", "suffix", "symops"]
    symops_choice: "int | None" = None
    standard: "str | None" = None


def _split_suffix(symbol: str) -> "tuple[str, int | None]":
    """記号を (接尾辞を除いた記号, 接尾辞の原点) に分ける。``:H`` 等は記号に残す。

    ``F d -3 m (origin choice 2)`` のような括弧書きも設定と読む。印が重なっていれば
    (``F d -3 m S (origin choice 1)``) すべて外し、食い違えば原点は ``0`` (呼び手が止める)。
    """
    base, codes = symbol, []
    while True:
        stripped, code = _split_one_suffix(base)
        if code is None:
            break
        base, codes = stripped, [*codes, code]
    if not codes:
        return symbol, None
    return base, (codes[0] if len(set(codes)) == 1 else 0)


def _split_one_suffix(symbol: str) -> "tuple[str, int | None]":
    match = _ORIGIN_NOTE.search(symbol)
    if match:
        return (symbol[: match.start()] + symbol[match.end():]).strip(), int(match.group(1))
    match = _COLON_SUFFIX.match(symbol)
    if match:
        return match.group("base"), _CODE[match.group("code").upper()]
    match = _BARE_SUFFIX.match(symbol)
    if match and _canonical(match.group("base")) is not None:
        # 単独の S / Z は原点が 2 通りの群に続くときだけ設定と読む (他の記号の末尾を食べない)。
        return match.group("base"), _CODE[match.group("code")]
    return symbol, None


def _canonical(base: str) -> "str | None":
    """原点が 2 通りの群なら TOPAS の短縮記号 (IT 番号なら番号)、そうでなければ ``None``。"""
    # pymatgen / Materials Project はらせんの下付きを ``_`` で書く (``I4_1/amd``)。GSAS-II も落とす。
    collapsed = re.sub(r"[\s_]+", "", base)
    if collapsed.isdigit():
        return collapsed if int(collapsed) in TWO_ORIGIN_IT_NUMBERS else None
    for key in _keys(base):
        found = _CANONICAL.get(key) or _E_GLIDE.get(key)
        if found is not None:
            return found
    return None


def _keys(base: str) -> "tuple[str, ...]":
    """表を引く綴り: 空白と ``_`` を除いた小文字と、完全記号を短縮記号へ畳んだもの。

    完全記号 (``P 2/n 2/c 2/b``・``F 41/d -3 2/m``・``A 2/e 2/a 2/a``) は方向ごとに ``X/y`` の
    ``y`` だけを残す。正方晶の主軸 (``4/n``・``42/n``・``41/a``) は短縮記号にも残る。空白で方向が
    区切られているときだけ畳む (区切りの無い完全記号は表の別綴りで引く)。
    """
    tokens = base.replace("_", "").split()
    keys = ["".join(tokens).lower()]
    if len(tokens) >= 3:
        directions = tokens[1:]
        cubic = any("3" in t for t in directions)
        short = [
            t.split("/", 1)[1] if "/" in t and (cubic or i > 0 or not t.startswith("4")) else t
            for i, t in enumerate(directions)
        ]
        keys.append((tokens[0] + "".join(short)).lower())
    return tuple(keys)


def _standard(canonical: str) -> str:
    """IT 番号で書かれた群は標準設定の短縮記号へ (それ以外はそのまま)。"""
    return _BY_NUMBER[int(canonical)] if canonical.isdigit() else canonical


def suffix_origin(name: str) -> "int | None":
    """記号の設定の接尾辞 (``:1``/``:2``・``S``/``Z``・``(origin choice N)``) が示す原点 (無ければ ``None``)。"""
    return _split_suffix(name.strip())[1]


def two_origin_standard(name: str) -> "str | None":
    """記号 (接尾辞付きでも) か IT 番号が原点 2 通りの群なら、その標準の短縮記号 (違えば ``None``)。"""
    base = _split_suffix(name.strip())[0]
    if not base.strip():
        return None
    try:
        base = str(int(float(base)))  # IT 番号の '227.0' も番号として (読み手と同じ解釈)
    except (ValueError, OverflowError):  # 'inf' 等も記号として
        pass
    canonical = _canonical(base)
    return None if canonical is None else _standard(canonical)


def _is_e_glide(base: str) -> bool:
    return any(key in _E_GLIDE for key in _keys(base))


def _origin_from_symops(canonical: str, symops: Sequence[str]) -> "int | None":
    """反転を含むループから原点を読む: 2 / 1 / ``0`` (どちらの原点でもない) / ``None`` (反転なし)。

    反転の並進 t が中心並進ぶんを除いて 0 なら原点 2、その群の原点 1 の値 (`_SHORT`) なら原点 1。
    **どちらでもない (任意にずれた原点で書いたループ) は 0** — 原点 1 と決めつけると、TOPAS は
    記号だけ (原点 1) で、GSAS は 1→2 のずらしで、どちらも別の構造を作る。

    格子 (中心並進) は記号から決める — ループの純並進は採らない (紛れ込んだ並進で原点 1 の反転が
    原点 2 に見える)。行は小文字にしてから読む (SHELX 流の ``-X,-Y,-Z`` は読み手が零行列にする)。
    読めない行は飛ばす (他の対称操作の読み手と同じ。反転が読めなければ判定不能として呼び手が止める)。
    """
    from .site_symmetry import parse_symop

    standard = _standard(canonical)
    origin1 = np.array(_SHORT[standard][1])
    centring = [np.zeros(3), *(np.array(v) for v in _CENTRING.get(standard[:1].upper(), ()))]

    def matches(translation: np.ndarray, target: np.ndarray) -> bool:
        for shift in centring:
            delta = (translation - target - shift) % 1.0
            if np.all(np.minimum(delta, 1.0 - delta) < 1e-6):
                return True
        return False

    found: "set[int]" = set()
    for op in symops:
        try:
            rotation, translation = parse_symop(op.lower())
        except ValueError:
            continue
        if not np.allclose(rotation, -np.eye(3)):
            continue
        if matches(translation, np.zeros(3)):
            found.add(2)
        elif matches(translation, origin1):
            found.add(1)
        else:
            found.add(0)
    if not found:
        return None
    return found.pop() if len(found) == 1 else 0


def _options_hint(canonical: str) -> str:
    # GSAS-II は詰めた記号に印を付けた綴り ('Fd-3m:2') を P 1 に落とす (実測) — 例は空白区切りで。
    example = "'F d -3 m :2'; GSAS 経路では記号を空白で区切る"
    return (
        f"CIF の H-M 記号の末尾に ' :1' (原点 1) / ' :2' (原点 2) を付けるか (例 "
        f"{example}。ICSD 流の末尾 S / Z も可)、反転を含む"
        f"完全な対称操作ループ (_space_group_symop_operation_xyz) を足してください。GSAS 経路で"
        f"原点 1 を使うにはループが要ります (GSAS が自分で原点 2 へずらす; Pn-3 は不可)。"
    )


def resolve_origin_choice(
    hm_symbol: "str | None", it_number: "int | None", symops: Sequence[str] = ()
) -> OriginChoice:
    """CIF の空間群記号・IT 番号・対称操作ループから原点の設定を決める。

    :param symops: CIF 自身の対称操作 (読み手が補完したものを渡さない — 補完は設定を決めた
        **後で**その設定から引くもの)。
    :raises OriginChoiceError: 原点が 2 通りの群で設定を決められない / 接尾辞とループが食い違う /
        IT 番号は 2 通りの群なのに記号を表で引けない
    """
    from .errors import OriginChoiceError

    symbol = (hm_symbol or "").strip()
    base, suffix = _split_suffix(symbol) if symbol else ("", None)
    if suffix == 0:
        raise OriginChoiceError(f"空間群記号 {symbol!r} の設定の印 (:1 / :2 / S / Z / 括弧書き) が食い違います。")
    canonical = _canonical(base) if base else None
    if (
        canonical is None
        and it_number is not None
        and re.sub(r"\s+", "", base).lower() in ("", "p1", "?", ".")
    ):
        # 記号が無い (CIF の読み手は H-M 名が無いと "P 1" を既定にする; CIF の不明値 ?/. も) —
        # IT 番号で引く。
        # P1 は IT 1 なので、2 通りの群の番号と並ぶ "P 1" は記号の欠落としか読めない。
        canonical = _canonical(str(int(it_number)))
        base = str(int(it_number)) if canonical is not None else base
    if canonical is None:
        if it_number is not None and int(it_number) in TWO_ORIGIN_IT_NUMBERS and base:
            raise OriginChoiceError(
                f"IT 番号 {int(it_number)} は原点の選択が 2 通りある空間群ですが、記号 {symbol!r} を"
                f"その群の記号として読めません (どちらの設定かを決められません)。標準の H-M 記号に"
                f"設定を付けて書いてください (例 'F d -3 m :2')。"
            )
        return OriginChoice(base=re.sub(r"\s+", "", symbol), choice=None, source="single")

    if canonical.isdigit() and int(canonical) in _AXIS_VARIANTS and symops:
        # 番号だけでは軸設定が決まらない (Pban / Pncb / Pcna 等)。原点 2 の反転はどの軸設定でも
        # 原点にあるので、ループの反転からは標準設定と区別できない — TOPAS は番号の標準設定で、
        # GSAS は標準の名で、非標準設定のループと別の構造を作る。
        raise OriginChoiceError(
            f"IT 番号 {canonical} には軸設定が複数あり (斜方晶)、H-M 記号が無いと CIF の対称操作の"
            f"設定を決められません。H-M 記号を書いてください (例 'P b a n :2' / 'P n c b :2')。"
        )
    from_symops = _origin_from_symops(canonical, symops) if symops else None
    if from_symops == 0:
        raise OriginChoiceError(
            f"空間群 {canonical} の CIF の対称操作ループは、反転中心が原点 1 にも原点 2 にも無いか、両方の反転が混在しています "
            f"(標準でない原点で書かれたループか、H-M 記号が無く IT 番号だけで標準でない軸設定のループ)。"
            f"TOPAS も GSAS-II もこの設定を正しく読めないため止めます。座標と対称操作を原点 1 か"
            f"原点 2 へ移し、H-M 記号を書いてください。"
        )
    if symops and from_symops is None:
        # 【反転を含まないループは不完全】: 24 群はすべて中心対称なので、完全なループは必ず反転を
        #   含む。接尾辞があっても止める — GSAS-II は設定を見抜けず (原点 2 にも 1→2 のずらしを
        #   かけうる)、TOPAS は不完全なループで多重度・自由軸を数えてしまう (両エンジンで揃える)。
        raise OriginChoiceError(
            f"空間群 {canonical} は中心対称ですが、CIF の対称操作ループに反転が含まれません "
            f"(不完全なループ)。原点の設定も多重度も正しく読めないため止めます。反転を含む完全な"
            f"ループに直すか、ループを外して H-M 記号の末尾に ' :1' / ' :2' を書いてください。"
        )
    decided = suffix if suffix is not None else from_symops
    if decided == 2 and (_is_e_glide(base) or canonical == "68"):
        # 番号 68 だけでも同じ: Ccca:2 と Cccb:2 のどちらかを番号は言わない。
        raise OriginChoiceError(
            f"空間群記号 {symbol!r} (e 映進) は原点 2 の設定を 1 つに決められません — "
            f"{canonical}:2 とその対の設定は対称操作が違います (TOPAS で実測)。旧記号 "
            f"(Ccca / Cccb 等) で書いてください。"
        )
    if suffix is not None:
        if from_symops is not None and from_symops != suffix:
            raise OriginChoiceError(
                f"空間群記号 {symbol!r} は原点 {suffix} ですが、CIF の対称操作ループは原点 "
                f"{from_symops} です (反転中心が{'原点にあります' if from_symops == 2 else '原点にありません'})。"
                f"どちらが正しいか確かめてください。"
            )
        return OriginChoice(
            base=canonical, choice=suffix, source="suffix", symops_choice=from_symops,
            standard=_standard(canonical),
        )
    if from_symops is not None:
        return OriginChoice(
            base=canonical, choice=from_symops, source="symops", symops_choice=from_symops,
            standard=_standard(canonical),
        )
    raise OriginChoiceError(
        f"空間群 {canonical} は原点の選択が 2 通りあり、同じ座標でも設定が違えば別の構造になります。"
        f"記号に設定 (:1 / :2) が無く、対称操作ループもありません。TOPAS は記号だけなら原点 1、GSAS-II は原点 2 と読み、どちらも警告なしに"
        f"読み進めるため推測しません。{_options_hint(canonical)}"
    )
