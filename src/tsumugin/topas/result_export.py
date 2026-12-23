"""TOPAS 経路の結果に GSAS 経路なら入る値を載せる (#294)。

``run_topas_rietveld`` の結果には、精密化後の構造 (CIF)・装置プロファイル (TCHZ と軸発散)・
計算パターン (Ycalc と相ごとの寄与) が無かった。値はどれも TOPAS が出していた (``.out`` /
tc.exe の出力) ので、ここで結果の語彙へ写す。

===================  ==============================================  =========================
結果の欄              出どころ                                          GSAS 経路との対応
===================  ==============================================  =========================
``hist_profile``     最終文書の ``TCHZ_Peak_Type`` (持ち越し値が優先)   ``Instrument Parameters``
                     → GSAS の U,V,W,X,Y と単位へ戻す; 軸発散は          (同じキー・同じ単位)
                     ``Simple_Axial_Model`` [mm] (GSAS の SH/L とは別物)
``exported_cifs``    結果に載せた格子・座標・占有率・Uiso              ``export_cif_dir``
``fit_pattern_paths`` 最後に受理した段の ``xdd_out`` / ``phase_out_X``   .gpx の Ycalc
===================  ==============================================  =========================

**計算パターンは精密化の run そのものに書かせる**: 最終値で ``iters 0`` の評価 run を足すと
フレームごとに tc.exe が 1 回増え、値も ``.out`` の丸め (座標は 5 桁) を経たものになる。段ごとに
**段番号の付いた名前**で出力行を描き (`with_pattern_outputs`)、最後に受理した段の出力だけを 1 度
まとめ、残りの段の出力を消す (`collect_pattern_outputs`)。段の間でファイルを動かさないので、
途中の失敗が別の段の出力を巻き込まない。
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Mapping, Sequence

from ..autorietveld.model import AXIAL_PROFILE_KEY, PhaseSpec
from .inp import PhaseHistogramTerms, TopasDocument
from .instrument import gsas_cw_profile_to_tchz, tchz_to_gsas_cw_profile
from .parse import _NUM, named_refined_esds_from_out

__all__ = [
    "AXIAL_KEY",
    "collect_pattern_outputs",
    "discard_pattern_outputs",
    "export_refined_cifs",
    "is_fixed_zero_line",
    "profile_maps",
    "source_symops",
    "width_size_bounds_nm",
    "with_pattern_outputs",
]

#: 軸発散のキー (`autorietveld.model.AXIAL_PROFILE_KEY`)。TOPAS の ``Simple_Axial_Model`` は
#: **フィラメント長 [mm]** で、GSAS の ``SH/L`` (無次元の (S+H)/L) とは量が違う — ``SH/L`` と
#: 名乗ると GSAS の装置ファイルへ誤って渡る。
AXIAL_KEY = AXIAL_PROFILE_KEY

_RAW_PREFIX = "ycalc_"
_FIT_NAME = "fit_h{index}.txt"


# ---------------------------------------------------------------- 計算パターン


def _raw_xdd(stage: int, index: int) -> str:
    return f"{_RAW_PREFIX}s{stage}_h{index}.txt"


def _raw_phase(stage: int, index: int, phase_index: int) -> str:
    return f"{_RAW_PREFIX}s{stage}_h{index}_p{phase_index}.txt"


def with_pattern_outputs(doc: TopasDocument, stage: int) -> TopasDocument:
    """段 ``stage`` の計算パターンの出力行を足した**描画用**の文書を返す (持ち越しの対象の文書は
    変えない)。

    ⚠ **出力行の後ろの ``Out()`` はその出力のレコードになる** (実 tc.exe で実測: ``phase_out_X``
    の後ろに置いた構造の ``Out`` が相のファイルへ**点ごとに** 6000 回書かれ、results.txt から
    消えた)。出力行の後で ``out "<results>" append`` に戻す。先頭ヒストグラムの ``xdd_out`` は
    ``out "<results>"`` の宣言より前に描かれるので戻さない (宣言そのものが戻す)。描画の順序が
    変わったら `tests/topas/test_result_export.py` の歯止めが落ちる。
    """
    restore = (f'out "{doc.results_path}" append',) if doc.results_path else ()
    histograms = []
    for index, hist in enumerate(doc.histograms):
        xdd = (
            f'xdd_out "{_raw_xdd(stage, index)}" load out_record out_fmt out_eqn '
            '{ "%.0f" = Xi; "\\t%.8g" = X; "\\t%.8g" = Yobs; "\\t%.8g" = Ycalc; '
            '"\\t%.10g\\n" = Get(weighting); }'
        )
        extras = (*hist.extras, xdd, *(restore if index > 0 else ()))
        terms = dict(hist.phase_terms)
        for phase_index, phase in enumerate(doc.phases):
            term = terms.get(phase.phase_name, PhaseHistogramTerms())
            line = (
                f'phase_out_X "{_raw_phase(stage, index, phase_index)}" '
                'load out_record out_fmt out_eqn { "%.0f" = Xi; "\\t%.8g\\n" = Get(phase_ycalc); }'
            )
            terms[phase.phase_name] = term.with_updates(extras=(*term.extras, line, *restore))
        histograms.append(hist.with_updates(extras=extras, phase_terms=terms))
    return doc.with_updates(histograms=tuple(histograms))


def discard_pattern_outputs(workdir: Path) -> None:
    """段の生の出力を全て消す (成果物の複製に乗せない)。消せないファイルは放っておく
    (後始末の失敗でフィットを落とさない)。"""
    for path in Path(workdir).glob(f"{_RAW_PREFIX}*.txt"):
        try:
            path.unlink()
        except OSError:
            pass


#: C ランタイム (MSVC の printf; tc.exe) の非有限の綴り — Python の float() は読めない。
_NONFINITE_TOKEN = re.compile(r"[-+]?(?:nan(?:\(\w*\))?|inf(?:inity)?|\d\.#[A-Za-z]+\d*)", re.IGNORECASE)


def _token_value(token: str) -> float:
    """数の字句を float に。MSVC の非有限の綴り (``-nan(ind)``・``1.#QNAN`` …) は NaN。読めなければ ValueError。"""
    try:
        return float(token)
    except ValueError:
        if _NONFINITE_TOKEN.fullmatch(token):
            return math.nan
        raise


def _read_rows(path: Path, width: int) -> "dict[int, tuple[float, ...]]":
    """``Xi`` → 値の列。点の番号が読めない行は飛ばす。

    **非有限の値は NaN のまま残す** (捨てない): 捨てるとその点の相の寄与が「範囲外 = 0」と
    区別できなくなり、相の強度が ``ycalc_nonphase`` (背景の列) へ黙って移る。NaN は書いた
    ファイルでも NaN で、読み手に「この点は値が無い」と見える。
    """
    rows: dict[int, tuple[float, ...]] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        tokens = line.split()
        if len(tokens) != width + 1:
            continue
        try:
            xi = float(tokens[0])
            values = tuple(_token_value(token) for token in tokens[1:])
        except ValueError:
            continue
        if not math.isfinite(xi):
            continue  # 点の番号が無い行は位置を決められない
        rows[int(xi)] = tuple(value if math.isfinite(value) else math.nan for value in values)
    return rows


#: 計算パターンの先頭行 (見出し) の頭 — 書き手の印を兼ねる (`is_own_output`)。
_FIT_HEADER_HEAD = "#x" + "\t" + "yobs"
#: 成果物の中に書く精密化後の CIF の先頭の注釈 (書き手の印)。
OWN_CIF_MARK = "# tsumugin: refined structure from TOPAS (#294)"


def is_own_output(path: "str | Path") -> bool:
    """このモジュールが書いた計算パターン / CIF か (先頭行で見る; 読めなければ偽)。

    同じ ``keep_project`` を回し直したときの片付けが、利用者が置いた同名のファイル
    (別のプログラムの ``fit_h0.txt``・手で書いた ``refined_X.cif``) を消さないための判定。
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            first = handle.readline().rstrip("\r\n")
    except OSError:
        return False
    return first == OWN_CIF_MARK or first.startswith(_FIT_HEADER_HEAD)


def collect_pattern_outputs(workdir: Path, doc: TopasDocument, stage: int) -> "tuple[str, ...]":
    """段 ``stage`` (最後に受理した段) の出力を ``fit_h<i>.txt`` へまとめる。

    相の寄与は相の x 範囲だけ書かれるので、範囲外は 0 (その点の寄与は実際に 0)。**例外でも**
    段の生の出力は全て消し (成果物の複製に乗せない)、まとめ終えていない ``fit_h<i>.txt`` も残さない
    (1 本でも欠けたら空 — ヒストグラム順の索引がずれる歯抜けを返さない)。

    :returns: 書いたファイルのパス (ヒストグラム順)
    """
    work = Path(workdir)
    written: list[Path] = []
    complete = False
    try:
        for index in range(len(doc.histograms)):
            xdd_path = work / _raw_xdd(stage, index)
            phase_paths = [
                work / _raw_phase(stage, index, k) for k in range(len(doc.phases))
            ]
            missing = [p.name for p in (xdd_path, *phase_paths) if not p.is_file()]
            if missing:
                # 黙って空にしない — 理由は呼び出し側 (`engine._pattern_io`) が ledger に残す
                raise FileNotFoundError(f"tc.exe が計算パターンを書いていません: {missing}")
            pattern = _read_rows(xdd_path, 4)
            phases = [_read_rows(path, 1) for path in phase_paths]
            header = ["x", "yobs", "ycalc", "ydiff", "weight", "ycalc_nonphase"] + [
                f"ycalc[{phase.phase_name}]" for phase in doc.phases
            ]
            lines = ["#" + "\t".join(header)]
            for xi in sorted(pattern):
                x, yobs, ycalc, weight = pattern[xi]
                contributions = [rows[xi][0] if xi in rows else 0.0 for rows in phases]
                values = (x, yobs, ycalc, yobs - ycalc, weight, ycalc - sum(contributions),
                          *contributions)
                lines.append("\t".join(f"{value:.10g}" for value in values))
            target = work / _FIT_NAME.format(index=index)
            written.append(target)
            target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        complete = True
        return tuple(str(path) for path in written)
    finally:
        discard_pattern_outputs(work)
        if not complete:
            for path in written:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass


# ---------------------------------------------------------------- 装置プロファイル


_TCHZ_ARG = re.compile(rf"(!?)(pk([uvwzxy])\d+\w*)\s*,\s*({_NUM})")
_AXIAL = re.compile(rf"Simple_Axial_Model\(\s*(!?)(\w+)\s*,\s*({_NUM})\s*\)")
_ZERO_DECL = re.compile(rf"^prm (!?)(ze(\d+)) ({_NUM})")
_ZERO_CONST = re.compile(rf"^th2_offset = ({_NUM});$")


def is_fixed_zero_line(line: str) -> bool:
    """``line`` が固定ゼロ点の行 (``th2_offset = <定数>;``, `HistogramSpec.fixed_zero_deg`) か。"""
    return _ZERO_CONST.match(line.strip()) is not None


def _tchz_entries(
    peak_type: str, carried: "Mapping[str, float]", esds: "Mapping[str, float | None]"
) -> "dict[str, tuple[float, bool, float | None]]":
    """``TCHZ_Peak_Type`` 行 → GSAS のキー → (値, 解放したか, esd)。TCHZ でなければ空。

    ``z`` は GSAS に対応物が無いので載せない。換算は線形 (係数倍) なので esd も同じ関数で戻す。
    """
    entries: dict[str, "tuple[float, bool, float | None]"] = {}
    for frozen, name, key, literal in _TCHZ_ARG.findall(peak_type):
        converted = tchz_to_gsas_cw_profile({key: float(carried.get(name, float(literal)))})
        if not converted:
            continue  # z
        ((gsas_key, value),) = converted.items()
        free = not frozen
        esd = esds.get(name) if free else None
        entries[gsas_key] = (
            value,
            free,
            tchz_to_gsas_cw_profile({key: abs(esd)})[gsas_key] if esd is not None else None,
        )
    return entries


def profile_maps(
    doc: TopasDocument, out_text: str
) -> "tuple[tuple[dict[str, float], ...], tuple[dict[str, bool], ...], tuple[dict[str, float | None], ...], dict[str, dict[str, dict[str, float]]]]":
    """``(hist_profile, hist_profile_refined, hist_profile_esd, phase_profile)`` を返す。

    ゼロ点 [°2θ] (``prm ze<i>`` か固定の ``th2_offset = 値;``)・軸発散・TCHZ。TOF のゼロ点は
    載せない (``t0`` は別の量)。値は最終文書 (持ち越し済み) から読む — 解放したものは精密化値、
    固定したものは固定値。解放の印は最終文書の ``!`` の有無、esd は最後に受理した run の
    ``.out`` (GSAS と同じ 2 状態: 正の su / ``None``)。ゼロ点の値は系列の固定値
    (`HistogramSpec.fixed_zero_deg`) へそのまま渡せる単位。

    :param out_text: 最後に受理した run の ``.out`` ("" = 受理した run が無い → esd は全て None)
    """
    carried = doc.carried_values
    esds = named_refined_esds_from_out(out_text) if out_text else {}
    profiles: list[dict[str, float]] = []
    refined_rows: list[dict[str, bool]] = []
    esd_rows: list[dict[str, "float | None"]] = []
    per_phase: dict[str, dict[str, dict[str, float]]] = {}
    for index, hist in enumerate(doc.histograms):
        entries: dict[str, "tuple[float, bool, float | None]"] = {}
        for line in hist.preamble:
            stripped = line.strip()
            if (decl := _ZERO_DECL.match(stripped)) and int(decl.group(3)) == index:
                free = not decl.group(1)
                name = decl.group(2)
                entries["Zero"] = (
                    float(carried.get(name, float(decl.group(4)))),
                    free,
                    esds.get(name) if free else None,
                )
            elif const := _ZERO_CONST.match(stripped):
                entries["Zero"] = (float(const.group(1)), False, None)
            elif axial := _AXIAL.search(stripped):
                free = not axial.group(1)
                name = axial.group(2)
                entries[AXIAL_KEY] = (
                    float(carried.get(name, float(axial.group(3)))),
                    free,
                    esds.get(name) if free else None,
                )
        phase_entries = {
            phase.phase_name: _tchz_entries(
                (hist.phase_terms.get(phase.phase_name) or PhaseHistogramTerms()).peak_type or "",
                carried,
                esds,
            )
            for phase in doc.phases
        }
        for name, found in phase_entries.items():
            if found:
                per_phase.setdefault(name, {})[f"h{index}"] = {
                    k: v for k, (v, _, _) in found.items()
                }
        distinct = {tuple(sorted(found.items())) for found in phase_entries.values()}
        if len(distinct) == 1 and all(phase_entries.values()):
            # 【全相で同じときだけヒストグラムの値と名乗る】: 単相、または解放していない (種のまま)。
            #   TCHZ を持たない相が 1 つでもあれば名乗らない (残りの相の値をヒストグラムの値にしない)。
            entries.update(next(iter(phase_entries.values())))
        profiles.append({k: v for k, (v, _, _) in entries.items()})
        refined_rows.append({k: free for k, (_, free, _) in entries.items()})
        esd_rows.append({k: err for k, (_, _, err) in entries.items()})
    return tuple(profiles), tuple(refined_rows), tuple(esd_rows), per_phase


def width_size_bounds_nm(
    phase_profile: "Mapping[str, Mapping[str, Mapping[str, float]]]",
    spans: "Sequence[tuple[float, float] | None]",
    wavelengths: "Sequence[float | None]",
) -> "dict[str, dict[str, float]]":
    """相名 → ``"h<索引>"`` → **幅を全部サイズのせいにしたとき**の結晶子サイズ [nm] = 真の値の下限。

    装置と歪みの広がりを引いていないので、結晶子サイズとして引用する量ではない。「幅が数 nm 相当」
    = 背景の山を吸った相を見つけるため (`insitu.anchor.admissibility`) に使う: 既定の段列は
    サイズを解かない (TCHZ と縮退する) ので、これが無いとその検査に入力が無い。測定範囲の
    数点で幅を見て最大を採る (どの角度の値も下限なので、最大が最も締まった下限)。
    """
    out: dict[str, dict[str, float]] = {}
    for name, per_hist in phase_profile.items():
        for key, profile in per_hist.items():
            index = int(key[1:])
            span, wavelength = spans[index], wavelengths[index]
            if span is None or wavelength is None:
                continue
            tchz = gsas_cw_profile_to_tchz(profile)
            best = 0.0
            for step in range(5):
                theta = math.radians((span[0] + (span[1] - span[0]) * step / 4) / 2)
                if not 0.0 < theta < math.pi / 2:
                    continue
                tan, cos = math.tan(theta), math.cos(theta)
                gauss2 = abs(
                    tchz.get("u", 0.0) * tan * tan + tchz.get("v", 0.0) * tan + tchz.get("w", 0.0)
                )
                lorentz = abs(tchz.get("x", 0.0) * tan + tchz.get("y", 0.0) / cos)
                fwhm = 0.5346 * lorentz + math.sqrt(0.2166 * lorentz**2 + gauss2)
                if fwhm > 0.0:
                    # ``CS_L`` と同じ定義 (形状因子 1): 幅 [rad] = λ / (L·cosθ)
                    best = max(best, 0.1 * wavelength / (math.radians(fwhm) * cos))
            if best > 0.0:
                out.setdefault(name, {})[key] = best
    return out


# ---------------------------------------------------------------- 精密化後の構造 (CIF)


def source_symops(structure: object) -> "tuple[str, tuple[str, ...]]":
    """相の ``(TOPAS の空間群記号, 対称操作)`` — **精密化 (`engine._build_document`) と CIF の
    書き出しが共有する唯一の供給元**。CIF の操作があればそれ、無ければ TOPAS の ``Sg/`` から補完
    (`symmetry.ensure_symops`)。両者が別々に決めると、書き出した CIF の操作が精密化に使った操作と
    黙って食い違う (Issue #48 の設定の取り違え)。
    """
    from .structure import to_topas_spacegroup
    from .symmetry import ensure_symops

    # 原点の選択が 2 通りある群 (#293) は CIF の対称操作ループから設定を決める — ``symops`` を渡さないと
    # 記号だけの CIF と同じ扱いになり、精密化と書き出しの両方で原点を取り違える。
    sg = to_topas_spacegroup(  # type: ignore[attr-defined]
        structure.spacegroup_hm, structure.it_number, symops=structure.symops,  # type: ignore[attr-defined]
    )
    return sg, ensure_symops(sg, structure.symops)  # type: ignore[attr-defined]


def export_refined_cifs(
    directory: "str | Path",
    specs: Sequence[PhaseSpec],
    doc: TopasDocument,
    *,
    refined_cells: "Mapping[str, Sequence[float]]",
    atom_coords: "Mapping[str, Mapping[str, Sequence[float]]]",
    atom_occupancy: "Mapping[str, Mapping[str, float]]",
    atom_uiso: "Mapping[str, Mapping[str, float]]",
    ledger: object | None = None,
    stem_prefix: str = "",
    overwrite: bool = False,
) -> dict[str, str]:
    """相ごとに精密化後の CIF を書く (相名 → パス)。**結果に載せた値**を書く。

    :param overwrite: True = 名前を相で決めて上書きする (成果物の中; 回し直しで古い CIF を残さない)。
        False = 既存ファイルを上書きせず ``-1`` … を付ける (``export_cif_dir``; GSAS と同じ)

    空間群・元素は入力 CIF のまま (P1 に展開しない)。**対称操作は TOPAS が精密化に使ったもの**
    (`source_symops`: CIF に無ければ ``Sg/`` から補完した操作) を書く — H-M 名だけの CIF
    を書くと、読み手 (GSAS-II) が非標準設定を標準設定へ正準化し、座標と食い違う (Issue #48)。
    値が 1 つでも欠けた相は書かず ledger ``m12_cif_export_error`` に残す (入力 CIF の値で埋めて
    「精密化後」と名乗らない)。書き出しの失敗はフィットを落とさない (GSAS 経路と同じ規律; 台帳の
    行は TOPAS の他の行と同じ ``m12_`` 接頭辞 — GSAS は ``m7_cif_export_error``)。
    """
    import tempfile
    from dataclasses import replace

    from ..autorietveld.cif_normalize import Atom, read_structure_cif, write_gsas_cif
    from ..gpxstore import sanitize_label

    out_dir = Path(directory)
    exported: dict[str, str] = {}

    def fail(phase: "str | None", error: str) -> None:
        if ledger is not None:
            ledger.append("m12_cif_export_error", {"phase": phase, "error": error[:200]})  # type: ignore[attr-defined]

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001 — ディレクトリが作れなくてもフィットは落とさない
        fail(None, repr(exc))
        return exported
    phases = {phase.phase_name: phase for phase in doc.phases}
    used: set[str] = set()  # この run が成果物の中に書いた名前 (小文字; Windows は大文字小文字を区別しない)
    for spec in specs:
        name = spec.phase_name
        tmp: "Path | None" = None
        try:
            phase = phases[name]
            source = read_structure_cif(spec.structure_path)
            by_label = {atom.label: atom for atom in source.atoms}
            cell = refined_cells.get(name)
            if cell is None or len(cell) < 6:
                raise ValueError("精密化後の格子が無い")
            atoms = []
            for site in phase.sites:
                label = site.label
                xyz = atom_coords.get(name, {}).get(label)
                occ = atom_occupancy.get(name, {}).get(label)
                uiso = atom_uiso.get(name, {}).get(label)
                if xyz is None or occ is None or uiso is None:
                    raise ValueError(f"原子 {label} の精密化後の値が揃わない")
                origin = by_label.get(label)
                atoms.append(Atom(
                    label=label,
                    type_symbol=origin.type_symbol if origin is not None else site.element,
                    x=float(xyz[0]), y=float(xyz[1]), z=float(xyz[2]),
                    occ=float(occ), uiso=float(uiso),
                    # 入力 CIF と同じ値の座標だけ入力の桁数で書く (`_coord_token`)。TOPAS は特殊位置へ
                    #   吸着した値 (1/3 → 0.33333333) を返すので、4 桁の 0.3333 だった座標も 5 桁の
                    #   0.33333 で書かれる (桁を減らして 1/3 から遠ざけることはない)。
                    coord_error=origin.coord_error if origin is not None else None,
                ))
            structure = replace(
                source,
                a=float(cell[0]), b=float(cell[1]), c=float(cell[2]),
                alpha=float(cell[3]), beta=float(cell[4]), gamma=float(cell[5]),
                atoms=tuple(atoms),
                # 精密化と同じ供給元 (`engine._build_document` も `source_symops` を使う)。
                symops=source_symops(source)[1],
            )
            # 一時ファイルに書いてから改名する (書きかけの CIF を正規の名前で残さない)。一時名は
            #   書き手ごとに一意 (並行して同じ置き場所へ書く fit と取り合わない)。
            fd, tmp_name = tempfile.mkstemp(prefix=".refined-", suffix=".cif.partial", dir=out_dir)
            os.close(fd)
            tmp = Path(tmp_name)
            write_gsas_cif(structure, tmp, phase_name=name)
            if overwrite:
                # 成果物の中: 先頭に書き手の印 (回し直しの片付けが利用者のファイルと見分ける)
                tmp.write_text(OWN_CIF_MARK + "\n" + tmp.read_text(encoding="utf-8"), encoding="utf-8")
                # 名前は相で決まり、同じプロジェクトを回し直したら上書きする (古い run の CIF が
                #   新しい INP/.out の横に残らない)。ただしこの run の別の相と同じ名前に畳まれたら
                #   (`sanitize_label` は記号・非 ASCII を潰す) ``-1`` … を付け、利用者の同名ファイル
                #   (印なし) は上書きしない
                safe = sanitize_label(name)
                n = 0
                while True:
                    path = out_dir / f"{stem_prefix}{safe}{'' if n == 0 else f'-{n}'}.cif"
                    if path.name.lower() not in used and (
                        not path.exists() or is_own_output(path)
                    ):
                        break
                    n += 1
                tmp.replace(path)
                used.add(path.name.lower())
            else:
                path = _claim(out_dir, f"{stem_prefix}{name}", tmp)
            exported[name] = str(path)
        except Exception as exc:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
            fail(name, f"{type(exc).__name__}: {exc}")
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass  # 掴まれた一時ファイルの後始末の失敗でフィットを落とさない
    return exported


def _claim(directory: Path, stem: str, tmp: Path) -> Path:
    """``tmp`` を上書きしない名前へ移す (GSAS 経路の ``export_cif_dir`` と同じ名前の付け方 —
    `gpxstore.unique_path`: 同じ相は同じ名前・``-1`` …)。

    「空いているか見てから書く」は並行する fit (マルチスタートの並列実行) が同じ名前を選び
    互いに上書きする。名前の確保をファイルの排他作成 (``x``) で原子的に行い、取られていたら
    次の番号へ進む。
    """
    from ..gpxstore import unique_path

    while True:
        candidate = unique_path(directory, stem, ".cif")
        try:
            with open(candidate, "x", encoding="utf-8"):
                pass
        except FileExistsError:
            continue  # 見てから確保するまでの間に取られた
        try:
            tmp.replace(candidate)
        except OSError:
            try:
                candidate.unlink()  # 確保した空のファイルを残さない
            except OSError:
                pass
            raise
        return candidate
