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

__all__ = [
    "TopasRecords",
    "background_values_from_out",
    "diverged_names_from_out",
    "finite_records",
    "is_nonfinite_token",
    "token_value",
    "limit_hits_from_out",
    "named_refined_esds_from_out",
    "named_refined_values_from_out",
    "nonfinite_refined_count",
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
#: 値・esd とも、MSVC の非有限の綴り (``1.#QNAN0`` / ``-1.#IND00``) の一部を数と読まない —
#: 値は英字・``#``・数字・``.`` の直後から始めず、esd は数の字句で終わるときだけ読む
#: (``1.#QNAN0``` を値 0.0、``0.002`_1.#QNAN0`` を esd 1.0 と読まない)。
_REFINED = re.compile(rf"(?<![A-Za-z#\d.])({_NUM})`(?:_({_NUM})(?![\dA-Za-z.#]))?")
_LIMIT = re.compile(r"_(LIMIT_(?:MIN|MAX)_[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)")


#: C ランタイムが書く非有限の綴り (``nan``・``-nan(ind)``・``inf``・MSVC の ``1.#QNAN``/``1.#INF`` …)。
#: tc.exe は MSVC の ``printf`` で書くので Python の ``float`` が読めない綴りが出る。
#: 古い CRT は精度で切り詰めた綴り (``1.#QNB``・``-1.#IO``・``1.#J``・``1.#R``) も書くので、``#`` の後は
#: 英字の並びなら何でも非有限とみなす (数として読める ``#`` を含む字句は無い)。
_NONFINITE_TOKEN = re.compile(
    r"[-+]?(?:nan(?:\(\w*\))?|inf(?:inity)?|\d\.#[A-Za-z]+\d*)", re.IGNORECASE
)


def is_nonfinite_token(token: str) -> bool:
    """字句が非有限の値の綴りか (`_to_float` は None を返すが、「壊れた字句」とは区別したい読み手用)。"""
    return _NONFINITE_TOKEN.fullmatch(token.strip()) is not None


def token_value(token: str) -> "float | None":
    """数の字句を float にする。C ランタイムの非有限の綴り (``-nan(ind)``・``1.#QNAN`` …; tc.exe は
    MSVC の ``printf``) は NaN と読む。数でも非有限の綴りでもなければ None (壊れた字句)。

    results.txt の記録 (`parse_records`) と計算パターンの行 (`result_export`) が共有する 1 つの規則。
    """
    value = _to_float(token)
    if value is not None:
        return value
    return math.nan if is_nonfinite_token(token) else None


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


#: 既知の ``Out`` の記録の形 (`inp` / `cell_layers` の書式): 記録名 → (キーの欄の数, esd の欄があるか)。
#:   欄の数で読む — 字句の形 (数値か・非有限の綴りか) で値とキーの境を推すと、``Inf``・``1`` のような
#:   ラベルを値と読む・非有限の値で境がずれる。
_RECORD_SHAPES: "dict[str, tuple[int, bool]]" = {
    "cell": (2, True),
    "coord": (3, True),
    "coord_unrefined": (3, False),
    "occ": (2, True),
    "occ_unrefined": (2, False),
    "beq": (2, True),
    "beq_unrefined": (2, False),
    "scale_val": (1, True),
    "wt_frac": (1, True),
    "cell_strain": (3, True),
    "cell_displacement": (1, True),
    "hist_rwp": (1, False),
}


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
        shape = _RECORD_SHAPES.get(name)
        if shape is not None:
            width, has_esd = shape
            if len(rest) < width + 1:
                continue
            value = token_value(rest[width])
            if value is None:
                continue  # 壊れた字句 — 記録として落とす
            # 【発散した値は NaN として残す】 (#294): 落とすと「欠け (値が無い)」と見分けが付かず、
            #   読み手ごとに発散の印 (NaN) を付け直すことになる (占有率・重量分率・s₀ の取りこぼし)。
            #   発散した値の esd は無い
            esd = (
                _to_float(rest[width + 1])
                if has_esd and len(rest) > width + 1 and math.isfinite(value) else None
            )
            keyed.setdefault(name, {})["/".join(rest[:width])] = (value, esd)
            continue
        if len(rest) == 1:
            value = _to_float(rest[0])
            if value is not None:
                scalars[name] = value
            continue
        # 【未知の記録】: 末尾の数値列を (値, esd) とみなし、その手前をキーとする (既知の記録は上の
        #   欄の数で読む; 非有限の値・esd の扱いもそちら)。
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


def _stripped_parameter_text(out_text: str) -> str:
    """精密化値を読む範囲 (`_parameter_text`) から報告値の MVW を除いた字句 — 値・esd・発散・数の
    読み手 (n_params・持ち越し・発散の追跡) が共有する 1 つの定義。"""
    return _REPORTED_MACRO.sub("", _parameter_text(out_text))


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
    text = _stripped_parameter_text(out_text)
    pairs: "list[tuple[float, float | None]]" = []
    for value_token, esd_token in _REFINED.findall(text):
        value = _to_float(value_token)
        esd = _to_float(esd_token) if esd_token else None
        if value is None or (esd_token and esd is None):
            continue  # 非有限 = 発散を「値がある」と読まない
        pairs.append((value, esd))
    return pairs


#: ``.out`` の精密化値: ``name 8.47`_0.0001`` / マクロ引数の ``name,-0.0019`_0.0025`` /
#: ``do_errors`` が無いときの ``name 8.47``` (esd 無しでもバッククォートは付く, 実測)。
#: **バッククォートが「精密化された値」の印** — 固定値 (``!name 0.0``) とキーワード
#: (``lo 1.5405``) には付かないので、名前の取り違えで値を持ち越すことがない。
#: 名前と値は同じ行にある (行を跨いで組にしない)。3 つ目の組は esd (``_esd``; 無ければ空)。
#: esd の後ろの ``_LIMIT_…`` は読まない。esd は数の字句で**終わっていなければ**読まない —
#: MSVC の非有限の綴り ``1.#QNAN`` / ``1.#INF`` の先頭 ``1`` を esd 1.0 と読まない (esd は None)。
_NAMED_REFINED = re.compile(
    rf"(?<![\w!@.#])([A-Za-z_]\w*)[ \t]*,?[ \t]*({_NUM})`(?:_({_NUM})(?![\dA-Za-z.#]))?"
)

#: 値がパラメータではなく**報告値**のマクロ。``MVW(m, v, name w)`` の ``w`` は TOPAS が
#: 計算して書き戻す重量分率で、入力値は使われない (格子を解放すると体積 ``v`` にも esd が付く)。
#: 持ち越し対象からも解放パラメータ数 (`refined_values_from_out`) からも外す。
# 引数の中の括弧 1 段 (``-nan(ind)``) も飲み込む — ``[^)]*`` だと発散した胞体積で残りが値に数えられる
_REPORTED_MACRO = re.compile(r"\bMVW\s*\((?:[^()]|\([^()]*\))*\)")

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
    text = _stripped_parameter_text(out_text)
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


#: 名前付きの値が**非有限**で書かれたもの (``name nan``` / ``name, -nan(ind)`_…`` / ``name 1.#QNAN0```)。
_NAMED_NONFINITE = re.compile(r"(?<![\w!@.#])([A-Za-z_]\w*)[ \t]*,?[ \t]*([^\s,`]+)`")


def diverged_names_from_out(out_text: str) -> frozenset[str]:
    """精密化したのに TOPAS が非有限の値を書いた名前 (#294: 発散を段を跨いで覚えておくため)。

    `named_refined_values_from_out` は非有限を拾わないので、発散した名前はそこから「無い」としか
    分からない — 後の段で凍結されると「解放していない固定値」に見えてしまう。発散の事実をここで拾う。
    """
    text = _stripped_parameter_text(out_text)
    return frozenset(
        name for name, token in _NAMED_NONFINITE.findall(text) if is_nonfinite_token(token)
    )


#: 精密化の印 (バッククォート) の付いた字句。値の位置の字句だけを取る (名前・括弧・区切りを含まない)。
#: 字句は ``(`` を含まない — ただし末尾の ``(ind)`` のような括弧 1 組は字句の一部 (``-nan(ind)``)。
#: ``CS_L(-nan(ind)``` をマクロ名ごと 1 つの字句と読まない。
_BACKTICKED_TOKEN = re.compile(r"(?<![^\s,(@])([^\s,`{}@()]+(?:\([^\s,`{}@()]*\))?)`")


def nonfinite_refined_count(out_text: str) -> int:
    """精密化したのに非有限で書かれた値の**個数** (名前の無い ``bkg @ … -nan(ind)``` も数える)。

    解放した母数の数 (`engine._metrics` の ``n_params``) は有限の値 (`refined_values_from_out`) と
    これの和 — 発散した母数を数えないと発散した fit の BIC の罰が小さくなる。
    """
    text = _stripped_parameter_text(out_text)
    return sum(1 for token in _BACKTICKED_TOKEN.findall(text) if is_nonfinite_token(token))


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


def finite_records(records: TopasRecords) -> TopasRecords:
    """発散した (値が NaN の) 記録を除いた `TopasRecords` — `parse_records` 以前の「欠け」の読み方。

    `parse_records` は発散した値を NaN で残す (結果では欠けと見分ける, #294)。値が無ければ出発値へ
    戻す読み手 (`backends.topas` の読み戻し) は、NaN を値として使わないようこれを通す。
    """
    return TopasRecords(
        scalars=dict(records.scalars),
        keyed={
            name: {key: pair for key, pair in rows.items() if math.isfinite(pair[0])}
            for name, rows in records.keyed.items()
        },
    )
