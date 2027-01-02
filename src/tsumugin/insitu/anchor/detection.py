"""相選択の検出限界を測る陽性対照 (#262 要望 3)。

「少数相が無い」という結論は、**あれば検出できた**ことを示さないと使えない。対象フレームの実測パターンへ
既知量の少数相を足し (`injection`)、本番と同じ `run_anchored_sequential` (同じ設定・同じ runner) に
相を選ばせ、採用された量を数える。相の選び方をここで書き直さない — 別の手順で測った検出限界は、本番の
検出限界ではない。

対象フレームごとに ``[少数相の無いアンカー, 量を足した対象, 少数相の在るアンカー]`` の 3 枚の系列を作る。
本番の区間には他のフレームもあり、相の出現は区間で 1 点だけなので、足していない隣のフレームに引かれないよう
1 枚ずつ測る。アンカーは ``anchor_table`` の両隣を使い、少数相の在るアンカーが無ければ対象フレームへ
``reference_dose`` を足したもので代える (結果の ``synthetic_anchors`` に出る)。

信頼性: 🔵 Issue #262 (実データの陽性対照と同じ組み立て)。
"""

from __future__ import annotations

import dataclasses
import functools
import math
import os
import tempfile
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from ..._config_spec import check_float
from ...autorietveld.model import PhaseSpec
from ...errors import InjectionError
from ...gpxstore import GpxContext, fallback_warning, gpx_context, series_context
from ...store.ledger import Ledger
from .._warmstart import call_runner, seed_fractions
from ..model import Cell, FrameSpec
from .engine import run_anchored_sequential
from .extract import AnchorRunner
from .injection import Injector, dose_label, gsas_injector
from .model import AnchorConfig, AnchorSeed, check_anchor_seeds

__all__ = [
    "DetectionConfig",
    "DetectionLimit",
    "DetectionLimitResult",
    "DoseOutcome",
    "measure_detection_limit",
    "summarize_detection",
]

#: 1 点の結果。後ろの 2 つは「検出できなかった」ではなく「測れなかった」。
DETECTED, NOT_DETECTED, NOT_CONTESTED, FAILED = "detected", "not_detected", "not_contested", "failed"


@dataclass(frozen=True)
class DetectionConfig:
    """検出限界の測定の設定。

    :param doses: 足す量 (重量分率, 0 < w < 1)。**0 (陰性対照) は必ず足される**。
    :param reference_dose: 少数相の在るアンカーを作るときの量。最大の ``doses`` より多いこと。
    :param noise_seed: 足した強度の計数雑音の種。None で雑音を足さない。
    :param injected_cell: 足す相の格子 (a,b,c,α,β,γ)。None は、少数相の在る実アンカーの精密化格子 (本番の出発値
        と同じ)。実アンカーが無ければ構造ファイルの値。
    :param crystallite_size_um: 足す相の結晶子サイズ [µm]。None は主相の fit と同じ。
    :param microstrain: 足す相の微小歪み [×10⁻⁶]。None は主相の fit と同じ。
    """

    doses: tuple[float, ...] = (0.01, 0.02, 0.05, 0.10, 0.15, 0.20)
    reference_dose: float = 0.30
    noise_seed: int | None = 0
    injected_cell: Cell | None = None
    crystallite_size_um: float | None = None
    microstrain: float | None = None

    def __post_init__(self) -> None:
        def numbers(name: str, value: object) -> "tuple[float, ...]":
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
                raise ValueError(f"DetectionConfig.{name} は数値のリストです: {value!r}")
            return tuple(check_float(f"DetectionConfig.{name}", v) for v in value)

        doses = numbers("doses", self.doses)
        if not doses or any(not 0.0 <= d < 1.0 for d in doses) or not any(doses):
            raise ValueError(
                f"DetectionConfig.doses は 0 より大きく 1 未満の重量分率です (5 wt% は 0.05): {self.doses!r}")
        object.__setattr__(self, "doses", tuple(sorted({0.0, *doses})))
        reference = check_float("DetectionConfig.reference_dose", self.reference_dose)
        if not max(doses) < reference < 1.0:
            raise ValueError(
                "DetectionConfig.reference_dose は最大の doses より多く 1 未満である必要があります: "
                f"{self.reference_dose!r} (最大の doses = {max(doses)!r})")
        if self.noise_seed is not None and (
            isinstance(self.noise_seed, bool) or not isinstance(self.noise_seed, int) or self.noise_seed < 0
        ):
            raise ValueError(f"DetectionConfig.noise_seed は 0 以上の整数か null です: {self.noise_seed!r}")
        if self.injected_cell is not None:
            cell = numbers("injected_cell", self.injected_cell)
            if len(cell) != 6 or not all(math.isfinite(v) and v > 0 for v in cell):
                raise ValueError(
                    f"DetectionConfig.injected_cell は正の 6 要素 [a,b,c,α,β,γ] です: {self.injected_cell!r}")
            object.__setattr__(self, "injected_cell", cell)
        for name, lowest_ok in (("crystallite_size_um", False), ("microstrain", True)):
            value = getattr(self, name)
            if value is None:
                continue
            number = check_float(f"DetectionConfig.{name}", value)
            if not math.isfinite(number) or number < 0 or (number == 0 and not lowest_ok):
                raise ValueError(f"DetectionConfig.{name} は正の有限値です: {value!r}")

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "DetectionConfig":
        """JSON 由来 dict から構成する (未知キー・型違いは ValueError)。"""
        if not isinstance(data, Mapping):
            raise ValueError(f"detection は dict である必要があります: {type(data).__name__}")
        known = {f.name for f in dataclasses.fields(cls)}
        if set(data) - known:
            raise ValueError(f"unknown detection keys: {sorted(set(data) - known)} (known: {sorted(known)})")
        return cls(**data)  # type: ignore[arg-type]


@dataclass(frozen=True)
class DoseOutcome:
    """対象フレーム 1 枚に 1 つの量を足して相を選ばせた結果。

    :param status: ``"detected"`` / ``"not_detected"`` / ``"not_contested"`` (アンカーが確定せず、相集合の
        比較が行われなかった) / ``"failed"`` (精密化の失敗)。**後ろの 2 つは「検出できなかった」ではない**
    :param weight_fraction: 採用した fit の少数相の重量分率 (不採用なら None)。足した量と比べる
    :param delta_bic: `CrossoverChoice.delta_bic` の 1 行 (少数相あり − なし に符号をそろえてある)
    :param ambiguous: 採否が、受理された段の違いに依っている (`refined` と `refined_uncorrected` の符号が違う)
    :param inadmissible: 採用した fit が満たさなかった admissibility の条件。非空なら採用されていても
        「収束せず」なので検出に数えない (陰性対照では、採用されたこと自体が誤りなので ``"detected"`` にする)
    """

    frame: int
    dose: float
    status: str
    weight_fraction: float | None = None
    weight_fraction_esd: float | None = None
    delta_bic: Mapping[str, object] = field(default_factory=dict)
    bic_basis: str = ""
    ambiguous: bool = False
    inadmissible: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    data_path: str = ""
    gpx_dir: str = ""


@dataclass(frozen=True)
class DetectionLimit:
    """測った量の並びから読んだ検出限界。

    :param weight_fraction: **それ以上の量を足したとき常に採用された**最小の量。無ければ None
    :param status: ``"bracketed"`` (1 つ下の量で落ちた) / ``"at_or_below_smallest_dose"`` (最小の量でも
        採用。限界はそれ以下) / ``"not_reached"`` (最大の量でも落ちた) / ``"detected_without_injection"``
        (何も足さなくても採用。元のパターンにその相があるか、選び方が偽相を採る — 限界は決まらない) /
        ``"incomplete"`` (測れなかった点があり、``weight_fraction`` は上限でしかない)
    """

    weight_fraction: float | None
    status: str


@dataclass(frozen=True)
class DetectionLimitResult:
    """`measure_detection_limit` の結果。``limit`` は全対象フレーム、``by_frame`` は 1 枚ごと。"""

    minority_phase: str
    limit: DetectionLimit
    by_frame: Mapping[int, DetectionLimit]
    outcomes: tuple[DoseOutcome, ...]
    injected_cells: Mapping[int, "Cell | None"]  # 足した相の格子 (None = 構造ファイルの値)
    base_phases: Mapping[int, tuple[str, ...]]
    synthetic_anchors: Mapping[int, tuple[str, ...]]
    warnings: tuple[str, ...] = ()
    gpx_dir: str = ""
    ledger: Ledger | None = None


def summarize_detection(outcomes: Sequence[DoseOutcome]) -> DetectionLimit:
    """量ごとの結果から検出限界を読む (同じ量に複数のフレームがあれば、全部で採用されて初めて「採用」)。"""
    by_dose: dict[float, set[str]] = {}
    for o in outcomes:
        by_dose.setdefault(o.dose, set()).add(o.status)
    blank = by_dose.pop(0.0, {FAILED})
    if DETECTED in blank:
        return DetectionLimit(None, "detected_without_injection")
    limit, stopped = None, ""
    for dose in sorted(by_dose, reverse=True):
        if by_dose[dose] != {DETECTED}:
            stopped = NOT_DETECTED if NOT_DETECTED in by_dose[dose] else FAILED
            break
        limit = dose
    if stopped == FAILED or blank != {NOT_DETECTED}:
        return DetectionLimit(limit, "incomplete")
    if limit is None:
        return DetectionLimit(None, "not_reached")
    return DetectionLimit(limit, "bracketed" if stopped else "at_or_below_smallest_dose")


@dataclass(frozen=True)
class _Plan:
    """対象フレーム 1 枚の測り方。アンカーが None の側は対象フレームから作る。"""

    target: int
    base: tuple[PhaseSpec, ...]
    without: int | None
    with_: int | None
    minority_first: bool  # 少数相の在るアンカーが軸の手前側か


def _plan(
    target: int, n: int, minority: str, catalog: Mapping[str, PhaseSpec],
    table: "Mapping[int, tuple[str, ...]] | None",
) -> _Plan:
    if not 0 <= target < n:
        raise ValueError(f"target_frames の {target} は frames の範囲 (0..{n - 1}) の外です")
    if table is None:
        base = tuple(s for name, s in catalog.items() if name != minority)
        if not base:
            raise ValueError("phases に、足す相以外の相がありません")
        return _Plan(target, base, None, None, False)
    if target in table:
        raise InjectionError(
            f"対象フレーム {target} はアンカーなので、相集合が anchor_table で決まっていて選ばれません。"
            "アンカーでないフレームを target_frames にしてください")
    left = max((i for i in table if i < target), default=None)
    right = min((i for i in table if i > target), default=None)
    if left is None or right is None:
        raise InjectionError(
            f"対象フレーム {target} は片側にしかアンカーが無く、本番でも相集合の比較が行われません "
            "(アンカーの相集合がそのまま使われる)。両側にアンカーのあるフレームを選んでください")
    names_l, names_r = frozenset(table[left]), frozenset(table[right])
    if names_l == names_r and minority not in names_l:
        without, with_, first = left, None, False
    elif names_l ^ names_r == {minority}:
        first = minority in names_l
        without, with_ = (right, left) if first else (left, right)
    else:
        raise InjectionError(
            f"対象フレーム {target} を挟むアンカー {left} {sorted(names_l)} と {right} {sorted(names_r)} の差が"
            f" {minority!r} だけではないので、この相の検出限界になりません")
    return _Plan(target, tuple(catalog[p] for p in table[without]), without, with_, first)


def _memoized(runner: AnchorRunner) -> AnchorRunner:
    """同じ入力の精密化を 1 回で済ませる (アンカーは量を変えても同じなので、量の数だけ回さない)。"""
    done: dict[object, object] = {}

    @functools.wraps(runner)  # 自己申告の属性 (`_backend` 等) と引数の形を引き継ぐ
    def run(frame, phases, initial_cells, **kwargs):
        fractions = kwargs.get("initial_fractions")
        key = (
            frame, tuple(phases), tuple(sorted((initial_cells or {}).items())),
            tuple(sorted((fractions or {}).items())),
        )
        if key not in done:
            done[key] = runner(frame, phases, initial_cells, **kwargs)
        return done[key]

    return run


def measure_detection_limit(
    frames: Sequence[FrameSpec],
    phases: Sequence[PhaseSpec],
    minority_phase: str,
    target_frames: Sequence[int],
    *,
    runner: AnchorRunner,
    anchor_table: "Mapping[int, Sequence[str]] | None" = None,
    cfg: AnchorConfig = AnchorConfig(),
    detection: DetectionConfig = DetectionConfig(),
    injector: "Injector | None" = None,
    ledger: Ledger | None = None,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
    anchor_seeds: "Mapping[int, AnchorSeed] | None" = None,
) -> DetectionLimitResult:
    """既知量の少数相を足し、`run_anchored_sequential` が採用する最小の量を測る。

    :param frames: 本番と同じ系列。番号は ``anchor_table`` / ``target_frames`` と同じ位置
    :param phases: 登場しうる全相 (``minority_phase`` を含む)
    :param target_frames: 量を足すフレーム。**少数相を含まないと見ているフレーム**を選ぶ
    :param anchor_table: 本番と同じ ``{フレーム: 相名の列}``。None は両側のアンカーを対象フレームから作り、
        主相を ``phases`` から ``minority_phase`` を除いた全部とする
    :param cfg: 本番と同じ `AnchorConfig`
    :param anchor_seeds: 本番と同じアンカーの出発値 (#195)。実アンカーにだけ使う
    :param injector: 相の足し方 (テスト注入用)。None は GSAS-II (`gsas_injector`)
    :raises InjectionError: 対象フレームで、少数相の有無だけの比較にならない・相を足せない
    """
    ledger = ledger if ledger is not None else Ledger()
    catalog = {p.phase_name: p for p in phases}
    if minority_phase not in catalog:
        raise ValueError(f"minority_phase {minority_phase!r} が phases にありません: {sorted(catalog)}")
    table = None if anchor_table is None else {int(k): tuple(v) for k, v in anchor_table.items()}
    unknown = sorted({n for row in (table or {}).values() for n in row} - set(catalog))
    if unknown:
        raise ValueError(f"anchor_table の相 {unknown} が phases にありません: {sorted(catalog)}")
    empty = sorted(i for i, row in (table or {}).items() if not row)
    if empty:
        raise ValueError(f"anchor_table のフレーム {empty} の相集合が空です")
    outside = sorted(i for i in (table or {}) if not 0 <= i < len(frames))
    if outside:
        raise ValueError(f"anchor_table のフレーム {outside} は frames の範囲 (0..{len(frames) - 1}) の外です")
    if not target_frames:
        raise ValueError("target_frames が空です (量を足すフレームを 1 枚以上指定してください)")
    seeds = dict(anchor_seeds or {})
    check_anchor_seeds(seeds, table or {})
    plans = [_plan(t, len(frames), minority_phase, catalog, table) for t in dict.fromkeys(target_frames)]
    if injector is None:
        backend = getattr(runner, "_backend", "gsasii")
        if backend != "gsasii":
            raise InjectionError(
                f"検出限界の測定は GSAS-II の runner だけに対応しています (backend={backend!r})。"
                "足す強度を主相の fit の .gpx から計算するためです")
        injector = gsas_injector
    runner = _memoized(runner)

    warnings: list[str] = []
    ctx, reason = series_context(frames[plans[0].target].data_path, gpx_dir=gpx_dir, save=save_gpx)
    if reason:
        ledger.append("m10_detection_gpx_fallback", {"run_dir": ctx.run_dir, "reason": reason})
        warnings.append(fallback_warning(reason))
    if any(f.target_composition is not None for f in frames):
        warnings.append(
            "frames の target_composition (電気化学の組成目標) は検出限界の測定では使いません。本番が "
            "charge_constraint で相分率を拘束しているなら、限界はここで測る値と違います")
    outcomes: list[DoseOutcome] = []
    cells: dict[int, Cell | None] = {}
    refused: list[Exception] = []
    # 保存しない指定でも、足す強度の計算に主相の .gpx が、精密化に足したパターンが要る。終われば消す。
    with tempfile.TemporaryDirectory(prefix="detection-") as tmp:
        for plan in plans:
            try:
                outcomes.extend(_measure_target(
                    plan, frames, catalog[minority_phase], runner, cfg, detection, injector,
                    ctx.run_dir if ctx.enabled else tmp, ctx.enabled, cells, seeds,
                ))
            except (InjectionError, OSError) as exc:  # 1 枚の失敗で、測り終えた他のフレームを捨てない
                refused.append(exc)
                outcomes.extend(
                    DoseOutcome(plan.target, d, FAILED, warnings=(str(exc),)) for d in detection.doses)
    if len(refused) == len(plans):
        raise refused[0]
    for o in outcomes:
        ledger.append("m10_detection_dose", {
            "frame": o.frame, "dose": o.dose, "status": o.status, "bic_basis": o.bic_basis,
            "delta_bic": dict(o.delta_bic), "weight_fraction": o.weight_fraction,
        })
    by_frame = {p.target: summarize_detection([o for o in outcomes if o.frame == p.target]) for p in plans}
    limit = summarize_detection(outcomes)
    ledger.append("m10_detection_limit", {
        "minority": minority_phase, "weight_fraction": limit.weight_fraction, "status": limit.status})
    warnings.extend(_limit_warnings(outcomes))
    return DetectionLimitResult(
        minority_phase=minority_phase, limit=limit, by_frame=by_frame, outcomes=tuple(outcomes),
        injected_cells=cells,
        base_phases={p.target: tuple(s.phase_name for s in p.base) for p in plans},
        synthetic_anchors={
            p.target: tuple(
                name for name, index in (("without", p.without), ("with", p.with_)) if index is None)
            for p in plans
        },
        warnings=tuple(warnings), gpx_dir=ctx.run_dir if ctx.enabled else "", ledger=ledger,
    )


def _limit_warnings(outcomes: Sequence[DoseOutcome]) -> "list[str]":
    def where(rows: "list[DoseOutcome]") -> str:
        return ", ".join(f"frame {o.frame} / {100 * o.dose:g} wt%" for o in rows)

    out = []
    if blank := [o for o in outcomes if o.dose == 0.0 and o.status == DETECTED]:
        out.append(
            f"何も足していないのに少数相が採用されました ({where(blank)})。元のパターンにその相があるか、"
            "この設定が偽相を採っています — このフレームでは検出限界が決まりません")
    if lost := [o for o in outcomes if o.status in (NOT_CONTESTED, FAILED)]:
        out.append(
            f"相集合を比べられなかった点があります ({where(lost)})。「検出できなかった」ではなく未測定です。"
            "outcomes[].warnings と、anchor_config.anchor_rwp_max がこのデータに合うかを確認してください")
    if split := [o for o in outcomes if o.ambiguous]:
        out.append(
            f"採否が、受理された段の違いに依っている点があります ({where(split)})。この量では"
            "採否を断定しないでください (#262)")
    return out


def _measure_target(
    plan: _Plan, frames: Sequence[FrameSpec], minority: PhaseSpec, runner: AnchorRunner,
    cfg: AnchorConfig, detection: DetectionConfig, injector: Injector, root: str, keep: bool,
    cells: "dict[int, Cell | None]", seeds: "Mapping[int, AnchorSeed]",
) -> "list[DoseOutcome]":
    target = frames[plan.target]
    doses = detection.doses

    def _start(index: int) -> "tuple[dict[str, Cell] | None, dict[str, float] | None]":
        """実アンカーの出発値 (#195)。本番と同じ種から始める (無ければ構造ファイルの値)。"""
        seed = seeds.get(index)
        return (None, None) if seed is None else (dict(seed.cells) or None, dict(seed.fractions) or None)

    cells_, fractions = None, None
    if plan.without is not None:  # 本番の前方パスと同じく、隣のアンカーの解から出発する (`_memoized` で 1 回)
        with gpx_context(GpxContext(run_dir=root, role="anchor", index=plan.without)):
            start = call_runner(runner, frames[plan.without], plan.base, *_start(plan.without))
        if math.isfinite(start.final_rwp):
            cells_ = dict(start.refined_cells)
            fractions = seed_fractions(start.phase_fractions, [p.phase_name for p in plan.base])
    with gpx_context(GpxContext(run_dir=root, role="injection_base", index=plan.target)):
        base = call_runner(runner, target, plan.base, cells_, fractions)
    if not base.final_rwp <= cfg.anchor_rwp_max:  # 量の目盛り (主相の Scale) と線幅をこの fit から取る
        note = (
            f"frame {plan.target}: 主相だけの fit の Rwp {base.final_rwp:.4g} が anchor_rwp_max "
            f"{cfg.anchor_rwp_max:g} を超える (か失敗した) ため、足す量を決められませんでした",)
        return [DoseOutcome(plan.target, d, FAILED, warnings=note) for d in doses]
    out_dir = os.path.join(root, f"injected_f{plan.target:04d}")
    os.makedirs(out_dir, exist_ok=True)
    if detection.injected_cell is None and plan.with_ is not None:
        # 本番の後方パスはこのアンカーの格子から出発する。構造ファイルの格子で足すと、格子の違う相を探させること
        # になる。アンカー確定と同じ呼び出しなので、精密化は増えない (`_memoized`)
        with gpx_context(GpxContext(run_dir=root, role="anchor", index=plan.with_)):
            anchor = call_runner(
                runner, frames[plan.with_], (*plan.base, minority), *_start(plan.with_))
        cell = anchor.refined_cells.get(minority.phase_name)
        if cell is not None and math.isfinite(anchor.final_rwp):
            detection = dataclasses.replace(detection, injected_cell=tuple(cell))
    cells[plan.target] = detection.injected_cell
    if detection.noise_seed is not None:  # フレームどうしの雑音を独立にする
        detection = dataclasses.replace(detection, noise_seed=detection.noise_seed + plan.target)
    wanted = doses if plan.with_ is not None else (*doses, detection.reference_dose)
    injected = injector(target, base, minority, wanted, out_dir, detection)

    # 合成のアンカー: 「無い側」は何も足していない対象、「在る側」は reference_dose を足した対象
    without = frames[plan.without] if plan.without is not None else target
    with_ = frames[plan.with_] if plan.with_ is not None else injected[detection.reference_dose]
    sets = {without: plan.base, with_: (*plan.base, minority)}
    ends = (with_, without) if plan.minority_first else (without, with_)
    real = (plan.with_, plan.without) if plan.minority_first else (plan.without, plan.with_)
    end_seeds = {pos: seeds[i] for pos, i in zip((0, 2), real) if i is not None and i in seeds}

    out = []
    for dose in doses:
        series = [ends[0], injected[dose], ends[1]]
        result = run_anchored_sequential(
            series, plan.base, runner=runner, cfg=cfg,
            identifier=lambda f: (max(1.0, cfg.anchor_confidence_min), sets[f]) if f in sets else None,
            gpx_dir=os.path.join(root, f"f{plan.target:04d}_{dose_label(dose)}"), save_gpx=keep,
            anchor_seeds=end_seeds,
        )
        out.append(_outcome(plan, dose, injected[dose], minority.phase_name, result, keep))
    return out


def _outcome(plan: _Plan, dose: float, frame: FrameSpec, minority: str, result, keep: bool) -> DoseOutcome:
    fr = result.frames[1]
    choice = next((
        e.payload for e in result.ledger.entries
        if e.kind == "m10_segment_choice" and e.payload["reason"] == "bic_crossover"
    ), None)
    delta: dict[str, object] = {}
    if choice is not None:
        (delta,) = (dict(d) for d in choice["delta_bic"])
        delta.pop("frame")
        if plan.minority_first:  # 前方が少数相ありの側 → 「あり − なし」にそろえる
            for key in ("refined", "fixed", "refined_uncorrected"):
                delta[key] = None if delta[key] is None else -delta[key]
            for key in ("n_params", "n_charged"):
                f, b = f"{key}_forward", f"{key}_backward"
                delta[f], delta[b] = delta[b], delta[f]
        for key in ("n_params", "n_charged"):
            delta[f"{key}_without"] = delta.pop(f"{key}_forward")
            delta[f"{key}_with"] = delta.pop(f"{key}_backward")
    chosen = minority in fr.phase_names
    if choice is None:
        status = NOT_CONTESTED
    elif fr.refine_failed or delta["fixed"] is None:
        status = FAILED  # 片側の fit が失敗した比較は、残った側が不戦勝になるだけで検出の証拠にならない
    else:
        status = DETECTED if chosen and (dose == 0.0 or not fr.inadmissible) else NOT_DETECTED
    refined, raw = delta.get("refined"), delta.get("refined_uncorrected")
    return DoseOutcome(
        frame=plan.target, dose=dose, status=status,
        weight_fraction=fr.phase_weight_fractions.get(minority) if chosen else None,
        weight_fraction_esd=fr.phase_weight_fraction_esd.get(minority) if chosen else None,
        delta_bic=delta, bic_basis=str(choice["bic_basis"]) if choice else "",
        ambiguous=bool(
            choice and choice["bic_basis"] == "refined" and refined is not None and raw is not None
            and (refined < 0) != (raw < 0)),
        inadmissible=tuple(fr.inadmissible), warnings=tuple(result.warnings),
        data_path=frame.data_path if keep else "", gpx_dir=result.gpx_dir if keep else "",
    )
