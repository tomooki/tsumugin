"""相集合を比べる前に、少ない相数の側の追い込みをそろえる (#262)。

前方/後方パスは別のアンカーから出発するので、少ない相数の解が多い側より浅い極小に残ることがある。
その差は相の有無と無関係なのに ΔBIC に混ざり、新相に有利に働く。そこで区間の相集合が包含関係に
あるとき、争点の各フレームで**多相解の終状態から余分な相を外したもの**を出発点に少数相を磨き直し、
同じ相集合の中で良くなったときだけ差し替える (物理妥当性や結合距離の合格を失う解は採らない)。

runner が受け取る出発値は格子と相分率だけで、残り (背景・プロファイル・原子) は両パスとも毎フレーム
同じ初期値から始まる。よってパス間で違っていた出発値は、この 2 つでそろう。warm-start の連鎖
(次フレームへ渡す格子) は変えない。

信頼性: 🔵 Issue #262 (実データで 1 相解の χ² が中央値 2.5〜9.5 下がった)。
"""

from __future__ import annotations

import math

from ...gpxstore import child_context, gpx_context
from .._warmstart import call_runner, seed_fractions
from ..model import ChargeConstraintConfig, FrameRietveldResult, FrameSpec
from .admissibility import pass_inadmissibility
from .extract import AnchorRunner
from .model import AnchorConfig, Segment, SegmentPass
from .segment import _frame_result, _seg_label
from .select import bic_basis, bond_valid, frame_bic

__all__ = ["equalize_fewer_phase_side"]


def _chi2(fr: FrameRietveldResult) -> float:
    return fr.gof * fr.gof * max(int(fr.n_obs) - int(fr.n_params), 1)


def equalize_fewer_phase_side(
    seg: Segment, fwd: SegmentPass, bwd: SegmentPass,
    frames: "list[FrameSpec] | tuple[FrameSpec, ...]", runner: AnchorRunner, cfg: AnchorConfig,
    charge_constraint: "ChargeConstraintConfig | None" = None,
    warn_sink: "list[str] | None" = None,
) -> "tuple[SegmentPass, SegmentPass, tuple[dict[str, object], ...]]":
    """少ない相数の側を磨き直した (前方, 後方) と、フレームごとの記録を返す。

    片側区間・同一相集合・包含関係に無い相集合 (A→B の入れ替わり) では何もしない。
    記録は ``{"frame", "direction", "adopted", "chi2_drop"}`` (``chi2_drop`` は元の χ² − 磨き直した
    χ²。どちらかの fit が失敗、または母数が不明なら ``None``)。
    """
    if seg.left is None or seg.right is None:
        return fwd, bwd, ()
    left, right = frozenset(seg.left.phase_names), frozenset(seg.right.phase_names)
    if left < right:
        direction, start, other, few, many = "forward", seg.left, seg.right, fwd, bwd
    elif right < left:
        direction, start, other, few, many = "backward", seg.right, seg.left, bwd, fwd
    else:
        return fwd, bwd, ()

    names = start.phase_names
    results = dict(few.results)
    records: list[dict[str, object]] = []

    def rank(fr: FrameRietveldResult, basis: str, charged: int) -> "tuple[bool, bool, float]":
        bad = cfg.admissibility and bool(pass_inadmissibility(fr, start, other, cfg))
        return fr.refine_failed, bad, frame_bic(fr, cfg, basis, charged)

    def loses_validity(old: FrameRietveldResult, new: FrameRietveldResult) -> bool:
        """元の fit が通っていた妥当性 (結合距離はゲートが ON のとき) を、磨き直しで失うか。"""
        if old.refine_failed:
            return False
        if old.validity_passed and not new.validity_passed:
            return True
        return cfg.require_bond_validity and not bond_valid(new, start.phase_specs, cfg) and (
            bond_valid(old, start.phase_specs, cfg))

    for j in sorted(seg.frame_indices):
        old, rich = results.get(j), many.results.get(j)
        if old is None or rich is None or rich.refine_failed:
            continue
        cells = {n: rich.refined_cells[n] for n in names if n in rich.refined_cells}
        if not cells:
            continue  # 出発点にできる解が無い
        with gpx_context(child_context(role="equalize", index=j, label=_seg_label(start))):
            res = call_runner(
                runner, frames[j], start.phase_specs, cells,
                seed_fractions(rich.phase_fractions, names),
            )
        new = _frame_result(res, frames[j], j, names, charge_constraint, warn_sink)
        basis = bic_basis((old, new), cfg)
        # 選択では共通の変数を多い方にそろえて罰する (`charged_params`)。ここでも同じ数を課し、段の revert で
        #   変数が減っただけの χ² の悪い解を採らない (採ると足した相に有利になる)
        charged = max(int(old.n_params), int(new.n_params))
        adopted = rank(new, basis, charged) < rank(old, basis, charged) and not loses_validity(old, new)
        drop = _chi2(old) - _chi2(new) if old.n_params > 0 and new.n_params > 0 else math.nan
        records.append({
            "frame": j, "direction": direction, "adopted": adopted,
            "chi2_drop": drop if math.isfinite(drop) else None,
        })
        if adopted:
            results[j] = new
    polished = SegmentPass(direction=few.direction, results=results)
    if direction == "forward":
        return polished, bwd, tuple(records)
    return fwd, polished, tuple(records)
