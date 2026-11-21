"""段の間の精密化値の持ち越し (#218) — 純関数。

TOPAS は精密化後、**INP そのものに精密化値を埋め込んだもの**を ``.out`` に書き戻す
(``a PbSO4_a 8.48`` → ``a PbSO4_a 8.482776`_0.000101``)。段階解放の次段は、この値から
始めなければならない。TOPAS の通常運用 (``.out`` を ``.inp`` にして続行) と同じ形である。

以前の engine は段ごとに `TopasDocument.render` から INP を作り直し、``.out`` を指標の
読み取りにしか使っていなかった。そのため「段階解放」が実際には**累積した解放フラグで、
毎段 CIF の出発値から解き直す**動作になっていた — 後段ほど多くのパラメータを遠い出発点から
同時に解くことになり、受理判定も別の軌跡どうしを比べ、revert も「直前の受理状態」に
戻っていなかった。GSAS 経路は gpx が値を持ち越すので、**同じレシピの意味がバックエンドで
違っていた**。

持ち越す経路は値の書かれ方で 3 つ:

==========================  =========================================  ==========================
値                          ``.out`` での形                             持ち越し先
==========================  =========================================  ==========================
名前付きパラメータ          ``name 8.48`_0.0001`` / ``name,-0.002`_…``  `TopasDocument.carried_values`
背景係数 (名前を付けられない) ``bkg @ 111.4`_1.0 13.5`_1.6 …``         `TopasHistogram.background_values`
球面調和の選択配向          係数を展開した ``… load sh_Cij_prm { … }``  str ブロックの追加行を置換
==========================  =========================================  ==========================

無名の ``@`` は持ち越せないので、`topas.flags` / `TopasDocument.render` は解放しうる値に
名前を付ける (``CS_L``/``Strain_L``/``Simple_Axial_Model`` と、結果出力時の固定サイト値)。
"""

from __future__ import annotations

import re
from typing import Sequence

from .flags import po_line_key
from .inp import TopasDocument, TopasHistogram
from .parse import (
    background_values_from_out,
    is_nonfinite_token,
    named_refined_values_from_out,
    spherical_harmonics_blocks_from_out,
)

__all__ = ["carry_refined_values", "po_coefficient_triples"]


def carry_refined_values(
    doc: TopasDocument, out_text: str
) -> "tuple[TopasDocument, tuple[str, ...]]":
    """受理した段の ``.out`` から精密化値を読み戻した文書を返す。

    解放フラグには触らない (値とフラグの分担は `TopasDocument.carried_values` を参照)。

    :returns: ``(文書, 警告)``。警告は**持ち越せなかったもの**の説明で、engine が段の note と
        ledger に残す (黙って出発値へ戻さない)。
    """
    warnings: list[str] = []

    carried = {**doc.carried_values, **named_refined_values_from_out(out_text)}

    histograms = list(doc.histograms)
    with_background = [i for i, hist in enumerate(histograms) if hist.background is not None]
    rows = background_values_from_out(out_text)
    if len(rows) != len(with_background):
        # 【位置で写すので数が合わなければ写さない】: どの bkg 行がどの xdd か決められない。
        #   別のヒストグラムの係数を入れるより、前段の値のまま進める方が安全。
        warnings.append(
            f"背景係数を持ち越せません: .out の bkg 行 {len(rows)} 本に対し"
            f"背景を持つヒストグラムが {len(with_background)} 本"
        )
    else:
        for index, row in zip(with_background, rows):
            if row is None:
                warnings.append(f"ヒストグラム {index} の背景係数を読めず持ち越せません")
                continue
            histograms[index] = histograms[index].with_updates(background_values=row)

    blocks = spherical_harmonics_blocks_from_out(out_text)
    # 【発散した係数のブロックは持ち越さない】 (#294): ブロックは .out の字句をそのまま次段の INP に
    #   するので、``-nan(ind)`` 等が入ると tc.exe が読めず、以降の全段が rwp=inf で revert される。
    #   名前付きの値 (非有限は拾わない) と同じく前段の行のまま進め、結果は `result_export.diverged`
    #   が NaN にする (前段の値を「精密化値」と名乗らない)。
    #   発散した係数だけを前段の値に戻し、同じブロックの有限の係数はこの段の精密化値で持ち越す。
    #   前段の値が無い (短い形のまま) なら、そのブロックは持ち越さない。
    previous = _current_po_lines(histograms)
    for name, line in list(blocks.items()):
        if not any(map(is_nonfinite_token, line.split())):
            continue
        patched = _patch_nonfinite_coefficients(line, previous.get(name))
        if patched is None:
            del blocks[name]
            # この段の有限の係数も持ち越さない — 残す行 (前段の行) に宣言の無い名前は行き先が無く
            #   毎段「行き先の無い持ち越し値」(#218 の名前ずれの印) になる。前段の行が宣言している
            #   名前は前段までの持ち越し値を残す (この段の値で上書きした分だけ前の値へ戻す)
            kept = {
                coefficient.lstrip("!")
                for _, coefficient, _ in po_coefficient_triples(previous.get(name) or "") or ()
            }
            for _, coefficient, _ in po_coefficient_triples(line) or ():
                bare = coefficient.lstrip("!")
                if bare in kept and bare in doc.carried_values:
                    carried[bare] = doc.carried_values[bare]
                else:
                    carried.pop(bare, None)
            warnings.append(
                f"選択配向の係数が発散: {name} (発散した係数を前段の有限の値に戻せないので持ち越しません)"
            )
        else:
            blocks[name] = patched
            warnings.append(f"選択配向の係数が発散: {name} (発散した係数は前段の値で持ち越します)")
    if blocks:
        histograms = [_with_expanded_harmonics(hist, blocks) for hist in histograms]

    return (
        doc.with_updates(histograms=tuple(histograms), carried_values=carried),
        tuple(warnings),
    )


def _with_expanded_harmonics(hist: TopasHistogram, blocks: "dict[str, str]") -> TopasHistogram:
    """str ブロックの ``PO_Spherical_Harmonics(name, …)`` 行を係数展開形へ置き換える。"""
    terms = dict(hist.phase_terms)
    for phase_name, term in terms.items():
        extras = []
        for line in term.extras:
            key = po_line_key(line)
            extras.append(blocks.get(key[0], line) if key else line)
        terms[phase_name] = term.with_updates(extras=tuple(extras))
    return hist.with_updates(phase_terms=terms)


_PO_COEFFICIENTS = re.compile(r"\{(.*)\}")


def _current_po_lines(histograms: "Sequence[TopasHistogram]") -> "dict[str, str]":
    """文書の選択配向の行 (名前 → 行)。発散した係数を前段の値へ戻すのに使う。"""
    lines: dict[str, str] = {}
    for hist in histograms:
        for term in hist.phase_terms.values():
            for line in term.extras:
                if key := po_line_key(line):
                    lines[key[0]] = line
    return lines


def po_coefficient_triples(line: str) -> "list[list[str]] | None":
    """係数展開形の ``{ <項> <名前> <値> … }`` を 3 つ組の列に。短い形 (係数が無い) なら None。"""
    match = _PO_COEFFICIENTS.search(line)
    if match is None:
        return None
    tokens = match.group(1).split()
    if len(tokens) % 3:
        return None
    return [tokens[k:k + 3] for k in range(0, len(tokens), 3)]


def _patch_nonfinite_coefficients(line: str, previous: "str | None") -> "str | None":
    """``line`` の非有限の係数を ``previous`` (前段の行) の同じ名前の値に戻した行。戻せなければ None。"""
    triples = po_coefficient_triples(line)
    before = po_coefficient_triples(previous) if previous else None
    if triples is None or before is None:
        return None
    old = {name.lstrip("!"): value for _, name, value in before}
    for triple in triples:
        if is_nonfinite_token(triple[2]):
            value = old.get(triple[1].lstrip("!"))
            if value is None or is_nonfinite_token(value):
                return None
            triple[2] = value
    head = line[: line.index("{") + 1]
    return f"{head} {' '.join(' '.join(t) for t in triples)} }} )"
