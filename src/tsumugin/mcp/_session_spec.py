"""JSON ↔ ``submit_analysis`` 入力の変換 (Issue #125)。

③ は JSON しか送れないので、相 (``PhaseInstance``)・ヒストグラム (``JointHistogram``)・観測パターンを
ここで組む。① を直接使う呼び出し (dataclass を渡す) も受ける。

知らないキーは無視せず ``ValueError`` にする — たとえば ``structure_ref`` を書き間違えると、エンジンは
仮の構造で計算して順位まで返してしまう。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import get_args

import numpy as np

from ..joint.model import JointHistogram
from ..model import PhaseInstance
from ..model.project import Probe
from ._discriminate_spec import phase_instance_from_dict

__all__ = [
    "candidate_sets_from_spec",
    "engine_notes",
    "histograms_from_spec",
    "pattern_from_spec",
]

_LATTICE_KEYS = frozenset({"a", "b", "c", "alpha", "beta", "gamma"})
_PHASE_KEYS = frozenset(
    {"phase_ref", "lattice", "scale", "wt_frac", "occupancies", "structure_ref"}
)
_HISTOGRAM_KEYS = frozenset(
    {"two_theta", "intensity", "probe", "weights", "hist_weight", "bank_id"}
)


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


def _histogram(spec: object, label: str) -> JointHistogram:
    if isinstance(spec, JointHistogram):
        return spec
    if not isinstance(spec, Mapping):
        raise ValueError(f"{label} は dict である必要があります: {type(spec).__name__}")
    _refuse_unknown(label, spec, _HISTOGRAM_KEYS)
    x, y = pattern_from_spec(spec.get("two_theta"), spec.get("intensity"), label=f"{label}.")
    probe = spec.get("probe", "xray")
    if probe not in get_args(Probe):
        raise ValueError(f"{label}.probe は {list(get_args(Probe))} のいずれか: {probe!r}")
    if probe != "xray" or spec.get("bank_id") is not None:
        # joint の計算は probe / bank_id を記録するだけで、どのエンジンも計算に使っていない
        raise ValueError(
            f"{label}: probe={probe!r} / bank_id はまだ計算に反映されません (X 線・session の波長として"
            "計算してしまう)。中性子を含む同時精密化は auto_rietveld を使ってください"
        )
    weights = spec.get("weights")
    if weights is not None:
        _, weights = pattern_from_spec(x, weights, label=f"{label}.weights: ")
    try:
        hist_weight = float(spec.get("hist_weight", 1.0))  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}: {exc}") from exc
    if not (math.isfinite(hist_weight) and hist_weight > 0):
        raise ValueError(f"{label}.hist_weight は正の有限値で指定してください: {hist_weight!r}")
    return JointHistogram(
        two_theta=x,
        intensity=y,
        weights=weights,  # type: ignore[arg-type]
        hist_weight=hist_weight,
    )


def histograms_from_spec(spec: object) -> tuple[JointHistogram, ...]:
    """joint 検証に使うヒストグラムの列を組む (空は単一パターン解析)。"""
    if spec is None:
        return ()
    if not _is_list(spec):
        raise ValueError("histograms はヒストグラムの列で指定してください")
    return tuple(_histogram(h, f"histograms[{i}]") for i, h in enumerate(spec))  # type: ignore[arg-type]
