"""JSON ↔ ``submit_analysis`` 入力の変換 (Issue #125)。

③ は JSON しか送れないので、相 (``PhaseInstance``) と観測パターンをここで組む。① を直接使う
呼び出し (dataclass を渡す) も受ける。

知らないキーは無視せず ``ValueError`` にする — たとえば ``structure_ref`` を書き間違えると、エンジンは
仮の構造で計算して順位まで返してしまう。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import replace

import numpy as np

from ..joint.model import JointHistogram
from ..model import Hypothesis, PhaseInstance
from ..reference.kalpha import KAlpha2
from ..search.matcher import UnmatchedPeakReport, explained_by_kalpha2
from ..search.peaks import looks_smoothed
from ._discriminate_spec import phase_instance_from_dict

__all__ = [
    "background_note",
    "background_terms_from_spec",
    "candidate_sets_from_spec",
    "checked_histograms",
    "engine_notes",
    "is_cu_kalpha1",
    "kalpha2_note",
    "pattern_from_spec",
    "smoothed_note",
    "uncounted_note",
    "uneven_step_note",
    "with_cif_angles",
]

_LATTICE_KEYS = frozenset({"a", "b", "c", "alpha", "beta", "gamma"})
# wt_frac は受けない: どのエンジンも精密化せず、小さい値はガードが全ての段を取り消す原因になる
_PHASE_KEYS = frozenset({"phase_ref", "lattice", "scale", "occupancies", "structure_ref"})


def _refuse_unknown(label: str, spec: Mapping[str, object], allowed: frozenset[str]) -> None:
    unknown = sorted(str(k) for k in set(spec) - allowed)
    if unknown:
        raise ValueError(f"{label} に不明なキー {unknown} があります (許容キー: {sorted(allowed)})")


# 仮説の相 (PhaseInstance) を実構造 (CIF) から組み、格子長とスケールだけを受け取るエンジン
_CIF_ENGINES = frozenset({"gsasii", "topas"})


def _is_list(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _phase(spec: object, label: str) -> PhaseInstance:
    if isinstance(spec, PhaseInstance):
        return spec
    if not isinstance(spec, Mapping):
        raise ValueError(f"{label} は dict である必要があります: {type(spec).__name__}")
    _refuse_unknown(label, spec, _PHASE_KEYS)
    ref = spec.get("phase_ref")
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError(f"{label}.phase_ref は空でない文字列で指定してください: {ref!r}")
    lattice = spec.get("lattice")
    if isinstance(lattice, Mapping):
        _refuse_unknown(f"{label}.lattice", lattice, _LATTICE_KEYS)
    try:
        phase = phase_instance_from_dict(spec)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}: {exc}") from exc
    cell = phase.lattice
    values = (cell.a, cell.b, cell.c, cell.alpha, cell.beta, cell.gamma)
    if not all(math.isfinite(v) and v > 0 for v in values):
        raise ValueError(f"{label}.lattice は正の有限値で指定してください: {values}")
    if not (math.isfinite(phase.scale) and phase.scale > 0):
        raise ValueError(f"{label}.scale は正の有限値で指定してください: {phase.scale!r}")
    if not all(math.isfinite(v) and v >= 0 for v in phase.occupancies.values()):
        raise ValueError(f"{label} の occupancies は 0 以上の有限値で指定してください")
    return phase


def candidate_sets_from_spec(spec: object) -> tuple[tuple[PhaseInstance, ...], ...]:
    """候補相集合 ``[[相, ...], ...]`` を組む。相が 1 つも無ければ ``ValueError``。"""
    if not _is_list(spec):
        raise ValueError("candidate_phase_sets は相集合の列 [[相, ...], ...] で指定してください")
    sets: list[tuple[PhaseInstance, ...]] = []
    for i, phases in enumerate(spec):  # type: ignore[arg-type]
        if not _is_list(phases):
            raise ValueError(
                f"candidate_phase_sets[{i}] は相の列である必要があります"
                " (単相の候補も [相] と 1 段入れ子にする)"
            )
        sets.append(
            tuple(_phase(p, f"candidate_phase_sets[{i}][{j}]") for j, p in enumerate(phases))
        )
    if not any(sets):
        raise ValueError("candidate_phase_sets に相がありません")
    return tuple(sets)


def engine_notes(
    engine: str, candidate_sets: Sequence[Sequence[PhaseInstance]]
) -> tuple[str, ...]:
    """指定のうち ``engine`` の計算に使われないものを文にする (黙って無視しない)。"""
    if engine not in _CIF_ENGINES:
        return ()
    phases = [p for ps in candidate_sets for p in ps]
    notes: list[str] = []
    placeholder = sorted({p.phase_ref for p in phases if p.structure_ref is None})
    if placeholder:
        notes.append(
            f"structure_ref (CIF) の無い相 {placeholder} は仮の構造で計算しました。"
            "強度が実際の相と合わないため、この順位を相の同定に使わないでください。"
        )
    unused = sorted({p.phase_ref for p in phases if p.occupancies or p.wt_frac is not None})
    if unused:
        notes.append(
            f"相 {unused} の occupancies / wt_frac は {engine} の計算に使われません。"
            "占有率を変えた仮説は、占有率を変えた CIF を structure_ref に渡して比べてください。"
        )
    angles = sorted({p.phase_ref for p in phases if _angles_overridden_by_cif(p)})
    if angles:
        notes.append(
            f"相 {angles} の lattice の角度は CIF と違います。計算には CIF の角度を使いました。"
        )
    return tuple(notes)


# auto_rietveld の既定と同じ項数。公開の実測データ (CaTeO3、Cu Kα) を GSAS-II で順位付けすると、正しい相の
# Rwp は 0 項 59 %、3 項 30 %、6 項 23 %、10 項 23 % だった
_BACKGROUND_TERMS = 6
_MAX_BACKGROUND_TERMS = 36  # GSAS-II の上限
_POINTS_PER_TERM = 10


def background_terms_from_spec(value: object, backend: object, n_points: int) -> int:
    """順位付けで相と一緒に合わせる背景の項数。``None`` は既定 (合わせられないときは 0)。"""
    supported = bool(getattr(backend, "fits_background", False))
    if value is None:
        enough = n_points >= _POINTS_PER_TERM * _BACKGROUND_TERMS
        return _BACKGROUND_TERMS if supported and enough else 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_BACKGROUND_TERMS:
        raise ValueError(
            f"background_terms は 0 から {_MAX_BACKGROUND_TERMS} の整数で指定してください: {value!r}"
        )
    if value and not supported:
        raise ValueError(
            f"{getattr(backend, 'name', type(backend).__name__)} は background_terms を受けません"
            " (TOPAS は定数の背景だけを常に合わせます)。省略してください"
        )
    if n_points < _POINTS_PER_TERM * value:
        raise ValueError(f"background_terms={value} は {n_points} 点のデータには多すぎます")
    return value


def background_note(
    engine: str, two_theta: np.ndarray, intensity: np.ndarray, *, fitted: bool = False
) -> str | None:
    """背景が強度の大半を占めるときの注意文。

    背景を合わせないと正しい相でも Rwp が大きくなる (合成 NaCl を GSAS-II で計算: 背景なし 30 %、最強線の
    1 % の背景で 78 %)。合わせると逆に、分母に背景が入るぶん間違った相でも小さくなる (最強線の 1 割の
    背景で、違う相の Rwp が 14 %)。TOPAS は定数の背景を持つので対象にしない。
    """
    if engine == "topas":
        return None
    from ..reference.background import estimate_snip_background, snip_window

    total = float(intensity.sum())
    if total <= 0:
        return None
    share = float(estimate_snip_background(intensity, max_window=snip_window(two_theta)).sum()) / total
    # 背景の無いパターンでも、線の裾の重なりで 0.15 程度になる
    if share <= 0.3:
        return None
    if fitted:
        return (
            f"強度の約 {share:.0%} が背景です。Rwp の分母に背景が入るため、間違った相でも Rwp が小さくなり、"
            "all_high_r が出ないことがあります。Rwp の絶対値で相が正しいと判断せず、仮説どうしの比較と"
            "説明できないピークで確かめてください。"
        )
    return (
        f"強度の約 {share:.0%} が背景です。仮説の順位付けは背景を合わせないため、正しい相でも Rwp が"
        "大きくなり all_high_r が出ます。背景を引いても測定の重みは戻らないので、Rwp の絶対値で相を"
        "棄却せず、当てはまりは生データを使う auto_rietveld で確かめてください。"
    )


def is_cu_kalpha1(backend: object) -> bool:
    wavelength = getattr(backend, "wavelength", None)
    return wavelength is not None and abs(float(wavelength) - 1.5406) <= 5e-4


def uneven_step_note(two_theta: np.ndarray) -> str | None:
    """ピーク検出は線幅を点数で扱うので、間隔が場所で大きく変わると粗い区間のピークを取りこぼす。"""
    step = np.diff(two_theta)
    if float(step.max()) <= 1.5 * float(step.min()):
        return None
    return (
        "2θ の間隔が一定でないため、間隔の粗い区間の説明できないピーク (unknown_phase) を見落とすことが"
        "あります。未知相が疑わしいときは、間隔の同じ区間ごとに投入し直してください。"
    )


def smoothed_note(intensity: np.ndarray) -> str | None:
    if not looks_smoothed(intensity):
        return None
    return (
        "強度が測定後に平滑化されているようです。雑音を小さく見積もるため、雑音の山が説明できないピーク"
        " (unknown_phase) に数えられます。平滑化前のデータを投入してください。"
    )


def uncounted_note(report: UnmatchedPeakReport) -> str | None:
    """未知相の判定に数えなかったピークのうち、最強線の 1 割を超えるものがあることを伝える。"""
    uncounted = (*report.indistinct, *report.loosely_explained)
    top = max((p.height for p in (*report.explained_observed, *report.unmatched_observed)), default=0.0)
    large = sorted({round(p.position, 2) for p in uncounted if p.height > 0.1 * top})
    if not large:
        return None
    return (
        f"最強線の 1 割を超える山 {len(large)} 本 (2θ = {large[:10]}{' ほか' if len(large) > 10 else ''}) を、"
        "雑音・隣の線の肩・弱い計算線・Kα2 のどれかと区別できないため、未知相の判定に数えていません。"
        "list_hypotheses の indistinct_observed と loosely_explained_observed で確かめてください。"
    )


def kalpha2_note(backend: object, report: UnmatchedPeakReport, *, given: bool) -> str | None:
    """Cu Kα1 の計算で残ったピークが Kα2 の位置にそろうとき、``kalpha2`` の指定を促す文。

    自動では差し引かない — Kα2 除去済みのデータなら、同じ位置の山は本物の未知相でありうる。
    """
    if given or not is_cu_kalpha1(backend):
        return None
    left = report.unmatched_observed
    hits = explained_by_kalpha2((*report.explained_observed, *left), range(len(report.explained_observed)), KAlpha2())
    if not hits:
        return None
    return (
        f"説明できないピーク {len(left)} 本のうち {len(hits)} 本は Cu Kα2 の位置にあります。Kα2 を含むデータ"
        "なら kalpha2={} を付けて投入し直してください。Kα2 除去済みなら未知相の疑いが残ります。"
    )


def _angles_overridden_by_cif(phase: PhaseInstance) -> bool:
    given = (phase.lattice.alpha, phase.lattice.beta, phase.lattice.gamma)
    # 90 度だけなら省略と区別できない (CIF の角度を使うことは手順書に書いてある)
    if phase.structure_ref is None or given == (90.0, 90.0, 90.0):
        return False
    from ..autorietveld.cell_refine import _cif_cell

    try:
        cell = _cif_cell(phase.structure_ref)
    except Exception:  # CIF を読めないことはエンジンの側が報告する
        return False
    return any(abs(g - float(c)) > 0.01 for g, c in zip(given, tuple(cell)[3:]))


def with_cif_angles(hypothesis: Hypothesis) -> tuple[Hypothesis, tuple[str, ...]]:
    """渡された角度を計算に使わず、そのまま返すエンジン (TOPAS) の相の角度を、計算に使った値に揃える。

    CIF を読めない相は角度を NaN (応答では null) にし、その ``phase_ref`` を 2 つ目に返す。
    """
    from ..autorietveld.cif_normalize import read_structure_cif

    phases, unknown = [], []
    for phase in hypothesis.phases:
        angles = (90.0, 90.0, 90.0)  # CIF の無い相は直方晶の仮の構造で計算する
        if phase.structure_ref is not None:
            try:
                cell = read_structure_cif(phase.structure_ref)
                angles = (cell.alpha, cell.beta, cell.gamma)
            except Exception:  # 読み手が投げる例外の型は CIF の壊れ方で違う
                angles = (math.nan,) * 3
                unknown.append(phase.phase_ref)
        alpha, beta, gamma = angles
        lattice = replace(phase.lattice, alpha=alpha, beta=beta, gamma=gamma)
        phases.append(phase.with_updates(lattice=lattice))
    return replace(hypothesis, phases=tuple(phases)), tuple(unknown)


def pattern_from_spec(
    two_theta: object, intensity: object, *, label: str = ""
) -> tuple[np.ndarray, np.ndarray]:
    """同じ長さの有限な 1 次元配列 2 本に揃える。

    空・長さ違い・非有限のほか、2θ が昇順でないときも ``ValueError`` にする — ピーク検出もエンジンも
    昇順を前提にしており、逆順だと正しい相の Rwp が黙って悪くなる。
    """
    try:
        x = np.asarray(two_theta, dtype=float)
        y = np.asarray(intensity, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}two_theta / intensity を数値の列として読めません: {exc}") from exc
    if x.ndim != 1 or x.shape != y.shape or x.size < 2:
        raise ValueError(
            f"{label}two_theta と intensity は同じ長さ (2 点以上) の 1 次元の列が必要です:"
            f" {x.shape} と {y.shape}"
        )
    if not (np.isfinite(x).all() and np.isfinite(y).all()):
        raise ValueError(f"{label}two_theta / intensity に有限でない値があります")
    if not (np.diff(x) > 0).all():
        raise ValueError(f"{label}two_theta は重複の無い昇順で指定してください")
    return x, y


def checked_histograms(value: object) -> tuple[JointHistogram, ...]:
    """joint 検証に使う ``JointHistogram`` の列。JSON (dict) は ``ValueError`` で断る。

    この経路の joint 検証は probe・バンク・ヒストグラムの重みを計算に使わず、位置の近い候補も検証前に
    まとめる。③ から渡せるようにすると、効かない指定のまま検証済みと答えてしまう。
    """
    if value is None:
        return ()
    if not _is_list(value) or not all(isinstance(h, JointHistogram) for h in value):  # type: ignore[attr-defined]
        raise ValueError(
            "histograms は JSON では渡せません。複数ヒストグラムの同時精密化は"
            " auto_rietveld の histograms、構造モデルの比較は compare_structure_models を使ってください"
        )
    return tuple(value)  # type: ignore[arg-type]
