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

import itertools
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from ..autorietveld.cif_normalize import Structure
from ..autorietveld.model import AXIAL_PROFILE_KEY, PhaseSpec, is_finite_cell
from .inp import PhaseHistogramTerms, TopasDocument, TopasPhase
from .instrument import tchz_to_gsas_cw_profile
from ..gpxstore import candidate_paths, publish_to, publish_written, unlink_quietly
from .parse import _NUM, token_value

__all__ = [
    "OWN_CIF_MARK",
    "collect_pattern_outputs",
    "ProfileMaps",
    "discard_pattern_outputs",
    "diverged",
    "export_refined_cifs",
    "is_own_output",
    "is_pattern_name",
    "profile_maps",
    "source_symops",
    "stale_outputs",
    "with_pattern_outputs",
]

_RAW_PREFIX = "ycalc_"
_FIT_PREFIX = "fit_h"
_FIT_NAME = _FIT_PREFIX + "{index}.txt"
#: 成果物の中に書く精密化後の CIF の名前の接頭辞 (``refined_<相>[-<数>].cif``)。
_CIF_STEM = "refined_"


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
                'load out_record out_fmt out_eqn '
                '{ "%.0f" = Xi; "\\t%.8g" = X; "\\t%.8g\\n" = Get(phase_ycalc); }'
            )
            terms[phase.phase_name] = term.with_updates(extras=(*term.extras, line, *restore))
        histograms.append(hist.with_updates(extras=extras, phase_terms=terms))
    return doc.with_updates(histograms=tuple(histograms))


def discard_pattern_outputs(workdir: Path, keep_stage: "int | None" = None) -> None:
    """段の生の出力を消す (成果物の複製に乗せない)。``keep_stage`` の段 (最後に受理した段) の分は
    残す — 段のループの中で revert した段・置き換わった段の分をその都度消し、作業ディレクトリに
    1 段分しか溜めない。消せないファイルは放っておく (後始末の失敗でフィットを落とさない)。"""
    keep = f"{_RAW_PREFIX}s{keep_stage}_" if keep_stage is not None else None
    for path in Path(workdir).glob(f"{_RAW_PREFIX}*.txt"):
        if keep is not None and path.name.startswith(keep):
            continue
        unlink_quietly(path)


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
        xi = token_value(tokens[0])
        if xi is None or not math.isfinite(xi):
            continue  # 点の番号が無い行は位置を決められない
        values = [token_value(token) for token in tokens[1:]]
        if any(value is None for value in values):
            continue  # 数でない字句 (壊れた行)
        rows[int(xi)] = tuple(
            value if value is not None and math.isfinite(value) else math.nan for value in values
        )
    return rows


def _check_same_grid(
    pattern: "Mapping[int, tuple[float, ...]]",
    rows: "Mapping[int, tuple[float, ...]]",
    name: str,
) -> None:
    """相の寄与を点の番号 (Xi) でヒストグラムの行に繋ぐ前に、同じ点を指しているかを X で確かめる。

    相の出力が観測点でなく計算格子 (``x_calculation_step``) を歩く構成があれば、Xi が同じでも別の
    2θ/TOF を指し、相の列が観測とずれる (しかも例外にならない)。ずれていたら繋がない。
    """
    for xi, (x, _) in rows.items():
        expected = pattern.get(xi)
        # 観測に無い点・X が読めない点は「同じ点」と確かめられない — 黙って飛ばすと、その行の強度が
        #   相の列から抜けて ycalc_nonphase へ移る (別の格子を歩く出力の典型)
        if expected is None or not (math.isfinite(x) and math.isfinite(expected[0])):
            raise ValueError(
                f"{name} の点 {xi} (X={x:g}) をヒストグラムの点と照合できません"
                " (観測に無い点か X が非有限) — 相の寄与を観測の点へ繋げません"
            )
        tolerance = 1e-6 * max(1.0, abs(expected[0]))
        if abs(x - expected[0]) > tolerance:
            raise ValueError(
                f"{name} の点 {xi} の X={x:g} がヒストグラムの X={expected[0]:g} と合いません"
                " (相の出力が別の格子を歩いている) — 相の寄与を観測の点へ繋げません"
            )


#: 計算パターンのファイルの固定の列 (この後に相ごとの ``ycalc[<相>]``)。
_FIT_COLUMNS = ("x", "yobs", "ycalc", "ydiff", "weight", "ycalc_nonphase")
#: TOPAS 経路が書く精密化後の CIF の先頭の注釈 (書き手の印)。
OWN_CIF_MARK = "# tsumugin: refined structure from TOPAS (#294)"
#: この書き手が成果物の中に書くファイルの名前の形 (`_FIT_NAME` / ``refined_<相>[-<数>].cif``)。
_OWN_NAME = re.compile(
    rf"{re.escape(_FIT_PREFIX)}\d+\.txt|{re.escape(_CIF_STEM)}.*\.cif", re.IGNORECASE
)


def is_pattern_name(name: str) -> bool:
    """この書き手の計算パターンの名前 (``fit_h<数>.txt``) か — 名前の形の唯一の定義 (`_FIT_PREFIX`)。"""
    return re.fullmatch(rf"{re.escape(_FIT_PREFIX)}\d+\.txt", name, re.IGNORECASE) is not None


def is_own_output(path: "str | Path") -> bool:
    """このモジュールが書いた計算パターン / CIF か (先頭行で見る)。

    回し直しで前の run のファイルを片付けるとき、``keep_project`` に利用者が置いた同名のファイル
    (別のプログラムの ``fit_h0.txt``・GSAS の ``refined_X.cif``) を消さないための判定。読めなければ偽。
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            first = handle.readline().rstrip("\r\n")
    except OSError:
        return False
    return first == OWN_CIF_MARK or first.startswith("#" + "\t".join(_FIT_COLUMNS))


def _publish_in_project(
    write: "Callable[[Path], None]", out_dir: Path, stem: str, used: "set[str]", *, limit: int
) -> Path:
    """成果物の中の ``<stem>[-n].cif`` へ書く。この run の別の相の名前・利用者のファイル (印なし) を
    避け、置き換えられない (ロックされた) 自分の古いファイルは次の名前へ逃げる。"""
    error: "OSError | None" = None
    for candidate in itertools.islice(candidate_paths(out_dir, stem, ".cif"), limit):
        if candidate.name.lower() in used or (candidate.exists() and not is_own_output(candidate)):
            continue
        try:
            return publish_to(write, candidate)
        except PermissionError as exc:
            error = exc  # 前の run の CIF が開かれている — 次の名前へ
    raise error or OSError(f"{stem}.cif の名前が尽きました")


def stale_outputs(project: "str | Path", written: "Sequence[str | Path]") -> "list[Path]":
    """成果物 ``project`` の中で、この書き手の印付きの計算パターン (``fit_h<数>.txt``) / CIF
    (``refined_*.cif``) のうち ``written`` (この run が書いたパス) に無いもの。

    回し直しで前の run のファイル (受理した段が無い・まとめに失敗した・CIF を成果物の外へ書いた・相を
    断った・相やヒストグラムが減った) を新しい INP/.out の横に残さないため。名前の形と中身の印
    (`is_own_output`) の両方が合うものだけ — 利用者が置いた同名のファイルは返さない。比べるのは
    完全なパス (別の場所へ書いた同名のファイルで成果物の中の古いファイルを守らない)。
    """
    def key(path: "str | Path") -> str:
        return os.path.normcase(os.path.abspath(str(path)))

    kept = {key(path) for path in written}
    try:
        listing = list(Path(project).iterdir())
    except OSError:
        return []
    return [
        path for path in listing
        if _OWN_NAME.fullmatch(path.name) and key(path) not in kept and is_own_output(path)
    ]


def collect_pattern_outputs(
    workdir: Path,
    doc: TopasDocument,
    stage: int,
    notes: "list[str] | None" = None,
) -> "tuple[str, ...]":
    """段 ``stage`` (最後に受理した段) の出力を ``fit_h<i>.txt`` へまとめる。

    相の寄与は相の x 範囲だけ書かれるので、範囲外は 0 (その点の寄与は実際に 0)。**相のファイルが
    丸ごと無い**相 (範囲に計算点が 1 つも無い少数相など) も寄与 0 として残りをまとめ、その事実を
    ``notes`` に足す (呼び出し側が ledger に残す — 1 相のために全ヒストグラムの図を捨てない)。
    ヒストグラムのファイル (``xdd_out``) が無ければ例外 (観測・計算そのものが無い)。**例外でも**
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
            if not xdd_path.is_file():
                # 受理した段なのに tc.exe が書いていない — 黙って空にせず理由を上げる
                #   (呼び出し側が ledger ``m12_fit_pattern_error`` に残す)。
                raise FileNotFoundError(f"tc.exe が計算パターンを書いていません: {xdd_path.name}")
            pattern = _read_rows(xdd_path, 4)
            if not pattern:
                # 書きかけ・想定外の書式: 見出しだけの図を「計算パターン」と名乗らない
                raise ValueError(f"{xdd_path.name} に読める行がありません")
            phases: list[dict[int, tuple[float, ...]]] = []
            for k, phase in enumerate(doc.phases):
                path = work / _raw_phase(stage, index, k)
                # 空のファイル (0 バイト) は「書かれていない」と同じ扱い (寄与 0 + note) — 片方だけ
                #   黙って 0 にしない
                if path.is_file() and path.stat().st_size > 0:
                    rows = _read_rows(path, 2)
                    if not rows:
                        raise ValueError(f"{path.name} に読める行がありません")
                    _check_same_grid(pattern, rows, path.name)
                    phases.append({xi: (value,) for xi, (_, value) in rows.items()})
                    continue
                phases.append({})
                if notes is not None:
                    notes.append(
                        f"h{index} の相 {phase.phase_name!r} の寄与を tc.exe が書いていません"
                        " (範囲に計算点が無い相か) — 寄与 0 としてまとめました"
                    )
            header = list(_FIT_COLUMNS) + [f"ycalc[{phase.phase_name}]" for phase in doc.phases]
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
                unlink_quietly(path)


# ---------------------------------------------------------------- 装置プロファイル


_TCHZ_ARG = re.compile(rf"(!?)(pk([uvwzxy])\d+\w*)\s*,\s*({_NUM})")
_AXIAL = re.compile(rf"Simple_Axial_Model\(\s*(!?)(\w+)\s*,\s*({_NUM})\s*\)")
_ZERO_DECL = re.compile(rf"^prm (!?)(ze(\d+)) ({_NUM})")
_ZERO_CONST = re.compile(rf"^th2_offset = ({_NUM});$")

def _tchz_entries(
    peak_type: str,
    value_of: "Callable[[str, float, bool], float]",
    esds: "Mapping[str, float | None]",
) -> "dict[str, tuple[float, bool, float | None]]":
    """``TCHZ_Peak_Type`` 行 → GSAS のキー → (値, 解放したか, esd)。TCHZ でなければ空。

    ``z`` は GSAS に対応物が無いので載せない。換算は線形 (係数倍) なので esd も同じ関数で戻す。
    """
    entries: dict[str, "tuple[float, bool, float | None]"] = {}
    for frozen, name, key, literal in _TCHZ_ARG.findall(peak_type):
        free = not frozen
        converted = tchz_to_gsas_cw_profile({key: value_of(name, float(literal), free)})
        if not converted:
            continue  # z
        ((gsas_key, value),) = converted.items()
        esd = esds.get(name) if free else None
        entries[gsas_key] = (
            value,
            free,
            tchz_to_gsas_cw_profile({key: abs(esd)})[gsas_key] if esd is not None else None,
        )
    return entries


def diverged(
    name: str,
    free: bool,
    refined: "Mapping[str, float | None] | None",
    earlier: "frozenset[str] | set[str]" = frozenset(),
) -> bool:
    """解放したのに、最後に受理した run の ``.out`` に有限の精密化値が無い (TOPAS が発散値を書いた) か。

    ``refined`` は `parse.named_refined_esds_from_out` の結果 (キー = 有限の精密化値がある名前)。
    None = 受理した run が無い (判定しない)。持ち越し (#218) は非有限を拾わないので、文書には前の値
    (種) が残っている — 読み手 (`profile_maps` / `engine._series_fixed_values`) はこれで NaN にし、
    種を「精密化値」と名乗らない。規則はここ 1 か所。

    :param earlier: 前の受理段で発散し、その後も有限の値で精密化されていない名前
        (`parse.diverged_names_from_out` を段ごとに積んだもの)。後の段で凍結されても (``!``) 発散した
        値は「固定した値」ではない — 解放の印に関わらず発散と読む。
    """
    return name in earlier or (free and refined is not None and name not in refined)


@dataclass(frozen=True)
class ProfileMaps:
    """結果のプロファイル欄 (`AutoRietveldResult` の同名の欄へそのまま入る)。"""

    hist_profile: "tuple[dict[str, float], ...]"
    hist_profile_refined: "tuple[dict[str, bool], ...]"
    hist_profile_esd: "tuple[dict[str, float | None], ...]"
    phase_profile: "dict[str, dict[str, dict[str, float]]]"
    phase_profile_refined: "dict[str, dict[str, dict[str, bool]]]"
    phase_profile_esd: "dict[str, dict[str, dict[str, float | None]]]"


def profile_maps(
    doc: TopasDocument,
    refined: "Mapping[str, float | None] | None",
    earlier_diverged: "frozenset[str] | set[str]" = frozenset(),
) -> ProfileMaps:
    """装置プロファイルの欄を組む。

    ゼロ点 [°2θ] (``prm ze<i>`` か固定の ``th2_offset = 値;``)・軸発散・TCHZ。TOF のゼロ点は
    載せない (``t0`` は別の量)。値は文書 (持ち越し済み) から読む — 解放したものは精密化値、
    固定したものは固定値。解放の印は文書の ``!`` の有無、esd は ``refined`` (GSAS と同じ 2 状態:
    正の su / ``None``)。ゼロ点の値は系列の固定値 (`HistogramSpec.fixed_zero_deg`) へそのまま渡せる単位。
    **解放したのに有限の精密化値が無い量は NaN** (`diverged`; ② では null)。

    :param doc: 最後に受理した run を描いた文書 (の持ち越し後)
    :param refined: その run の ``.out`` の `named_refined_esds_from_out` (None = 受理した run が無い)
    """
    carried = doc.carried_values
    esds = refined or {}

    def value_of(name: str, literal: float, free: bool) -> float:
        if diverged(name, free, refined, earlier_diverged):
            return math.nan
        return float(carried.get(name, literal))

    profiles: list[dict[str, float]] = []
    refined_rows: list[dict[str, bool]] = []
    esd_rows: list[dict[str, "float | None"]] = []
    per_phase: dict[str, dict[str, dict[str, float]]] = {}
    per_phase_refined: dict[str, dict[str, dict[str, bool]]] = {}
    per_phase_esd: dict[str, dict[str, dict[str, "float | None"]]] = {}
    for index, hist in enumerate(doc.histograms):
        entries: dict[str, "tuple[float, bool, float | None]"] = {}
        for line in hist.preamble:
            stripped = line.strip()
            if (decl := _ZERO_DECL.match(stripped)) and int(decl.group(3)) == index:
                free = not decl.group(1)
                name = decl.group(2)
                entries["Zero"] = (
                    value_of(name, float(decl.group(4)), free),
                    free,
                    esds.get(name) if free else None,
                )
            elif const := _ZERO_CONST.match(stripped):
                entries["Zero"] = (float(const.group(1)), False, None)
            elif axial := _AXIAL.search(stripped):
                free = not axial.group(1)
                name = axial.group(2)
                # 軸発散はフィラメント長 [mm] — GSAS の SH/L (無次元) と名乗らない
                entries[AXIAL_PROFILE_KEY] = (
                    value_of(name, float(axial.group(3)), free),
                    free,
                    esds.get(name) if free else None,
                )
        phase_entries = {
            phase.phase_name: _tchz_entries(
                (hist.phase_terms.get(phase.phase_name) or PhaseHistogramTerms()).peak_type or "",
                value_of,
                esds,
            )
            for phase in doc.phases
        }
        hkey = f"h{index}"
        if len(doc.phases) == 1 and all(phase_entries.values()):
            # 【置き場所は相の数で決める (値では決めない)】: 単相は U..Y をヒストグラムの値として
            #   `hist_profile` に、多相は相ごとに `phase_profile` に。値が一致するかで置き場所を変えると、
            #   同じモデルの 2 つの fit (片方は発散で全相 NaN、片方は相ごとに違う値) で同じ量が別の
            #   キーに入り、一致判定・claims が組にできない。同じ値を 2 か所にも置かない (二重計上)。
            entries.update(next(iter(phase_entries.values())))
        else:
            for name, found in phase_entries.items():
                if not found:
                    continue
                # 相ごとの値にも解放の印と esd を付ける (多相ではここにしか無い —
                #   値だけでは「精密化値」と「固定した種」を区別できず出版できない)
                per_phase.setdefault(name, {})[hkey] = {k: v for k, (v, _, _) in found.items()}
                per_phase_refined.setdefault(name, {})[hkey] = {
                    k: free for k, (_, free, _) in found.items()
                }
                per_phase_esd.setdefault(name, {})[hkey] = {k: e for k, (_, _, e) in found.items()}
        profiles.append({k: v for k, (v, _, _) in entries.items()})
        refined_rows.append({k: free for k, (_, free, _) in entries.items()})
        esd_rows.append({k: err for k, (_, _, err) in entries.items()})
    return ProfileMaps(
        hist_profile=tuple(profiles),
        hist_profile_refined=tuple(refined_rows),
        hist_profile_esd=tuple(esd_rows),
        phase_profile=per_phase,
        phase_profile_refined=per_phase_refined,
        phase_profile_esd=per_phase_esd,
    )


# ---------------------------------------------------------------- 精密化後の構造 (CIF)


def source_symops(structure: Structure) -> "tuple[str, tuple[str, ...]]":
    """相の ``(TOPAS の空間群記号, 対称操作)`` — **精密化 (`engine._build_document`) と CIF の
    書き出しが共有する唯一の供給元**。CIF の操作があればそれ、無ければ TOPAS の ``Sg/`` から補完
    (`symmetry.ensure_symops`)。両者が別々に決めると、書き出した CIF の操作が精密化に使った操作と
    黙って食い違う (Issue #48 の設定の取り違え)。
    """
    from .structure import to_topas_spacegroup
    from .symmetry import ensure_symops

    sg = to_topas_spacegroup(structure.spacegroup_hm, structure.it_number)
    return sg, ensure_symops(sg, structure.symops)


def export_refined_cifs(
    directory: "str | Path",
    specs: Sequence[PhaseSpec],
    doc: TopasDocument,
    *,
    refined_cells: "Mapping[str, Sequence[float]]",
    atom_coords: "Mapping[str, Mapping[str, Sequence[float]]]",
    atom_occupancy: "Mapping[str, Mapping[str, float]]",
    atom_uiso: "Mapping[str, Mapping[str, float]]",
    cell_esd: "Mapping[str, Sequence[float | None]] | None" = None,
    coord_esd: "Mapping[str, Mapping[str, Sequence[float | None]]] | None" = None,
    occupancy_esd: "Mapping[str, Mapping[str, float | None]] | None" = None,
    uiso_esd: "Mapping[str, Mapping[str, float | None]] | None" = None,
    ledger: object | None = None,
    in_project: bool = False,
    failures: "list[str] | None" = None,
    sources: "Mapping[str, tuple[Structure, tuple[str, ...]]] | None" = None,
) -> dict[str, str]:
    """相ごとに精密化後の CIF を書く (相名 → パス)。**結果に載せた値**を書く。

    発散した値は呼び出し側が NaN にしてある (`engine._blank_diverged_structure` — 描画と同じ名前の表で
    依存を辿る)。格子・原子の値が 1 つでも有限でない相は書かない (発散した座標・格子を「精密化後」と
    名乗らない; 名前の付け方をここで写さない)。

    :param failures: 渡せば書けなかった相と理由を足す (呼び出し側が validity に載せる — ledger だけだと
        ② の読み手には「頼んでいない/保存しない」と区別が付かない)
    :param sources: 相名 → (精密化に使った構造, 対称操作)。渡せば CIF を読み直さない (精密化の後に
        ファイルが書き換えられても、精密化値と別の空間群・元素を組み合わせない)
    :param in_project: True = 成果物の中へ書く — 名前は ``refined_<相>.cif`` で上書きする (回し直しで
        古い CIF を残さない; 上書きするのはこの書き手の印のあるファイルだけ)。False = ``export_cif_dir`` — ``<相>.cif`` で既存を上書きせず ``-1`` …
        (GSAS と同じ)

    空間群・元素は入力 CIF のまま (P1 に展開しない)。**対称操作は TOPAS が精密化に使ったもの**
    (`source_symops`: CIF に無ければ ``Sg/`` から補完した操作) を書く — H-M 名だけの CIF
    を書くと、読み手 (GSAS-II) が非標準設定を標準設定へ正準化し、座標と食い違う (Issue #48)。
    値が 1 つでも欠けた相は書かず ledger ``m12_cif_export_error`` に残す (入力 CIF の値で埋めて
    「精密化後」と名乗らない)。書き出しの失敗はフィットを落とさない (GSAS 経路と同じ規律; 台帳の
    行は TOPAS の他の行と同じ ``m12_`` 接頭辞 — GSAS は ``m7_cif_export_error``)。
    """
    from dataclasses import replace

    from ..autorietveld.cif_normalize import Atom, read_structure_cif, write_gsas_cif

    out_dir = Path(directory)
    exported: dict[str, str] = {}

    def fail(phase: "str | None", error: str) -> None:
        if failures is not None:
            failures.append(f"{phase or '(置き場所)'}: {error[:160]}")
        if ledger is not None:
            ledger.append("m12_cif_export_error", {"phase": phase, "error": error[:200]})  # type: ignore[attr-defined]

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001 — ディレクトリが作れなくてもフィットは落とさない
        fail(None, repr(exc))
        return exported
    phases = {phase.phase_name: phase for phase in doc.phases}
    used: set[str] = set()  # この run が書いた名前 (小文字; in_project のとき相どうしで衝突させない)
    for spec in specs:
        name = spec.phase_name
        try:
            phase = phases[name]
            # 精密化に使った構造と対称操作 (`engine._build_document` が渡す)。無ければ読む (単体の呼び出し)
            source, symops = (sources or {}).get(name) or (None, None)
            if source is None:
                source = read_structure_cif(spec.structure_path)
                symops = source_symops(source)[1]
            by_label = {atom.label: atom for atom in source.atoms}
            cell = refined_cells.get(name)
            if cell is None or len(cell) < 6:
                raise ValueError("精密化後の格子が無い")
            if not is_finite_cell(cell[:6]):
                raise ValueError("精密化後の格子が有限でない (発散)")
            atoms = []
            for site in phase.sites:
                label = site.label
                xyz = atom_coords.get(name, {}).get(label)
                occ = atom_occupancy.get(name, {}).get(label)
                uiso = atom_uiso.get(name, {}).get(label)
                if xyz is None or occ is None or uiso is None:
                    raise ValueError(f"原子 {label} の精密化後の値が揃わない")
                # 発散した値 (`engine._blank_diverged_structure` が NaN にした) を CIF に書かない
                if not all(math.isfinite(float(v)) for v in (*xyz, occ, uiso)):
                    raise ValueError(f"原子 {label} の精密化後の値が有限でない (発散)")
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
                symops=symops,
            )
            def write(
                target: Path, structure: Structure = structure, name: str = name,
                phase: TopasPhase = phase,
            ) -> None:
                # 標準不確かさも書く (esd を伴わない精密化値は出版できない; GSAS の export_CIF と同じ)
                write_gsas_cif(
                    structure, target, phase_name=name,
                    cell_esd=(cell_esd or {}).get(name),
                    atom_esd=_atom_esds(name, phase, coord_esd, occupancy_esd, uiso_esd),
                    comment=OWN_CIF_MARK,
                )

            stem = f"{_CIF_STEM}{name}" if in_project else name
            if in_project:
                # 成果物の中: 名前は相で決まる。同じプロジェクトを回し直したら上書きする
                #   (古い run の同じ相の CIF が新しい INP/.out の横に残らない)。ただし**この run の
                #   別の相**と同じ名前に畳まれたら (`sanitize_label` の切り詰め・大文字小文字だけの
                #   違い — Windows は区別しない) ``-1`` … を付ける (別の相の CIF を上書きしない)。
                #   一時ファイルに書いてから置き換える (`gpxstore.publish_to` — 書きかけを残さない)。
                #   利用者が置いた同名のファイル (この書き手の印が無い) は上書きせず次の名前へ。
                #   前の run の CIF が開かれていて置き換えられない (Windows のロック) ときも次の名前へ
                #   (`publish_to` の再試行が尽きたら; 名前の候補は相の数 + 数個まで)。
                path = _publish_in_project(write, out_dir, stem, used, limit=len(specs) + 8)
                used.add(path.name.lower())
            else:
                # 書き終えてから名前を原子的に確保して移す (並行する fit と上書きし合わない; GSAS と共有)
                path = publish_written(write, out_dir, stem, ".cif")
            exported[name] = str(path)
        except Exception as exc:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
            # 一時ファイルの後始末は gpxstore 側。成果物の中の前の run のこの相の CIF は呼び出し側
            #   (`engine.run_topas_rietveld`) が、この run が書かなかった名前としてまとめて消す
            fail(name, f"{type(exc).__name__}: {exc}")
    return exported


def _atom_esds(
    name: str,
    phase: TopasPhase,
    coord_esd: "Mapping[str, Mapping[str, Sequence[float | None]]] | None",
    occupancy_esd: "Mapping[str, Mapping[str, float | None]] | None",
    uiso_esd: "Mapping[str, Mapping[str, float | None]] | None",
) -> "dict[str, tuple[float | None, ...]]":
    """原子ラベル → (x, y, z, occ, Uiso) の esd (結果の欄と同じ値。無いものは None)。"""
    out: dict[str, tuple["float | None", ...]] = {}
    for site in phase.sites:
        xyz = tuple((coord_esd or {}).get(name, {}).get(site.label) or (None, None, None))
        out[site.label] = (
            *xyz,
            (occupancy_esd or {}).get(name, {}).get(site.label),
            (uiso_esd or {}).get(name, {}).get(site.label),
        )
    return out
