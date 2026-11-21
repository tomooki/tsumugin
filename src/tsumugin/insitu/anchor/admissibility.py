"""M10 相ごとの admissibility — パス比較の前に物理的にありえない相を含むフレームを外す (#290)。

区間総 BIC は「残差が雑音である」と仮定するので、背景の合わせ残しのような系統残差がある系では
**幅と位置が自由な相を足すだけで大きな尤度利得**が出る。実系列 (放射光 operando 180 フレーム) では
36 フレームで、次のような「相」を含むパスが BIC で採られた:

- 結晶子 1–3 nm (背景を曲げるだけの幅広い山) で 20–60 wt% を取る相
- 格子が出発値から ~10% 暴走した相
- 2 wt% で k·esd に届かない相

これは罰則 (``per_phase_params``) の調整では直らない (#210: 必要な罰は 2 桁大きい)。選択規準に
物理性を入れるしかないので、BIC の比較の**前に**フレームごとに次を検める:

1. **結晶子サイズ** ≥ ``min_crystallite_size_nm`` (利用者が固定したサイズは判定しない)
2. **格子長のずれ** ≤ ``max_cell_drift`` (**軸ごとに**区間を挟むアンカーの値の範囲から — 区間内で
   正当に伸縮する格子は両端のアンカーの間にあるので、出発アンカーだけを基準にすると長い区間で健全な
   フレームまで落とす)
3. **多相なら争点の相が有意**: 重量分率 > ``min_weight_fraction`` かつ > ``significance_sigma``·esd。
   検めるのは区間の両アンカーに共通**でない**相だけ (``significance_phases``) — 両アンカーが確定した
   相は、系列を通じて 1 wt% 未満の不純物でも有意性で落とさない (落とすと全フレームが「収束せず」に
   なる)
4. (opt-in) ``validity_passed``

観測量が無いもの (サイズを返さない runner・重量分率の無いスタブ・出発格子の無い相) は**判定しない**
— 判定できないことを「違反」と読むと、健全な経路を偽陰性で落とす。numpy 非依存の純関数。
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Callable, Mapping, Sequence

from ..model import REASON_VALIDITY_FAILED, phase_reason

if TYPE_CHECKING:
    from ...autorietveld.model import PhaseSpec
    from .model import Anchor
    from ..model import Cell, FrameRietveldResult
    from .model import AnchorConfig

__all__ = ["frame_inadmissibility", "crystallite_sizes_nm", "pass_judge", "nano_at_every_anchor"]

_LENGTHS = ("a", "b", "c")


def crystallite_sizes_nm(res: object, names: "object | None" = None) -> dict[str, float]:
    """runner 結果から相名→結晶子サイズ [nm] (ヒストグラムが複数なら**最大**) を取り出す。

    最大を採るのは、分解能の低いヒストグラム (joint の CW 中性子・低分解能バンク) でサイズが下限に
    張り付いても、サイズを分解できるヒストグラムが健全なら相を落とさないため。ゴースト (背景を吸う
    幅広い山) はどのヒストグラムでも nm 級になる。

    :param names: 載せる相名 (None = 全相)。フレーム/アンカーの相集合に絞るときに渡す

    TOPAS は ``crystallite_size_nm`` (nm, ``CS_L``)、GSAS は ``hap_size`` (µm) を持つ。両方あれば
    TOPAS の値を優先する (GSAS 経路では空)。どのヒストグラムでも非有限・非正 (発散) なら NaN で
    載せる (判定で違反になる)。欄そのものが無い相は載せない (= 測れなかった; 判定しない)。
    """
    out: dict[str, float] = {}
    sources = (
        (getattr(res, "crystallite_size_nm", None) or {}, 1.0),
        (getattr(res, "hap_size", None) or {}, 1000.0),  # µm → nm
    )
    for mapping, factor in sources:
        for phase, per_hist in dict(mapping).items():
            if phase in out:
                continue
            values = []
            diverged = False
            # ヒストグラム別 (``{"h0": v}``) が正。平たい ``{相: v}`` も受ける (数でないものは載せない)
            per = per_hist.values() if isinstance(per_hist, Mapping) else (per_hist,)
            for v in per:
                try:
                    x = float(v) * factor
                except (TypeError, ValueError):
                    continue
                if math.isfinite(x) and x > 0:
                    values.append(x)
                else:
                    diverged = True
            if values:
                out[str(phase)] = max(values)
            elif diverged:
                # 値はあるが非有限/非正 = 発散した fit。「測れなかった」(欄が無い) と区別して NaN で残し、
                #   下限の判定で違反にする (黙って判定を外さない; 非有限の格子と同じ扱い)
                out[str(phase)] = math.nan
    if names is not None:
        keep = frozenset(names)  # type: ignore[arg-type]
        out = {k: v for k, v in out.items() if k in keep}
    return out


def size_judged(spec: "PhaseSpec | None") -> bool:
    """相の結晶子サイズを下限で判定するか — 利用者が ``fixed_crystallite_size_nm`` で固定した相は
    判定しない (意図したサイズ)。判定とナノ相の警告が同じ規則を使うための唯一の述語。"""
    return spec is None or spec.fixed_crystallite_size_nm is None


def nano_at_every_anchor(anchors: "Sequence[Anchor]", cfg: "AnchorConfig") -> frozenset[str]:
    """**相を持つ全アンカー**で結晶子サイズが下限未満の相 (警告の材料; 判定は変えない)。

    真のナノ相か、背景の合わせ残しが系統的にどのアンカーでも同じ幅広い山を作っているのかは、
    アンカーの数からは区別できない (どちらも複数のアンカーに現れる)。なので**判定は免除しない**
    (Issue #290 の規則どおり全相 ≥ 下限) — 代わりに、相がどのアンカーでも下限未満なら、真の
    ナノ相なら ``fixed_crystallite_size_nm`` で固定するか ``min_crystallite_size_nm`` を下げるよう
    1 行で知らせる。利用者がサイズを固定した相 (判定されない) は含めない。
    """
    floor = cfg.min_crystallite_size_nm
    if floor <= 0:  # 下限なし = サイズを判定しないので知らせることも無い
        return frozenset()
    seen: dict[str, bool] = {}
    for a in anchors:
        specs = a.specs_by_name
        for name in a.phase_names:
            if not size_judged(specs.get(name)):  # 判定されない相は知らせない
                continue
            size = a.crystallite_size_nm.get(name)
            # 測っていないアンカーがあれば「全アンカーで」とは言わない
            # 発散 (NaN) も下限未満と同じく判定で落ちるので、警告の対象に含める
            small = size is not None and (not math.isfinite(size) or size < floor)
            seen[name] = seen.get(name, True) and small
    return frozenset(n for n, small in seen.items() if small)


def pass_judge(
    start: "Anchor", other: "Anchor | None", cfg: "AnchorConfig",
) -> "Callable[[FrameRietveldResult], tuple[str, ...]]":
    """前方/後方パス (``start`` から伸ばした) のフレームを判定する関数 (経路選定 `select` の入口)。


    パスで一定の入力を 1 度だけ組む。admissibility は経路の**選択と印**だけを変え、fit そのもの
    (パスの warm-start) は変えない。

    - 相の仕様 (固定サイズの有無) は**そのパスを走らせたアンカー** (``start``) のもの
    - 格子の基準は区間を挟む両アンカー (``start`` と ``other``)
    - 有意性は区間の争点の相 (両アンカーに共通でない相; 片側区間は無し) だけ
    - 結晶子サイズの下限は全相に課す (固定サイズの相を除く; `nano_at_every_anchor` 参照)
    """
    specs = start.specs_by_name
    start_cells = dict(start.refined_cells)
    other_cells = dict(other.refined_cells) if other is not None else None
    contested = (
        frozenset(start.phase_names) ^ frozenset(other.phase_names)
        if other is not None else frozenset()
    )
    def judge(fr: "FrameRietveldResult") -> tuple[str, ...]:
        return frame_inadmissibility(fr, start_cells, cfg, specs, other_cells, contested)

    return judge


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

    :param fr: 前方/後方パスの 1 フレームの結果
    :param start_cells: そのパスの出発値 (パスを始めたアンカーの精密化格子)
    :param other_cells: 区間の反対側のアンカーの精密化格子 (None = 無い)。格子長が軸ごとに両アンカーの
        値の範囲 ± ``max_cell_drift`` に入れば許容 (区間内の正当な伸縮は両アンカーの間にある)
    :param significance_phases: 有意性を検める相 (None = 全相)。M10 は区間の争点の相 (両アンカーに
        共通でない相) だけを渡す
    :param anchor_frame: アンカーフレーム自身の判定 — 結晶子サイズ (と opt-in の validity) だけを見る。
        格子はアンカー自身が基準、相集合はアンカーの確定 (同定/`anchor_table`) の判断なので有意性も見ない
    :param cfg: 閾値 (`AnchorConfig.admissibility` が False なら常に空)
    :param specs: 相名→PhaseSpec (``fixed_crystallite_size_nm`` を見る; None なら固定なしとみなす)
    """
    if not cfg.admissibility or fr.refine_failed:
        # 精密化の失敗は admissibility の違反ではない (``refine_failed`` で既に可視。ここで理由に
        # すると「相集合を見直せ」と誤った指示を出す)
        return ()
    reasons: list[str] = []
    specs = specs or {}
    multi = len(fr.phase_names) > 1
    for name in fr.phase_names:
        # 1. 結晶子サイズの下限
        size = fr.crystallite_size_nm.get(name)
        spec = specs.get(name)
        if cfg.min_crystallite_size_nm > 0 and size is not None and size_judged(spec):
            if not math.isfinite(size) or size < cfg.min_crystallite_size_nm:  # 発散も違反
                reasons.append(phase_reason(
                    "size", name, f"{size:.3g}nm<{cfg.min_crystallite_size_nm:g}nm"
                ))
        # 2. 格子の出発値からのずれ (長さのみ — 角の許容は相対量で書けない)
        if anchor_frame:
            continue
        cell, start = fr.refined_cells.get(name), start_cells.get(name)
        other = (other_cells or {}).get(name)
        if cfg.max_cell_drift > 0 and cell is not None and start is not None:
            refs = [start] if other is None else [start, other]
            drift = _drift(cell, refs, cfg.max_cell_drift)
            if drift is not None:
                label, val, lo, hi = drift
                span = f"{lo:.4f}" if lo == hi else f"[{lo:.4f}, {hi:.4f}]"
                reasons.append(phase_reason(
                    "cell_drift", name,
                    f"{val:.4f} vs anchors {span} (tol {cfg.max_cell_drift:.0%})", axis=label,
                ))
        # 3. 多相の有意性 (重量分率)
        contested = significance_phases is None or name in significance_phases
        # 欄が無い = 算出していない → 判定しない。欄があって非有限 = 発散 → 有意でないとみなす
        #   (`not wt > floor` は NaN で真なので下限の違反として理由に出る)
        if multi and contested and name in fr.phase_weight_fractions:
            wt = float(fr.phase_weight_fractions[name])
            esd = fr.phase_weight_fraction_esd.get(name)
            if cfg.min_weight_fraction > 0 and not wt > cfg.min_weight_fraction:
                reasons.append(phase_reason(
                    "insignificant", name, f"{wt:.2%}wt<=floor {cfg.min_weight_fraction:.2%}wt"
                ))
            elif (
                cfg.significance_sigma > 0 and esd is not None and math.isfinite(float(esd))
                and not wt > cfg.significance_sigma * float(esd)
            ):
                reasons.append(phase_reason(
                    "insignificant", name,
                    f"{wt:.2%}wt<={cfg.significance_sigma:g}σ (σ={float(esd):.2%}wt)",
                ))
    # 4. validity (opt-in, #210)
    if cfg.require_frame_validity and not fr.validity_passed:
        reasons.append(REASON_VALIDITY_FAILED)
    return tuple(reasons)


def _drift(
    cell: "Cell", refs: "list[Cell]", tol: float,
) -> "tuple[str, float, float, float] | None":
    """格子長が基準 (アンカー) の範囲 [min·(1−tol), max·(1+tol)] を外れた最初の軸。無ければ None。

    **軸ごと**に両アンカーの間 (± tol) にあるかを見る — 異方的な変化 (a が伸び b が縮む) の途中の
    フレームは各軸がどちらかのアンカー寄りでも、どちらか一方のアンカーとは全軸で近くない。
    返り値は (軸, 値, 基準の下端, 基準の上端)。
    """
    for k, label in enumerate(_LENGTHS):
        bases = [float(r[k]) for r in refs if r[k] and math.isfinite(float(r[k]))]
        val = float(cell[k])
        if not bases:
            continue
        lo, hi = min(bases), max(bases)
        if not math.isfinite(val):  # 非有限へ発散した格子は暴走そのもの
            return label, val, lo, hi
        if val < lo * (1.0 - tol) or val > hi * (1.0 + tol):
            return label, val, lo, hi
    return None
