"""TOPAS 出力のパース (M12 T5) — 純関数。

一次のパース対象は ``out "results.txt"`` + ``Out(...)`` が吐く**タブ区切りレコード**である。
T0 実測で、これが最も決定論的な出力経路であることを確認した (書式をこちらで指定できるため)。
``.out`` は「精密化後の INP そのもの」なので INP 構文のパースが要り脆いが、1 行目の指標
(``r_p/r_wp/r_exp/gof``) と ``value`_esd`` 記法の回収には使える。

レコード書式 (INP 側で生成する形):

- スカラー: ``r_wp<TAB>12.297``
- 1 段キー: ``wt_frac<TAB>PbSO4<TAB>94.96<TAB>0.08`` (値, esd)
- 2 段キー: ``cell<TAB>PbSO4<TAB>a<TAB>8.4799<TAB>0.000098`` → ``keyed["cell"]["PbSO4/a"]``
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Mapping

__all__ = [
    "TopasRecords",
    "background_values_from_out",
    "correlations_from_out",
    "limit_hits_from_out",
    "named_refined_esds_from_out",
    "named_refined_values_from_out",
    "parse_out_metrics",
    "parse_records",
    "refined_values_from_out",
    "spherical_harmonics_blocks_from_out",
]

_METRIC_KEYS = ("r_p", "r_wp", "r_exp", "gof", "r_wp_dash", "r_exp_dash")

# TOPAS の精密化後表記: ``8.479896`_0.000098`` / ``8.37e-06`_5.2e-07`` /
# ``443.12`_540.51_LIMIT_MIN_0.3``。esd の後ろに _LIMIT_… が続くことがある。
# ``do_errors`` が無いと esd は付かず ``8.479139``` になる (実測) — 印はバッククォートの方。
_NUM = r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?"
_REFINED = re.compile(rf"({_NUM})`(?:_({_NUM}))?")
_LIMIT = re.compile(r"_(LIMIT_(?:MIN|MAX)_[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)")


def _to_float(token: str) -> "float | None":
    """有限の float だけを返す。**NaN/inf は None** — 発散を「値がある」と誤読しない。"""
    try:
        value = float(token)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


@dataclass(frozen=True)
class TopasRecords:
    """``results.txt`` のパース結果。"""

    scalars: dict[str, float] = field(default_factory=dict)
    keyed: dict[str, dict[str, "tuple[float, float | None]"]] = field(default_factory=dict)


def parse_records(text: str) -> TopasRecords:
    """タブ区切りレコードを構造化する。**壊れた行は黙って飛ばす**。

    部分的な出力でも段の受理/revert 判定はできるので、1 行の破損で全体を落とさない。
    (ただし「値が無い」ことは呼び出し側が検出できる — 欠けたキーは dict に現れない。)
    """
    scalars: dict[str, float] = {}
    keyed: dict[str, dict[str, "tuple[float, float | None]"]] = {}
    for raw in text.splitlines():
        parts = [p for p in raw.strip().split("\t") if p != ""]
        if len(parts) < 2:
            continue
        name, rest = parts[0], parts[1:]
        if len(rest) == 1:
            value = _to_float(rest[0])
            if value is not None:
                scalars[name] = value
            continue
        # 末尾の数値列を (値, esd) とみなし、その手前をキーとする。
        numeric_tail: list[float] = []
        while rest and (parsed := _to_float(rest[-1])) is not None:
            numeric_tail.insert(0, parsed)
            rest = rest[:-1]
        if not rest or not numeric_tail:
            continue
        key = "/".join(rest)
        esd = numeric_tail[1] if len(numeric_tail) > 1 else None
        keyed.setdefault(name, {})[key] = (numeric_tail[0], esd)
    return TopasRecords(scalars=scalars, keyed=keyed)


def parse_out_metrics(out_text: str) -> dict[str, float]:
    """``.out`` の先頭に書き戻される指標 (``r_p/r_wp/r_exp/gof`` …) を拾う。

    **総合指標についてはこちらが一次**である。``results.txt`` の ``Out(Get(r_wp))`` は
    それが書かれた ``xdd`` ブロックの値でしかなく、``out "file"`` は先頭 xdd にしか置けない
    ため (append 無しだと後続が先行レコードを消す)、joint では**第 1 ヒストグラムの値を総合値と
    名乗る**ことになる (実 PbSO4 joint で 8.635 対 10.772)。単一ヒストグラムでは両者が一致する。

    ``.out`` は「精密化後の INP そのもの」なので INP 構文のパースが要り脆い — だから
    **拾うのは先頭数行の指標だけ**に留め、パラメータ値は ``results.txt`` の書式指定済み
    レコードから採る (`parse_records`)。優先順位の実装は `engine._metrics`。
    """
    metrics: dict[str, float] = {}
    head = "\n".join(out_text.splitlines()[:5])
    for key in _METRIC_KEYS:
        match = re.search(rf"(?:^|\s){re.escape(key)}\s+({_NUM})", head)
        if match:
            value = _to_float(match.group(1))
            if value is not None:
                metrics[key] = value
    return metrics


def refined_values_from_out(out_text: str) -> "list[tuple[float, float | None]]":
    """``value`_esd`` 記法の (値, esd) を出現順に返す。

    精密化されなかった値は本記法を持たないため拾わない (= 解放したものだけが並ぶ)。
    印は値の後ろの**バッククォート**で、``do_errors`` が無いと esd は付かない (esd は ``None``。
    持ち越しの `named_refined_values_from_out` と同じ印 — esd を要求すると個数が 0 になる)。
    ただし同じ記法は**報告値**にも付く — ``MVW`` の体積・重量分率は TOPAS が計算して書き戻す
    値で、解放パラメータではない (数えると相 × ヒストグラムごとに 1–2 個の過大計数。実 PbSO4 の
    S0 = 背景 6 + scale 1 が 8 になっていた)。これと末尾の相関行列を除いて読む。
    個数は ``engine._metrics`` の ``n_params`` (無言 no-op 検出・BIC) になる。
    """
    text = _REPORTED_MACRO.sub("", _parameter_text(out_text))
    pairs: "list[tuple[float, float | None]]" = []
    for value_token, esd_token in _REFINED.findall(text):
        value = _to_float(value_token)
        esd = _to_float(esd_token) if esd_token else None
        if value is None or (esd_token and esd is None):
            continue  # 非有限 = 発散を「値がある」と読まない
        pairs.append((value, esd))
    return pairs


_PHASE_BLOCK = re.compile(r"(?m)^[ \t]*(?:str|hkl_Is|xdd)\b")
_PHASE_NAME = re.compile(r'\bphase_name\s+"([^"]+)"')
_SCALE_LINE = re.compile(r"(?m)^[ \t]*scale\b.*$")


_PRM_NAME = re.compile(r"^[ \t]*prm[ \t]+(\w+)")


def phase_refined_counts_from_out(
    out_text: str, prm_prefixes: "Mapping[str, str] | None" = None,
) -> dict[str, int]:
    """相名 → その相の精密化値の数 (``scale`` と報告値を除く; #262)。

    数え方は `refined_values_from_out` (= ``n_params``) と同じで、ヒストグラムを跨いで足す。
    拘束の組と joint の構造は相のブロックの外の ``prm`` に書かれるので、名前の接頭辞
    ``prm_prefixes`` (相名 → `inp.phase_param_prefix`) で相に帰属させる (最も長く一致した相)。
    """
    text = _parameter_text(out_text)
    prefixes = prm_prefixes or {}
    starts = [0, *(m.start() for m in _PHASE_BLOCK.finditer(text)), len(text)]
    out: dict[str, int] = {}
    for begin, end in zip(starts, starts[1:]):
        block = text[begin:end]
        name = _PHASE_NAME.search(block)
        if name:
            n = len(refined_values_from_out(_SCALE_LINE.sub("", block)))
            out[name.group(1)] = out.get(name.group(1), 0) + n
            continue
        for line in block.splitlines():
            prm = _PRM_NAME.match(line)
            owners = [p for p, head in prefixes.items() if prm and prm.group(1).startswith(head)]
            if owners:
                owner = max(owners, key=lambda p: len(prefixes[p]))
                out[owner] = out.get(owner, 0) + len(refined_values_from_out(line))
    return out


#: ``.out`` の精密化値: ``name 8.47`_0.0001`` / マクロ引数の ``name,-0.0019`_0.0025`` /
#: ``do_errors`` が無いときの ``name 8.47``` (esd 無しでもバッククォートは付く, 実測)。
#: **バッククォートが「精密化された値」の印** — 固定値 (``!name 0.0``) とキーワード
#: (``lo 1.5405``) には付かないので、名前の取り違えで値を持ち越すことがない。
#: 名前と値は同じ行にある (行を跨いで組にしない)。3 つ目の組は esd (``_esd``; 無ければ空)。
#: esd の後ろの ``_LIMIT_…`` は読まない。
_NAMED_REFINED = re.compile(
    rf"(?<![\w!@.])([A-Za-z_]\w*)[ \t]*,?[ \t]*({_NUM})`(?:_({_NUM}))?"
)

#: 値がパラメータではなく**報告値**のマクロ。``MVW(m, v, name w)`` の ``w`` は TOPAS が
#: 計算して書き戻す重量分率で、入力値は使われない (格子を解放すると体積 ``v`` にも esd が付く)。
#: 持ち越し対象からも解放パラメータ数 (`refined_values_from_out`) からも外す。
_REPORTED_MACRO = re.compile(r"\bMVW\s*\([^)]*\)")

_BKG_LINE = re.compile(r"(?m)^[ \t]*bkg\b(.*)$")
_ESD_SUFFIX = re.compile(r"`\S*")
_PO_BLOCK = re.compile(
    r"PO_Spherical_Harmonics\(\s*(\w+)\s*,\s*(\d+)\s+load\s+sh_Cij_prm\s*\{(.*?)\}\s*\)",
    re.DOTALL,
)


def _parameter_text(out_text: str) -> str:
    """``.out`` のうちパラメータが書かれた部分 (末尾の相関行列 ``C_matrix_normalized`` を除く)。"""
    head, _, _ = out_text.partition("C_matrix_normalized")
    return head


_CORRELATION_ROW = re.compile(r"^(\S+)\s+(\d+):(.*)$")
_CORRELATION_WIDTH = 4


def correlations_from_out(
    out_text: str, *, threshold: int = 90
) -> "tuple[tuple[str, str, int], ...]":
    """``C_matrix_normalized`` から |相関| ≥ ``threshold`` [%] の対 ``(名前, 名前, 相関)`` を返す。

    列は**固定幅 4 桁** — 負の 3 桁 (``-100``) は隣とくっつく (``-79-100``) ので空白で分けない。
    行列が無い (``do_errors`` なし)・行の数と列の数が合わない (書式が違う) ときは空 — 半端に
    読んだ相関を返さない。
    """
    _, _, tail = out_text.partition("C_matrix_normalized")
    rows = [m for line in tail.splitlines() if (m := _CORRELATION_ROW.match(line.strip()))]
    names = [m.group(1) for m in rows]
    pairs = []
    for i, match in enumerate(rows):
        cells = match.group(3).rstrip()
        # 行番号の ``:`` の後に区切りの空白が 1 つ入るので、右端から数える。
        width = _CORRELATION_WIDTH * len(rows)
        if len(cells) < width or cells[:-width].strip():
            return ()
        cells = cells[-width:]
        for j in range(i):
            try:
                value = int(cells[_CORRELATION_WIDTH * j : _CORRELATION_WIDTH * (j + 1)])
            except ValueError:
                return ()
            if abs(value) >= threshold:
                pairs.append((names[j], names[i], value))
    return tuple(pairs)


def named_refined_values_from_out(out_text: str) -> dict[str, float]:
    """名前付きパラメータの精密化値 (名前 → 値) を返す (#218: 次段への持ち越し用)。

    **精密化されたもの (値にバッククォートが付くもの) だけ**を拾う。固定値は INP に書いた
    値のままなので持ち越す必要が無い。報告値 (``MVW``) は除く。有限でない値は拾わない
    (発散した値を次段の出発点にしない)。
    """
    return {name: value for name, value, _ in _named_refined(out_text)}


def _named_refined(out_text: str) -> "list[tuple[str, float, float | None]]":
    """名前付きの精密化値の (名前, 値, esd) — 値と esd の読み手が共有する唯一の走査。

    報告値 (``MVW``) と相関行列を除き、値が有限でないものは拾わない。esd は書かれていなければ
    (``do_errors`` 無し)・有限でなければ ``None``。
    """
    text = _REPORTED_MACRO.sub("", _parameter_text(out_text))
    found: list[tuple[str, float, "float | None"]] = []
    for name, token, esd_token in _NAMED_REFINED.findall(text):
        value = _to_float(token)
        if value is not None:
            found.append((name, value, _to_float(esd_token) if esd_token else None))
    return found


def named_refined_esds_from_out(out_text: str) -> "dict[str, float | None]":
    """名前付きパラメータの esd (名前 → esd) を返す (#294: 結果の ``hist_profile_esd``)。

    拾う範囲は `named_refined_values_from_out` と同じ (精密化された値 = バッククォート付き、
    MVW の報告値と相関行列を除く)。``do_errors`` が無く esd が書かれていない値は ``None``
    (esd を捏造しない)。esd が有限でない値も ``None``。

    **esd ちょうど 0 も ``None``** — 精密化した値の esd が 0 なのは境界張り付き・縮退で
    決まっていない場合で、「誤差 0 で決まった」ではない (結果の esd は 2 状態 ``>0`` / ``None``;
    0 を渡すと比較の z 値の分母が 0 になる)。
    """
    return {
        name: esd if esd is not None and esd > 0.0 else None
        for name, _, esd in _named_refined(out_text)
    }


def background_values_from_out(out_text: str) -> "list[tuple[float, ...] | None]":
    """``bkg`` 行ごとの係数を**出現順**に返す (#218)。

    ``bkg`` の係数は名前を付けられない (実測: ``bkg b0 0 …`` は異常終了) ので、
    名前でなく行と位置で持ち越す。数値以外の字句を含む行は位置の対応が取れないので
    ``None`` を返す (取り違えて別の係数へ入れるより、持ち越さない方が安全)。
    """
    rows: "list[tuple[float, ...] | None]" = []
    for match in _BKG_LINE.finditer(_parameter_text(out_text)):
        tokens = _ESD_SUFFIX.sub("", match.group(1)).replace("@", " ").split()
        values = [_to_float(token) for token in tokens]
        if not values or any(value is None for value in values):
            rows.append(None)
            continue
        rows.append(tuple(value for value in values if value is not None))
    return rows


def spherical_harmonics_blocks_from_out(out_text: str) -> dict[str, str]:
    """球面調和の選択配向を**係数を展開した 1 行**で返す (名前 → INP 行, #218)。

    INP の ``PO_Spherical_Harmonics(name, 4)`` は精密化後
    ``PO_Spherical_Harmonics(name, 4 load sh_Cij_prm { y00 !name_c00 1 y20 name_c20 -0.066`_0.005 … } )``
    へ書き戻される (係数は TOPAS が空間群から決める)。短い形のまま次段に描くと係数が 0 から
    解き直しになるので、この形を次段の行にする。esd は落とし空白を詰める (1 行の形は
    実 tc.exe が受理することを確認済み)。
    """
    blocks: dict[str, str] = {}
    for name, order, body in _PO_BLOCK.findall(_parameter_text(out_text)):
        coefficients = " ".join(_ESD_SUFFIX.sub("", body).split())
        blocks[name] = (
            f"PO_Spherical_Harmonics({name}, {order} load sh_Cij_prm {{ {coefficients} }} )"
        )
    return blocks


def limit_hits_from_out(out_text: str) -> tuple[str, ...]:
    """境界に張り付いたパラメータの ``LIMIT_MIN_…``/``LIMIT_MAX_…`` を返す。

    GSAS 経路の ``detect_bound_hits`` と同じ役割: 境界張り付きは「収束した」ように見えて
    実際には拘束が効いているだけなので、診断として上げる。
    """
    return tuple(_LIMIT.findall(out_text))
