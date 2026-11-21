"""構造 CIF の正規化 (autorietveld.cif_normalize)。

Z-Rietveld などが書き出す checkCIF 準拠 (複数 ``data_`` ブロック・esd 付き数値・幾何パラメータ表) の CIF
は GSAS-II の CIF リーダが受け付けないことがある (空の ``data_global`` を先に拾う・validation error)。本
モジュールは CIF から**セル + 空間群 + 原子サイト**のみを抽出し、GSAS-II が確実に読める**単一 data ブロック
の最小 CIF** へ正規化する。numpy 非依存の純 text 処理で決定論的。

M9 教訓 (Jana→CIF は標準セッティング化が必須) と同型: 供給元 CIF の表現差を吸収し GSAS 取り込みを安定化。
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "Atom",
    "Structure",
    "coord_rounding_error",
    "normalize_cif_for_gsas",
    "read_structure_cif",
    "write_gsas_cif",
]

_B_TO_U = 1.0 / (8.0 * math.pi**2)


@dataclass(frozen=True)
class Atom:
    """原子サイト 1 個 (最小 CIF の 1 行)。🔵

    :param coord_error: x/y/z の**書かれた桁数**による丸め誤差の上限 (:func:`coord_rounding_error`)。
        `read_structure_cif` が CIF のトークンから埋める — 座標は float になるので、``0.333`` が
        1/3 の 3 桁表記だったことはここにしか残らない。特殊位置への吸着の許容差に使う
        (`site_symmetry.snap_to_special_position`)。コードで組んだ原子は ``None`` (= 既定の許容差)。
        比較・ハッシュには含めない (同じ座標を同じ原子とみなす従来の等価性を保つ)。
    """

    label: str
    type_symbol: str
    x: float
    y: float
    z: float
    occ: float
    uiso: float
    coord_error: "tuple[float, float, float] | None" = field(default=None, compare=False)


@dataclass(frozen=True)
class Structure:
    """最小構造 (セル + 空間群 + 原子)。🔵

    :param symops: 空間群対称操作の xyz 表記文字列 (Issue #48)。CIF に
        ``_space_group_symop_operation_xyz`` / ``_symmetry_equiv_pos_as_xyz`` ループが
        あれば保持し、正規化後も維持する。非標準セッティング (例: P21/n) では H-M 名だけでは
        GSAS-II が標準セッティング (P21/c) へ誤って正準化し座標を変換しないため、原子座標と
        symop が食い違って消滅則が崩れる。無ければ空タプル (H-M 名のみで正規化)。
    """

    a: float
    b: float
    c: float
    alpha: float
    beta: float
    gamma: float
    spacegroup_hm: str
    it_number: int | None
    atoms: tuple[Atom, ...]
    symops: tuple[str, ...] = ()


def coord_rounding_error(token: str) -> float:
    """座標トークンの丸め誤差の上限 (``0.3333`` → ``0.5e-4``)。

    小数 2 桁以下 (``0``・``0.5``・``0.25``) は**厳密値**として扱い 0 を返す — 1/2・1/4 を書く
    のに桁を省くのは普通で、それを ±0.005 の幅と読むと近くの一般位置を誤って吸着する。
    1/3 を 2 桁 (``0.33``) で書く CIF はこの規則では拾えない (既定の許容差 1e-4 のまま)。
    """
    match = re.fullmatch(r"[+-]?\d*\.(\d+)", re.sub(r"\(.*?\)", "", token))
    if match is None:
        return 0.0
    decimals = len(match.group(1))
    return 0.5 * 10.0 ** (-decimals) if decimals >= 3 else 0.0


def _coord_token(value: float, error: float | None) -> str:
    """座標を書く。読んだ CIF の桁数が分かっていれば**その桁数で** (桁を足さない)。

    `.5f` で書き直すと ``0.333`` が ``0.33300`` になり、特殊位置への吸着 (書かれた桁数を許容差に
    する) から見て「1/3 から 1e-3 ずれた一般位置」を名乗ってしまう。桁数を知らない原子
    (コードで組んだ原子・2 桁以下の厳密値) は従来どおり 5 桁。

    読んだ桁数で書くのは**値がその桁の表記のまま**のときだけ — ``replace(atom, x=精密化値)`` は
    ``coord_error`` を引き継ぐ (`claims.chemistry`) ので、動いた座標を読んだ桁数へ丸めない。
    """
    if error:
        decimals = round(-math.log10(2.0 * error))
        token = f"{value:.{decimals}f}"
        if float(token) == value:
            return token
    return f"{value:.5f}"


def _strip_esd(token: str) -> float:
    """``6.95976(2)`` / ``-0.2(19)`` の esd を捨てて float 化。"""
    return float(re.sub(r"\(.*?\)", "", token))


_CELL_TAGS = {
    "a": "_cell_length_a",
    "b": "_cell_length_b",
    "c": "_cell_length_c",
    "alpha": "_cell_angle_alpha",
    "beta": "_cell_angle_beta",
    "gamma": "_cell_angle_gamma",
}
_HM_TAGS = ("_space_group_name_H-M_alt", "_symmetry_space_group_name_H-M")
_IT_TAGS = ("_space_group_IT_number", "_symmetry_Int_Tables_number")
# 対称操作ループのタグ: 新 (_space_group_symop_*) / 旧 (_symmetry_equiv_pos_as_xyz) の両対応。
_SYMOP_XYZ_TAGS = ("_space_group_symop_operation_xyz", "_symmetry_equiv_pos_as_xyz")
_SYMOP_TAG_PREFIXES = ("_space_group_symop", "_symmetry_equiv_pos")


def _tokenize_cif_row(line: str) -> list[str]:
    """CIF の 1 データ行を引用符を尊重してトークン化する (単一引用符内の空白を保持)。"""
    return re.findall(r"'[^']*'|\"[^\"]*\"|\S+", line)


def _scalar(lines: list[str], tags: tuple[str, ...]) -> str | None:
    """指定タグ (複数候補) の最初のスカラ値を返す (引用符除去)。"""
    for ln in lines:
        parts = ln.split(None, 1)
        if len(parts) == 2 and parts[0] in tags:
            return parts[1].strip().strip("'\"")
    return None


def read_structure_cif(path: str | Path) -> Structure:
    """CIF からセル・空間群・原子サイトを読み :class:`Structure` を返す。🔵

    ``_atom_site_U_iso_or_equiv`` / ``_atom_site_B_iso_or_equiv`` の双方に対応 (B は U=B/8π² 換算)。
    占有率列が無ければ 1.0。type_symbol 列が無ければラベル先頭の英字を採る。

    Raises:
        ValueError: セル定数 / atom_site ループが読めないとき。
    """
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()

    cell: dict[str, float] = {}
    for ln in lines:
        parts = ln.split()
        if len(parts) >= 2:
            for name, tag in _CELL_TAGS.items():
                if parts[0] == tag:
                    cell.setdefault(name, _strip_esd(parts[1]))
    if set(cell) != set(_CELL_TAGS):
        raise ValueError(f"CIF にセル定数が不足しています: {sorted(set(_CELL_TAGS) - set(cell))}")

    hm = _scalar(lines, _HM_TAGS) or "P 1"
    it_raw = _scalar(lines, _IT_TAGS)
    it_number = int(float(it_raw)) if it_raw is not None else None

    atoms = _read_atom_loop(lines)
    if not atoms:
        raise ValueError("CIF から原子サイトを読めませんでした。")
    symops = _read_symop_loop(lines)
    return Structure(
        a=cell["a"], b=cell["b"], c=cell["c"],
        alpha=cell["alpha"], beta=cell["beta"], gamma=cell["gamma"],
        spacegroup_hm=hm, it_number=it_number, atoms=tuple(atoms),
        symops=symops,
    )


def _read_symop_loop(lines: list[str]) -> tuple[str, ...]:
    """空間群対称操作ループ (新旧タグ両対応) を読む。無ければ空タプル。🔵 Issue #48

    ``_space_group_symop_id`` のような付随列があっても、xyz 表記列だけを抽出する。
    値は単一/二重引用符で囲まれていても素のトークンでもよい (引用符は除去)。
    """
    tag_idx = next((i for i, ln in enumerate(lines) if ln.strip() in _SYMOP_XYZ_TAGS), None)
    if tag_idx is None:
        return ()
    start = tag_idx
    while start > 0 and lines[start - 1].strip().startswith(_SYMOP_TAG_PREFIXES):
        start -= 1
    tags: list[str] = []
    i = start
    while i < len(lines) and lines[i].strip().startswith(_SYMOP_TAG_PREFIXES):
        tags.append(lines[i].strip())
        i += 1
    xyz_tag = next(t for t in tags if t in _SYMOP_XYZ_TAGS)
    col = tags.index(xyz_tag)

    ops: list[str] = []
    for ln in lines[i:]:
        s = ln.strip()
        if not s:
            continue
        if s.startswith(("#", "loop_", "_", ";")):
            break
        row = _tokenize_cif_row(s)
        if len(row) <= col:
            continue
        ops.append(row[col].strip("'\""))
    return tuple(ops)


def _atom_loop_rows(
    lines: list[str],
) -> tuple[dict[str, int], list[tuple[int, list[str]]], list[int]]:
    """atom_site ループの (タグ → 列番号, [(行番号, トークン列)], 列不足で読み飛ばした行番号)。

    行番号は ``lines`` の添字 — 座標だけを書き換える側 (`special_positions`) が同じ行を
    引き当てられるように、読み手と書き換え手で同じ走査を共有する。列不足の行 (折り返された
    原子行) は読み手が拾えないので、書き換え手はそれを知って記録する必要がある。
    """
    label_idx = next((i for i, ln in enumerate(lines) if ln.strip() == "_atom_site_label"), None)
    if label_idx is None:
        raise ValueError("CIF に _atom_site_label ループが見つかりません。")
    start = label_idx
    while start > 0 and lines[start - 1].strip().startswith("_atom_site"):
        start -= 1
    tags: list[str] = []
    i = start
    while i < len(lines) and lines[i].strip().startswith("_atom_site"):
        tags.append(lines[i].strip())
        i += 1
    col = {t: k for k, t in enumerate(tags)}
    need = ("_atom_site_fract_x", "_atom_site_fract_y", "_atom_site_fract_z")
    if any(t not in col for t in need):
        raise ValueError("atom_site ループに分率座標列がありません。")

    rows: list[tuple[int, list[str]]] = []
    short: list[int] = []
    for k in range(i, len(lines)):
        s = lines[k].strip()
        # 空行はサイト行の区切りとして許容し読み飛ばす (一部 CIF ライタは行間に空行を挿む)。
        # ループ終端は構造トークン (loop_/_tag/#/;) でのみ判定する。
        if not s:
            continue
        if s.startswith(("#", "loop_", "_", ";")):
            break
        row = s.split()
        if len(row) < len(tags):
            short.append(k)
            continue
        rows.append((k, row))
    return col, rows, short


def _read_atom_loop(lines: list[str]) -> list[Atom]:
    """atom_site ループを走査し :class:`Atom` 列へ。"""
    col, rows, _ = _atom_loop_rows(lines)
    atoms: list[Atom] = []
    for _, row in rows:
        label = row[col["_atom_site_label"]]
        if "_atom_site_type_symbol" in col:
            tsym = row[col["_atom_site_type_symbol"]]
        else:
            m = re.match(r"[A-Za-z]+", label)
            tsym = m.group(0) if m else label
        occ = _strip_esd(row[col["_atom_site_occupancy"]]) if "_atom_site_occupancy" in col else 1.0
        if "_atom_site_U_iso_or_equiv" in col:
            uiso = _strip_esd(row[col["_atom_site_U_iso_or_equiv"]])
        elif "_atom_site_B_iso_or_equiv" in col:
            uiso = _strip_esd(row[col["_atom_site_B_iso_or_equiv"]]) * _B_TO_U
        else:
            uiso = 0.025
        atoms.append(
            Atom(
                label=label,
                type_symbol=tsym,
                x=_strip_esd(row[col["_atom_site_fract_x"]]),
                y=_strip_esd(row[col["_atom_site_fract_y"]]),
                z=_strip_esd(row[col["_atom_site_fract_z"]]),
                occ=occ,
                uiso=uiso,
                coord_error=tuple(  # type: ignore[arg-type]
                    coord_rounding_error(row[col[t]])
                    for t in ("_atom_site_fract_x", "_atom_site_fract_y", "_atom_site_fract_z")
                ),
            )
        )
    return atoms


def _su_token(value: float, su: "float | None", *, min_decimals: int = 0) -> "str | None":
    """``value(su)`` の結晶学の表記 (su の先頭が 1 なら 2 桁、それ以外は 1 桁)。su が無い・0 以下・
    非有限なら None (呼び出し側の既定の書式 — 0 は「対称で厳密に固定」で、括弧を付けない)。

    - su は**十進で四捨五入**する (``round()`` の偶数丸めも、2 進の ``floor(x+0.5)`` も、ちょうど
      半分の su を小さく書く — 不確かさを過小に報告しない)。丸めで 20 以上になったら 1 桁減らす
      (``0.0195`` → ``(20)`` でなく ``(2)``; ``(10)`` は 2 桁の規則のとおり残す)
    - ``min_decimals``: 値の小数の最小桁数 — 書き手は**常に**値ごとの従来の桁 (格子 6・座標 5・占有率 4・
      Uiso 5 — この PR 以前の固定書式) 以上で書く。su の桁に丸めると、決まりの悪い値が別の数に化ける
      (占有率 0.04(30) が ``0.0(3)`` = 0 で原子が消える・格子が ``8.48(5)`` に)。座標では特に:
      su の桁に丸めると一般位置の座標が特殊位置の値 (``0.3334(3)``・``0.250(2)``・``0.1250(3)``・
      ``0.5(3)``) に化け、GSAS-II の SytSym が特殊位置と読んで多重度が変わる。「特殊位置の近くか」の
      判定は格子 (n/12・n/8 …) と許容差の選び方で必ず取りこぼすので、判定せずに桁を保つ。su は同じ
      単位で書く (``0.33337(30)``・``0.48120(30000)`` — 3 桁以上の su も表記として正しい)。
      多重度の正しさを su の桁の慣習 (1〜2 桁) より優先する
    """
    from decimal import ROUND_HALF_UP, Decimal, localcontext

    if su is None or not math.isfinite(su) or su <= 0.0 or not math.isfinite(value):
        return None
    # 桁の大きな su (ほぼ決まらない値の 1e29 等) でも量子化できる精度で (既定 28 桁では
    #   InvalidOperation で相の CIF ごと失う)
    with localcontext() as context:
        context.prec = 400
        exact = Decimal(str(float(su)))  # numpy の float64 でも (repr は 'np.float64(…)' になる)
        exponent = exact.adjusted()
        def units_at(places: int) -> int:
            return int(exact.scaleb(places).quantize(Decimal(1), rounding=ROUND_HALF_UP))

        # 小数の桁は 0 以上 (su ≥ 10 は整数の位で書く: 12(25))
        digits = max(-exponent + (1 if exact.scaleb(-exponent) < 2 else 0), 0)
        units = units_at(digits)
        if units >= 20 and digits > 0 and units_at(digits - 1) < 20:
            digits -= 1
            units = units_at(digits)
        if digits < min_decimals:
            # 丸めた su をそのまま桁を足して書く (``0.0195`` → ``(2)`` → 4 桁で ``(200)``; 正確な su から
            #   数え直すと ``(195)`` になり、上の丸めの規則が消える)
            units *= 10 ** (min_decimals - digits)
            digits = min_decimals
        return f"{value:.{digits}f}({units})"


def write_gsas_cif(
    structure: Structure,
    out_path: str | Path,
    *,
    phase_name: str = "phase",
    cell_esd: "Sequence[float | None] | None" = None,
    atom_esd: "Mapping[str, Sequence[float | None]] | None" = None,
    comment: "str | None" = None,
) -> Path:
    """:class:`Structure` を GSAS-II が確実に読む単一ブロック最小 CIF へ書き出す。🔵

    :param comment: 先頭に置く CIF の注釈行 (``#`` から始まる 1 行; 書き手の印 — 回し直しで自分の
        書いたファイルだけを片付けるため)

    :param cell_esd: (a,b,c,α,β,γ) の標準不確かさ。与えると ``8.4821(1)`` の表記で書く (精密化後の
        構造の書き出し, #294 — esd を伴わない精密化値は出版できない)。None・0 (対称で固定) の項は値だけ
    :param atom_esd: 原子ラベル → (x, y, z, occ, Uiso) の標準不確かさ (同上)。読み手
        (`read_structure_cif`) は括弧を捨てて読む

    :raises DuplicateAtomLabelError: 原子ラベルが重複しているとき (**書き出す前に**止める)。
        正規化・重水素配置 (`deuterium`)・原子編集 (`cif_edit`) の共通の書き手なので、重複を
        作った/持ち込んだ場所で止まる。そのまま書くと GSAS・TOPAS とも精密化の前に拒否する
        (`model.check_unique_atom_labels`)。
    """
    from .model import check_unique_atom_labels

    check_unique_atom_labels(
        f"書き出す CIF {str(out_path)!r}",
        [at.label for at in structure.atoms],
        consequence="同名の原子はどちらの精密化エンジンでも区別できず、精密化の前に拒否されます",
    )
    sg = structure.spacegroup_hm
    cell_su = tuple(cell_esd or ()) + (None,) * 6
    cell_tags = ("length_a", "length_b", "length_c", "angle_alpha", "angle_beta", "angle_gamma")
    cell_values = (structure.a, structure.b, structure.c, structure.alpha, structure.beta, structure.gamma)
    lines = [comment] if comment else []
    lines.append(f"data_{re.sub(r'[^A-Za-z0-9_]', '_', phase_name)}")
    lines += [
        f"_cell_{tag} {_su_token(value, su, min_decimals=6) or f'{value:.6f}'}"
        for tag, value, su in zip(cell_tags, cell_values, cell_su)
    ]
    lines.append(f'_symmetry_space_group_name_H-M "{sg}"')
    if structure.symops:
        # Issue #48: symop ループを保存し、非標準セッティング (例: P21/n) で GSAS-II が
        # H-M 名だけを見て標準セッティング (P21/c) へ誤って正準化し座標を変換しない事態を防ぐ。
        # ⚠ _symmetry_Int_Tables_number は書かない: IT 番号があると GSAS-II が標準セッティング
        # (P21/c) を強制し、ループ内の非標準 n-glide 操作と食い違って CIF 全体を拒否する
        # ("Symmetry element ... not matched in GSAS-II setting")。symop が対称性を完全に定義する
        # ので IT 番号は不要。symop が無いときのみ IT 番号を書く (従来挙動)。
        lines += ["loop_", " _space_group_symop_operation_xyz"]
        lines += [f" '{op}'" for op in structure.symops]
    elif structure.it_number is not None:
        lines.append(f"_symmetry_Int_Tables_number {structure.it_number}")
    lines += [
        "loop_",
        " _atom_site_label",
        " _atom_site_type_symbol",
        " _atom_site_fract_x",
        " _atom_site_fract_y",
        " _atom_site_fract_z",
        " _atom_site_occupancy",
        " _atom_site_U_iso_or_equiv",
    ]
    for at in structure.atoms:
        su = tuple((atom_esd or {}).get(at.label) or ()) + (None,) * 5
        x, y, z = (
            _su_token(value, su[k], min_decimals=5)
            or _coord_token(value, None if at.coord_error is None else at.coord_error[k])
            for k, value in enumerate((at.x, at.y, at.z))
        )
        occ = _su_token(at.occ, su[3], min_decimals=4) or f"{at.occ:.4f}"
        uiso = _su_token(at.uiso, su[4], min_decimals=5) or f"{at.uiso:.5f}"
        lines.append(f"{at.label} {at.type_symbol} {x} {y} {z} {occ} {uiso}")
    out = Path(out_path)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def normalize_cif_for_gsas(
    in_path: str | Path, out_path: str | Path, *, phase_name: str = "phase"
) -> Path:
    """供給元 CIF を GSAS-II 向け最小 CIF へ正規化して書き出す (read+write の合成)。🔵"""
    return write_gsas_cif(read_structure_cif(in_path), out_path, phase_name=phase_name)
