"""M10 crossover 経路選定 — 区間の前方/後方フィットを IC (bic) で比較し最良経路を選ぶ (FR-334)。

**設計判断①**: 相集合が異なる前方 (少数相) / 後方 (多相) の比較は **Rwp 生値でなく bic** で行う。
Rwp は自由パラメータ増で単調減少するため、相数の多い後方が必ず勝ち偽相を全域へ広げてしまう。bic は
パラメータ数を罰するので、真に説明力がある転移後のフレームでのみ後方 (新相あり) が勝つ。

- **同一相集合**の区間: パラメータ数が同じ → Rwp 比較は公平 → 毎フレーム Rwp 最小を採用。
- **異相集合**の区間: 区間の**総 bic を最小化する crossover 点**を全探索。L..k は前方 (新相なし)・
  k+1..R は後方 (新相あり) を採用 → 相分率が単調な転移経路。同点は単調性で tie-break。
- **片方向** (端点区間 or 片パス空): 存在する方を全採用。

bic は `AutoRietveldResult` に n_params/chi2 が無いため `chi2 ≈ gof²·(n_obs−n_params)` と相数ベースの
n_params 推定 (base + per_phase·相数) で再構成する (operando `_frame_bic` と同式)。相数ペナルティのみが
前方/後方比較を分けるため、n_params の絶対精度は不要。numpy-only。

**相ごとの admissibility (#290)**: 比較の**前に**各候補フレームを `admissibility.frame_inadmissibility`
で検め、非許容フレームの数が最小の候補だけを比べる (非許容が 0 で済む経路があれば、非許容な経路は
BIC がいくら良くても勝てない)。どちらのパスも満たさないフレームは `CrossoverChoice.unconverged` に
列挙し、`assemble_path` が `FrameRietveldResult.inadmissible` で「収束せず」と印を付ける。

信頼性: 🔵 architecture.md §5 (経路選定, REQ-1009〜1011) / §6 (結合距離ゲート, FR-335/REQ-1013)。
"""

from __future__ import annotations

import dataclasses
import math
from itertools import accumulate
from typing import TYPE_CHECKING, Callable

from ..model import FrameRietveldResult
from .admissibility import pass_judge
from .model import AnchorConfig, CrossoverChoice, Segment, SegmentPass

if TYPE_CHECKING:  # 型注釈専用 — 実行時 import は遅延させ numpy-only を保つ
    from typing import Mapping

    from ...autorietveld.model import PhaseSpec, ValidityReport
    from .model import Anchor

    BondChecker = Callable[..., "ValidityReport"]

__all__ = ["frame_bic", "select_crossover", "assemble_path"]


def frame_bic(fr: FrameRietveldResult, cfg: AnchorConfig) -> float:
    """フレーム結果の bic = chi2 + n_params·ln(n_obs)。chi2=gof²·(n_obs−n_params)。

    n_params = base_params + per_phase_params·相数。n_obs=0 (未設定) or gof 非有限は inf に縮退させず
    penalty=0 の縮退 bic (=chi2) を返す (テストスタブは n_obs を設定して相数ペナルティを効かせる)。
    """
    if not math.isfinite(fr.gof) or fr.refine_failed:
        return float("inf")
    n_obs = max(int(fr.n_obs), 1)
    n_params = cfg.base_params + cfg.per_phase_params * max(len(fr.phase_names), 1)
    dof = max(n_obs - n_params, 1)
    chi2 = fr.gof * fr.gof * dof
    return chi2 + n_params * math.log(n_obs)


def _new_phase_fraction(fr: FrameRietveldResult, new_phases: "frozenset[str]") -> float:
    return sum(float(fr.phase_fractions.get(p, 0.0)) for p in new_phases)


def _is_monotonic(
    inner: "list[int]", s: int, fwd: "dict[int, FrameRietveldResult]",
    bwd: "dict[int, FrameRietveldResult]", new_phases: "frozenset[str]",
    bad_f: "Mapping[int, tuple[str, ...]] | None" = None,
    bad_b: "Mapping[int, tuple[str, ...]] | None" = None,
) -> bool:
    """crossover 位置 s で組んだ経路の新相分率が非減少 (転移方向に単調増加) か。

    admissibility (#290) で非許容のフレームの分率 (ゴースト相を含みうる) は単調性の判定に使わない。
    """
    fracs = []
    for idx, j in enumerate(inner):
        src, bad = (fwd, bad_f) if idx < s else (bwd, bad_b)
        if bad and bad.get(j):
            continue
        fr = src.get(j)
        fracs.append(_new_phase_fraction(fr, new_phases) if fr is not None else 0.0)
    return all(fracs[i] <= fracs[i + 1] + 1e-9 for i in range(len(fracs) - 1))


def _bond_ok_frame(
    fr: FrameRietveldResult,
    specs: "Mapping[str, PhaseSpec]",
    cfg: AnchorConfig,
    checker: "BondChecker",
    cache: dict[tuple[str, int], bool],
    direction: str,
) -> bool:
    """フレームの全相の結合距離/配位数が妥当か (相ごとに精密化セルで検査)。

    構造パス不明の相は検査不能として skip する (偽陰性で経路を落とさない)。1 相でも fail なら False。
    メモ化する — pymatgen 構造読込は高価で、同じフレームが複数の crossover 候補で再評価されるため。
    **キーは (方向, frame_index)**: 同一フレームでも前方 (相少) と後方 (相多) は相集合もセルも
    別物なので、frame_index だけでメモ化すると一方の判定を他方に誤用して健全な経路を棄却する。
    """
    key = (direction, fr.frame_index)
    if key in cache:
        return cache[key]
    ok = True
    for name in fr.phase_names:
        spec = specs.get(name)
        if spec is None:
            continue
        report = checker(
            spec.structure_path, fr.refined_cells.get(name),
            bond_tol_lo=cfg.bond_tol_lo, bond_tol_hi=cfg.bond_tol_hi,
        )
        if not report.passed:
            ok = False
            break
    cache[key] = ok
    return ok


def select_crossover(
    seg: Segment, fwd: SegmentPass, bwd: SegmentPass, cfg: AnchorConfig = AnchorConfig(),
    bond_checker: "BondChecker | None" = None,
) -> CrossoverChoice:
    """区間の前方/後方パスから採用経路 (crossover) を決める。

    :param bond_checker: 結合妥当性判定の注入 (**テスト注入専用**)。None なら
        `autorietveld.validity.check_bond_validity` (pymatgen 遅延 import)。実運用の設定経路は
        `AnchorConfig.require_bond_validity` / `bond_tol_lo` / `bond_tol_hi` で、② `anchored_sequential`
        の `anchor_config` JSON から到達する (callable を ③ に要求しない)。
    """
    inner = list(seg.frame_indices)
    fr_, br_ = dict(fwd.results), dict(bwd.results)
    have_f = any(j in fr_ for j in inner)
    have_b = any(j in br_ for j in inner)

    if not inner or (not have_f and not have_b):
        return CrossoverChoice(None, float("inf"), reason="empty")

    # --- #290 相ごとの admissibility (比較の前に掛ける) ---
    bad_f = _inadmissible(fr_, inner, seg.left, seg.right, cfg)
    bad_b = _inadmissible(br_, inner, seg.right, seg.left, cfg)
    # 経路選定で「使えない」= 非許容 **または精密化の失敗**。失敗は admissibility の理由には
    #   しない (refine_failed で既に可視) が、失敗した fit を収束した fit より優先してはならない。
    unfit_f = {j: bool(bad_f.get(j)) or fr_[j].refine_failed for j in inner if j in fr_}
    unfit_b = {j: bool(bad_b.get(j)) or br_[j].refine_failed for j in inner if j in br_}
    rejected = tuple(
        {"frame": j, "direction": d, "reasons": list(bad[j])}
        for j in inner
        for d, bad in (("forward", bad_f), ("backward", bad_b))
        if bad.get(j)
    )

    def _finish(reason: str, tb: float, directions: "dict[int, str]",
                moved: "tuple[int, ...]", **kw: object) -> CrossoverChoice:
        """採用方向から「収束せず」・動いたフレーム・状態を組み立てる (3 分岐で共有)。"""
        unconverged = {
            j: (bad_f if d == "forward" else bad_b)[j]
            for j, d in directions.items()
            if (bad_f if d == "forward" else bad_b).get(j)
        }
        # 反対側のパスがあり、そちらは使えた (許容かつ収束) = 1 回の crossover の制約で採れなかった
        forced = tuple(
            j for j in inner if j in unconverged
            and j in (br_ if directions[j] == "forward" else fr_)
            and not (unfit_b if directions[j] == "forward" else unfit_f)[j]
        )
        if not cfg.admissibility:
            status = ""
        elif unconverged:
            status = "unconverged"
        elif moved:
            status = "moved"
        else:
            status = "kept"
        return CrossoverChoice(
            total_bic=tb, reason=reason, admissibility=status, rejected=rejected,
            unconverged=unconverged, moved_frames=moved, directions=directions,
            forced_frames=forced,
            **kw,  # type: ignore[arg-type]
        )

    # 片方向のみ (端点区間 or 片パス空) → 存在する方を全採用 (非許容は「収束せず」と印を付ける)
    if have_f != have_b:
        src, d = (fr_, "forward") if have_f else (br_, "backward")
        tb = sum(frame_bic(src[j], cfg) for j in inner if j in src)
        dirs = {j: d for j in inner if j in src}
        return _finish("single_direction", tb, dirs, (), crossover_frame=None)

    left_names = frozenset(seg.left.phase_names) if seg.left is not None else frozenset()
    right_names = frozenset(seg.right.phase_names) if seg.right is not None else frozenset()

    # 同一相集合 → 毎フレーム Rwp 最小 (パラメータ数同一で公平)。ただし許容な方を優先する。
    if left_names == right_names:
        dirs: dict[int, str] = {}
        raw: dict[int, str] = {}
        tb = 0.0
        for j in inner:
            f, b = fr_[j], br_[j]
            old = "forward" if f.rwp <= b.rwp else "backward"  # 旧来の規則 (admissibility なし)
            if not cfg.admissibility:
                raw[j] = dirs[j] = old
            else:
                # raw = 失敗だけを避けた選択 (admissibility の効きを測る基準)。失敗の回避は
                #   admissibility の「動き」に数えない
                raw[j] = (
                    ("forward" if b.refine_failed else "backward")
                    if f.refine_failed != b.refine_failed else old
                )
                f_bad, b_bad = unfit_f[j], unfit_b[j]
                dirs[j] = ("forward" if b_bad else "backward") if f_bad != b_bad else raw[j]
            tb += f.rwp if dirs[j] == "forward" else b.rwp
        moved = tuple(j for j in inner if dirs[j] != raw[j])
        return _finish("rwp_per_frame", tb, dirs, moved, crossover_frame=None)

    # 異相集合 → 総 bic 最小の crossover を全探索 (s = 前方採用する先頭フレーム数)
    new_phases = right_names - left_names
    fb_report = [frame_bic(fr_[j], cfg) for j in inner]  # total_bic の報告は旧来どおり (失敗は inf)
    bb_report = [frame_bic(br_[j], cfg) for j in inner]
    fb, bb = list(fb_report), list(bb_report)
    m = len(inner)
    if cfg.admissibility:
        # 失敗した fit は順位 (失敗の数) で既に数えている — 選択用の bic の和からは外して、残りの
        #   フレームの bic で比べられるようにする (外さないと失敗を避けられない区間で全候補が inf になり、
        #   選択が順番任せになる)。報告する total_bic は外さない
        #   どちらかの方向で失敗したフレームは**両方の**和から外す — 候補が同じフレームの集合の上で
        #   比べられるように (片方だけ外すと、外したフレームの差 (~n_obs) が相集合の比較を呑む)
        failed_any = [fr_[j].refine_failed or br_[j].refine_failed for j in inner]
        fb = [0.0 if f else v for f, v in zip(failed_any, fb)]
        bb = [0.0 if f else v for f, v in zip(failed_any, bb)]
    # 使えない/失敗のフレーム数は累積和で (s ごとに数え直さない)。bic の和は**元の式のまま** —
    #   足す順序を変えると浮動小数の丸めが変わり、admissibility=False でも旧版と別の s を選びうる。
    pre_bad_f = _prefix_counts([bool(bad_f.get(j)) for j in inner])
    suf_bad_b = _suffix_counts([bool(bad_b.get(j)) for j in inner])
    pre_fail_f = _prefix_counts([fr_[j].refine_failed for j in inner])
    suf_fail_b = _suffix_counts([br_[j].refine_failed for j in inner])
    raw_cands: list[tuple[int, float, bool]] = []  # admissibility を一切使わない基準
    cands: list[tuple[int, float, bool]] = []   # 単調性は非許容の分率を除いて判定 (admissibility 用)
    any_bad = cfg.admissibility and (any(bad_f.values()) or any(bad_b.values()))
    rank: list[tuple[int, int]] = []
    for s in range(0, m + 1):
        tb = sum(fb[:s]) + sum(bb[s:])
        raw_cands.append((s, tb, _is_monotonic(inner, s, fr_, br_, new_phases)))
        if any_bad:  # 非許容が無ければ両者は同じ (単調性を 2 度数えない)
            cands.append((s, tb, _is_monotonic(inner, s, fr_, br_, new_phases, bad_f, bad_b)))
        # 順位 = (失敗の数, 非許容の数): 失敗した fit (bic=inf) は収束した非許容の fit より常に悪い。
        #   同数の中で非許容の数が最小の候補だけを比べる (0 で済むなら非許容な経路は勝てない)
        rank.append((pre_fail_f[s] + suf_fail_b[s], pre_bad_f[s] + suf_bad_b[s]))
    if not any_bad:
        cands = raw_cands
    if cfg.admissibility:
        best_rank = min(rank)
        allowed = [c for c in cands if rank[c[0]] == best_rank]
        # admissibility の効きを測る基準 = 失敗だけを避けた bic 最良 (admissibility を使わない;
        #   失敗の回避は「動き」に数えない)
        min_fail = best_rank[0]
        raw_s = _best_candidate([c for c in raw_cands if rank[c[0]][0] == min_fail], cfg)[0]
    else:  # 旧挙動: 基準も選択も全候補の bic 最良 (moved は空)
        allowed = raw_cands
        raw_s = _best_candidate(raw_cands, cfg)[0]
    best_s, best_tb, _ = _best_candidate(allowed, cfg)
    adm_s = best_s  # 結合ゲートの前 (admissibility だけで動いた所を測る)

    # --- FR-335 結合距離/配位数ゲート (REQ-1013) ---
    # bic は「相を増やせば残差は下がる」を罰するが、**増やした相の構造が物理的に有り得るか**は見ない。
    # 崩壊セルの偽相が僅差で勝つ実データ病理 (K₂Mn[Fe(CN)₆]) を、crossover 近傍フレームの
    # 結合距離で棄却する。異相集合 crossover 限定 — 相集合が同一な区間には偽相の混入余地が無い。
    bond_gate = ""
    if cfg.require_bond_validity:
        checker = bond_checker
        if checker is None:
            from ...autorietveld.validity import check_bond_validity as checker  # 遅延 import
        specs = _anchor_specs(seg)
        cache: dict[tuple[str, int], bool] = {}

        def _ok(s: int) -> bool:
            """crossover 近傍 (直前の前方採用フレーム / 直後の後方採用フレーム) が結合妥当か。"""
            frames: list[tuple[str, object]] = []
            if s > 0 and inner[s - 1] in fr_:
                frames.append(("forward", fr_[inner[s - 1]]))
            if s < m and inner[s] in br_:
                frames.append(("backward", br_[inner[s]]))
            return all(
                _bond_ok_frame(f, specs, cfg, checker, cache, direction=d) for d, f in frames
            )

        if _ok(best_s):
            bond_gate = "kept"
        else:
            # 僅差帯 (bic_tie 以内) を走査し最初に結合妥当な候補を採る。
            # **並び順は「単調 → bic 昇順 → s 昇順」**: bic だけで並べると、僅差帯に非単調だが
            # bic 最小の候補があるとそれを掴み、相分率が増減を繰り返す非物理な経路を
            # ゲート ON のときだけ再導入してしまう (REQ-1011 の単調性 tie-break の回帰)。
            # 走査は admissibility を満たす候補 (`allowed`) に限る — 結合ゲートが非許容な経路へ戻さない
            band = sorted(
                ((tb, s, mono) for s, tb, mono in allowed if tb <= best_tb + cfg.bic_tie),
                key=lambda t: (not t[2], t[0], t[1]),
            )
            bond_gate = "no_valid_candidate"
            for tb, s, mono in band:
                if _ok(s):
                    best_s = s
                    bond_gate = "moved"
                    break

    crossover_frame = inner[best_s - 1] if best_s > 0 else None
    onset_frame = inner[best_s] if best_s < m else None
    # 新相の出現として記録する onset (#290): 後方採用のうち使える (失敗でも「収束せず」でもない) かつ
    #   新相の分率 > 0 の最初のフレーム。onset の規則はここ 1 か所 (engine はこれを記録するだけ)。
    phase_onsets: dict[str, int | None] = {p: onset_frame for p in sorted(new_phases)}
    if cfg.admissibility and onset_frame is not None:
        phase_onsets = {
            p: _phase_onset(inner, best_s, br_, bad_b, frozenset({p})) for p in sorted(new_phases)
        }
    # total_bic は**採用経路**の bic を報告する。`best_tb` は僅差帯の基準点 (raw bic 最小) として
    # 走査中ずっと据え置く必要があるので、報告値とは別物 — 単調性 tie-break や結合ゲートで採用 s が
    # 動いたとき、best_tb をそのまま返すと**棄却した別経路の bic** を渡すことになる。③ は
    # `crossovers[].total_bic` で相数選定を検算すると教わっているため、食い違うと検算が狂う。
    adopted_tb = sum(fb_report[:best_s]) + sum(bb_report[best_s:])
    dirs = {j: ("forward" if idx < best_s else "backward") for idx, j in enumerate(inner)}
    # admissibility が動かしたフレーム = 最終の方向が raw bic 最良 (raw_s) と違い、かつその違いが
    # admissibility の選択 (adm_s) に由来するもの。結合ゲートが動かした分は bond_gate が報告する。
    moved = _moved_frames(inner, raw_s, adm_s, best_s)
    return _finish(
        "bic_crossover", adopted_tb, dirs, moved,
        # 報告する単調性は採用経路そのもの (「収束せず」のフレームの分率も含めて) — 選択に使った
        #   非許容を除いた判定ではない
        crossover_frame=crossover_frame, onset_frame=onset_frame, monotonic=raw_cands[best_s][2],
        bond_gate=bond_gate, phase_onset_frames=phase_onsets,
    )


def _phase_onset(
    inner: "list[int]", s: int, br_: "dict[int, FrameRietveldResult]",
    bad_b: "Mapping[int, tuple[str, ...]]", new_phases: "frozenset[str]",
) -> "int | None":
    """後方採用 (inner[s:]) のうち、使える (失敗でも「収束せず」でもない) かつ新相の分率 > 0 の最初の
    フレーム (#290 で記録する新相の onset)。無ければ None。"""
    return next(
        (j for j in inner[s:]
         if j in br_ and not br_[j].refine_failed and not bad_b.get(j)
         and any(float(br_[j].phase_fractions.get(p, 0.0)) > 0.0 for p in new_phases)),
        None,
    )


def _prefix_counts(flags: "list[bool]") -> "list[int]":
    """``out[s]`` = 先頭 s 個のうち真の数 (長さ len+1)。"""
    return list(accumulate(map(int, flags), initial=0))


def _suffix_counts(flags: "list[bool]") -> "list[int]":
    """``out[s]`` = s 番目以降のうち真の数 (長さ len+1)。"""
    return list(accumulate(map(int, reversed(flags)), initial=0))[::-1]


def _moved_frames(inner: "list[int]", raw_s: int, adm_s: int, best_s: int) -> "tuple[int, ...]":
    """admissibility が方向を変えたフレーム: 最終 (best_s) が raw bic 最良 (raw_s) と違い、その違いが
    admissibility の選択 (adm_s) に由来するもの (= 2 つの区間の共通部分)。結合ゲートの移動は除く。"""
    adm_lo, adm_hi = sorted((raw_s, adm_s))
    fin_lo, fin_hi = sorted((raw_s, best_s))
    return tuple(inner[max(adm_lo, fin_lo):min(adm_hi, fin_hi)])


def _best_candidate(
    cands: "list[tuple[int, float, bool]]", cfg: AnchorConfig,
) -> "tuple[int, float, bool]":
    """候補 (s, 総 bic, 単調か) から bic 最小を選ぶ。同点 (bic_tie 以内) は単調な s を優先。

    返す bic は**僅差帯の基準点** (raw bic 最小) — 単調性 tie-break で s が動いても据え置く。
    """
    best_s, best_tb, best_mono = cands[0]
    for s, tb, mono in cands[1:]:
        if tb < best_tb - 1e-9:
            best_tb, best_s, best_mono = tb, s, mono
        elif tb <= best_tb + cfg.bic_tie and mono and not best_mono:
            best_s, best_mono = s, mono  # 同点内は単調な s を優先 (best_tb は据え置き)
    return best_s, best_tb, best_mono


def _anchor_specs(seg: Segment) -> "dict[str, PhaseSpec]":
    """区間の両アンカーの相名→PhaseSpec (結合ゲート用; 左アンカー優先)。admissibility は各パスを
    走らせたアンカー自身の仕様を使う (`admissibility.pass_judge`)。"""
    specs: dict[str, PhaseSpec] = {}
    for anc in (seg.left, seg.right):
        if anc is not None:
            for name, sp in anc.specs_by_name.items():
                specs.setdefault(name, sp)
    return specs


def _inadmissible(
    results: "dict[int, FrameRietveldResult]", inner: "list[int]", start: "Anchor | None",
    other: "Anchor | None", cfg: AnchorConfig,
) -> "dict[int, tuple[str, ...]]":
    """パスの各フレームの非許容理由 (空タプル = 許容)。"""
    if start is None:
        return {}
    judge = pass_judge(start, other, cfg)
    return {j: judge(results[j]) for j in inner if j in results}


def assemble_path(
    seg: Segment, fwd: SegmentPass, bwd: SegmentPass, choice: CrossoverChoice,
) -> dict[int, FrameRietveldResult]:
    """選定結果に従い内側フレーム番号→採用 FrameRietveldResult を組む。"""
    inner = list(seg.frame_indices)
    fr_, br_ = dict(fwd.results), dict(bwd.results)
    out: dict[int, FrameRietveldResult] = {}

    if choice.directions:
        # 選定が記録した採用方向に従う (経路の真実は 1 つ — 理由ごとに組立側で再導出しない)。
        #   記録があるのにフレームが欠けるのは選定と組立の食い違い → KeyError
        missing = [j for j in inner if (j in fr_ or j in br_) and j not in choice.directions]
        if missing:
            raise KeyError(f"CrossoverChoice.directions にフレーム {missing} が無い")
        for j, d in choice.directions.items():
            out[j] = fr_[j] if d == "forward" else br_[j]
    elif choice.reason == "single_direction":  # 方向の記録が無い (手で組んだ/旧版) → 旧来の規則
        src = fr_ if any(j in fr_ for j in inner) else br_
        for j in inner:
            if j in src:
                out[j] = src[j]
    elif choice.reason == "rwp_per_frame":
        for j in inner:
            f, b = fr_[j], br_[j]
            out[j] = f if f.rwp <= b.rwp else b
    elif choice.reason == "bic_crossover":
        s = 0 if choice.crossover_frame is None else inner.index(choice.crossover_frame) + 1
        for idx, j in enumerate(inner):
            out[j] = fr_[j] if idx < s else br_[j]
    # #290: 採用経路で条件を満たさないフレームに「収束せず」の印を付ける (黙って最良を採らない)
    for j, reasons in choice.unconverged.items():
        if j in out:
            out[j] = dataclasses.replace(out[j], inadmissible=tuple(reasons))
    return out
