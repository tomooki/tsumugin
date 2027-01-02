"""M10 相ごとの admissibility — パス比較の前に物理的にありえない相を含むフレームを外す (#290)。

区間総 BIC は「残差が雑音である」と仮定するので、背景の合わせ残しのような系統残差がある系では
**幅と位置が自由な相を足すだけで大きな尤度利得**が出る。実系列 (放射光 operando 180 フレーム) では
36 フレームで、次のような「相」を含むパスが BIC で採られた:

- 結晶子 1–3 nm (背景を曲げるだけの幅広い山) で 20–60 wt% を取る相
- 格子が出発値から ~10% 暴走した相
- 2 wt% で k·esd に届かない相

これは罰則 (``per_phase_params``) の調整では直らない (#210: 必要な罰は 2 桁大きい)。選択規準に
物理性を入れるしかないので、BIC の比較の**前に**フレームごとに次を検める (`AnchorConfig.admissibility`
が True のときだけ; **既定 OFF** — 実系列での検証を経て既定を決める):

1. **結晶子サイズ** ≥ ``min_crystallite_size_nm`` (全相; 利用者が固定したサイズは判定しない)
2. **格子長**が軸ごとに区間を挟むアンカーの値の範囲 ±``max_cell_drift`` に入る
3. **区間の争点の相** (両アンカーに共通でない相) が有意: wt > ``min_weight_fraction`` かつ
   > ``significance_sigma``·esd (両アンカーが確定した微量相は落とさない)
4. 原子の |Uiso| ≤ ``max_abs_uiso`` (全相; 発散だけを外す, #210)
5. (opt-in) ``validity_passed``

観測量が無いもの (サイズを返さない runner・重量分率の無い相・出発格子の無い相) は**判定しない**
— 判定できないことを「違反」と読むと、健全な経路を偽陰性で落とす。admissibility は経路の
**選択と印**だけを変え、fit (warm-start の連鎖) は変えない。numpy 非依存の純関数。
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Iterable, Mapping

if TYPE_CHECKING:
    from ...autorietveld.model import PhaseSpec
    from ..model import Cell, FrameRietveldResult
    from .model import Anchor, AnchorConfig

__all__ = ["diverged_uiso", "frame_inadmissibility", "crystallite_sizes_nm", "pass_inadmissibility"]

_LENGTHS = ("a", "b", "c")


def crystallite_sizes_nm(res: object, names: "Iterable[str] | None" = None) -> dict[str, float]:
    """runner 結果から相名→結晶子サイズ [nm] (ヒストグラムが複数なら最大) を取り出す。

    TOPAS は ``crystallite_size_nm`` (nm, ``CS_L``)、GSAS は ``hap_size`` (µm) を持つ。両方あれば
    TOPAS の値を優先する (GSAS 経路では空)。どちらも無い TOPAS の解析 (既定の段列はサイズを解かない)
    は ``width_size_bound_nm`` = 幅を全部サイズとみなした**下限**で代える。最大を採るのは、joint の低分解能ヒストグラムでサイズが
    下限に張り付いても、分解できるヒストグラムが健全なら相を落とさないため。非有限・非正・数でない
    値は「取れなかった」として載せない。

    :param names: 載せる相名 (None = 全相)
    """
    out: dict[str, float] = {}
    sources = (
        (getattr(res, "crystallite_size_nm", None) or {}, 1.0),
        (getattr(res, "hap_size", None) or {}, 1000.0),  # µm → nm
        # サイズを解いていない TOPAS の解析: 幅を全部サイズとみなした下限 (真のサイズはこれ以上)
        (getattr(res, "width_size_bound_nm", None) or {}, 1.0),
    )
    for mapping, factor in sources:
        for phase, per_hist in dict(mapping).items():
            if phase in out:
                continue
            per = per_hist.values() if isinstance(per_hist, Mapping) else (per_hist,)
            values = []
            for v in per:
                try:
                    x = float(v) * factor
                except (TypeError, ValueError):
                    continue
                if math.isfinite(x) and x > 0:
                    values.append(x)
            if values:
                out[str(phase)] = max(values)
    if names is not None:
        keep = frozenset(names)
        out = {k: v for k, v in out.items() if k in keep}
    return out


def diverged_uiso(fr: "FrameRietveldResult", limit: float) -> tuple[str, ...]:
    """Uiso が発散した相の理由 (相ごとに最も外れた原子 1 つ; #210)。``limit`` [Å²] が 0 なら空。"""
    out: list[str] = []
    for phase, atoms in fr.atom_uiso.items() if limit > 0 else ():
        bad = {label: float(u) for label, u in atoms.items() if not abs(float(u)) <= limit}
        if not bad:
            continue
        worst = max(bad, key=lambda k: math.inf if math.isnan(bad[k]) else abs(bad[k]))
        more = f" (この相で {len(bad)} 原子)" if len(bad) > 1 else ""
        out.append(f"uiso_diverged:{phase}.{worst}={bad[worst]:.3g}Å²{more}")
    return tuple(out)


def pass_inadmissibility(
    fr: "FrameRietveldResult", start: "Anchor", other: "Anchor | None", cfg: "AnchorConfig",
) -> tuple[str, ...]:
    """前方/後方パス (``start`` から伸ばした) の 1 フレームの非許容理由。

    - 相の仕様 (固定サイズの有無) は**そのパスを走らせたアンカー** (``start``) のもの
    - 格子の基準は区間を挟む両アンカー (``start`` と ``other``)
    - 有意性は区間の争点の相 (両アンカーに共通でない相; 片側区間は無し) だけ
    """
    specs = {sp.phase_name: sp for sp in start.phase_specs}
    other_cells = dict(other.refined_cells) if other is not None else None
    contested = (
        frozenset(start.phase_names) ^ frozenset(other.phase_names)
        if other is not None else frozenset()
    )
    return frame_inadmissibility(
        fr, dict(start.refined_cells), cfg, specs, other_cells, contested
    )


def frame_inadmissibility(
    fr: "FrameRietveldResult",
    start_cells: "Mapping[str, Cell]",
    cfg: "AnchorConfig",
    specs: "Mapping[str, PhaseSpec] | None" = None,
    other_cells: "Mapping[str, Cell] | None" = None,
    significance_phases: "frozenset[str] | None" = None,
    *,
    anchor_frame: bool = False,
) -> tuple[str, ...]:
    """フレームが満たさない admissibility 条件を理由文字列の列で返す (空 = 許容)。

    理由の書式: ``size:<相>=…`` / ``cell_drift:<相>.<a|b|c>=…`` / ``insignificant:<相>=…`` /
    ``uiso_diverged:<相>.<原子>=…`` / ``validity_failed``。

    :param fr: フレームの結果
    :param start_cells: パスの出発アンカーの精密化格子
    :param cfg: 閾値 (`AnchorConfig.admissibility` が False なら常に空)
    :param specs: 相名→PhaseSpec (``fixed_crystallite_size_nm`` を見る)
    :param other_cells: 区間の反対側のアンカーの精密化格子 (None = 無い)
    :param significance_phases: 有意性を検める相 (None = 全相)
    :param anchor_frame: アンカーフレーム自身の判定 — サイズと Uiso (と opt-in の validity) だけ。格子は
        アンカー自身が基準、相集合はアンカーの確定の判断なので有意性も見ない
    """
    if not cfg.admissibility or fr.refine_failed:
        # 精密化の失敗は admissibility の違反ではない (``refine_failed`` で既に可視)
        return ()
    reasons: list[str] = []
    specs = specs or {}
    multi = len(fr.phase_names) > 1
    for name in fr.phase_names:
        # 1. 結晶子サイズの下限 (利用者が固定したサイズは判定しない)
        size = fr.crystallite_size_nm.get(name)
        spec = specs.get(name)
        fixed = spec is not None and spec.fixed_crystallite_size_nm is not None
        if cfg.min_crystallite_size_nm > 0 and size is not None and not fixed:
            if size < cfg.min_crystallite_size_nm:
                reasons.append(f"size:{name}={size:.3g}nm<{cfg.min_crystallite_size_nm:g}nm")
        if anchor_frame:
            continue
        # 2. 格子長が軸ごとに両アンカーの値の範囲 ±tol に入るか (長さのみ)
        cell, start = fr.refined_cells.get(name), start_cells.get(name)
        if cfg.max_cell_drift > 0 and cell is not None and start is not None:
            other = (other_cells or {}).get(name)
            drift = _drift(cell, [start] if other is None else [start, other], cfg.max_cell_drift)
            if drift is not None:
                label, val, lo, hi = drift
                span = f"{lo:.4f}" if lo == hi else f"[{lo:.4f}, {hi:.4f}]"
                reasons.append(
                    f"cell_drift:{name}.{label}={val:.4f} vs anchors {span}"
                    f" (tol {cfg.max_cell_drift:.0%})"
                )
        # 3. 争点の相の有意性 (重量分率; 欄の無い相・非有限は判定しない)
        contested = significance_phases is None or name in significance_phases
        wt = float(fr.phase_weight_fractions.get(name, math.nan))
        if multi and contested and math.isfinite(wt):
            esd = fr.phase_weight_fraction_esd.get(name)
            if cfg.min_weight_fraction > 0 and not wt > cfg.min_weight_fraction:
                reasons.append(
                    f"insignificant:{name}={wt:.2%}wt<=floor {cfg.min_weight_fraction:.2%}wt"
                )
            elif (
                cfg.significance_sigma > 0 and esd is not None and math.isfinite(float(esd))
                and not wt > cfg.significance_sigma * float(esd)
            ):
                reasons.append(
                    f"insignificant:{name}={wt:.2%}wt<={cfg.significance_sigma:g}σ"
                    f" (σ={float(esd):.2%}wt)"
                )
    # 4. 発散した Uiso (#210)
    reasons.extend(diverged_uiso(fr, cfg.max_abs_uiso))
    # 5. validity (opt-in, #210)
    if cfg.require_frame_validity and not fr.validity_passed:
        reasons.append("validity_failed")
    return tuple(reasons)


def _drift(
    cell: "Cell", refs: "list[Cell]", tol: float,
) -> "tuple[str, float, float, float] | None":
    """格子長が基準 (アンカー) の範囲 [min·(1−tol), max·(1+tol)] を外れた最初の軸。無ければ None。

    **軸ごと**に両アンカーの間 (± tol) にあるかを見る — 異方的な変化の途中のフレームを落とさない。
    非有限へ発散した格子は暴走そのものなので違反。返り値は (軸, 値, 基準の下端, 基準の上端)。
    """
    for k, label in enumerate(_LENGTHS):
        bases = [float(r[k]) for r in refs if r[k] and math.isfinite(float(r[k]))]
        if not bases:
            continue
        val = float(cell[k])
        lo, hi = min(bases), max(bases)
        if not math.isfinite(val) or val < lo * (1.0 - tol) or val > hi * (1.0 + tol):
            return label, val, lo, hi
    return None
