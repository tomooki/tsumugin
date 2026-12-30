"""M10 crossover 経路選定 — 区間の前方/後方フィットを IC (bic) で比較し最良経路を選ぶ (FR-334)。

**設計判断①**: 相集合が異なる前方 (少数相) / 後方 (多相) の比較は **Rwp 生値でなく bic** で行う。
Rwp は自由パラメータ増で単調減少するため、相数の多い後方が必ず勝ち偽相を全域へ広げてしまう。bic は
パラメータ数を罰するので、真に説明力がある転移後のフレームでのみ後方 (新相あり) が勝つ。

- **同一相集合**の区間: パラメータ数が同じ → Rwp 比較は公平 → 毎フレーム Rwp 最小を採用。
- **異相集合**の区間: 区間の**総 bic を最小化する crossover 点**を全探索。L..k は前方 (新相なし)・
  k+1..R は後方 (新相あり) を採用 → 相分率が単調な転移経路。同点は単調性で tie-break。
- **片方向** (端点区間 or 片パス空): 存在する方を全採用。

bic は `chi2 = gof²·(n_obs−n_params)` から組む。n_params は**実際に精密化した変数の数** (#262, 既定)。
旧来の固定の推定 (base + per_phase·相数) は 1 相あたり 12 変数分を罰し、GOF が 1 を大きく下回るデータ
(esd の過大評価) では全 χ² の半分を消さないと新相が採られなかった。`AnchorConfig.bic_params="fixed"`
で旧来の数え方に戻せる。どちらで選んでも両方の ΔBIC を `CrossoverChoice.delta_bic` に残す。numpy-only。

**相ごとの admissibility (#290, `AnchorConfig.admissibility`; 既定 OFF)**: ON のとき、比較の前に各候補
フレームを `admissibility.pass_inadmissibility` で検め、候補 crossover を (失敗の数, 非許容の数) の
辞書式で絞ってから bic で比べる (非許容が 0 で済む経路があれば非許容な経路は勝てない)。採用経路に
残った非許容フレームは `CrossoverChoice.unconverged` に列挙し、`assemble_path` が
`FrameRietveldResult.inadmissible` で「収束せず」と印を付ける。OFF は旧挙動とビット同一。

信頼性: 🔵 architecture.md §5 (経路選定, REQ-1009〜1011) / §6 (結合距離ゲート, FR-335/REQ-1013)。
"""

from __future__ import annotations

import dataclasses
import math
from typing import TYPE_CHECKING, Callable

from ..model import FrameRietveldResult
from .admissibility import pass_inadmissibility
from .model import AnchorConfig, CrossoverChoice, Segment, SegmentPass

if TYPE_CHECKING:  # 型注釈専用 — 実行時 import は遅延させ numpy-only を保つ
    from typing import Iterable, Mapping

    from ...autorietveld.model import PhaseSpec, ValidityReport
    from .model import Anchor

    BondChecker = Callable[..., "ValidityReport"]

__all__ = ["bic_basis", "bond_valid", "charged_params", "frame_bic", "select_crossover", "assemble_path"]


def frame_bic(
    fr: FrameRietveldResult, cfg: AnchorConfig, basis: "str | None" = None, charged: int = 0,
) -> float:
    """フレーム結果の bic = chi2 + n_params·ln(n_obs)。chi2=gof²·(n_obs−n_params)。

    n_params は ``basis`` (None なら ``cfg.bic_params``) で決まる (#262): ``"refined"`` =
    ``fr.n_params`` (実際に精密化した変数の数。分からないフレームは固定母数へ落とす)、``"fixed"`` =
    base_params + per_phase_params·相数。**フレーム同士を比べるときは `bic_basis` で決めた同じ
    ``basis`` を両方に渡す** (片側だけ固定母数になると罰が不公平)。n_obs=0 (未設定) は penalty=0 の
    縮退 bic (=chi2) を返す。

    ``charged`` (``"refined"`` のときだけ効く): 罰に使う母数の下限 (`charged_params`)。χ² の復元には
    常に実際の数を使う。
    """
    if not math.isfinite(fr.gof) or fr.refine_failed:
        return float("inf")
    n_obs = max(int(fr.n_obs), 1)
    n_params = _bic_n_params(fr, cfg, basis or cfg.bic_params)
    dof = max(n_obs - n_params, 1)
    chi2 = fr.gof * fr.gof * dof
    if (basis or cfg.bic_params) == "refined":
        n_params = max(n_params, charged)
    return chi2 + n_params * math.log(n_obs)


def _bic_n_params(fr: FrameRietveldResult, cfg: AnchorConfig, basis: str) -> int:
    if basis == "refined" and fr.n_params > 0:
        return int(fr.n_params)
    return cfg.base_params + cfg.per_phase_params * max(len(fr.phase_names), 1)


def bic_basis(frames: "Iterable[FrameRietveldResult]", cfg: AnchorConfig) -> str:
    """比べるフレーム全部に使う bic の母数の数え方 (`BIC_PARAMS`)。

    実際の変数の数が 1 つでも分からなければ全体を固定母数にする。失敗した fit は bic が inf で
    母数を使わないので数えない。
    """
    if cfg.bic_params != "refined":
        return cfg.bic_params
    usable = (f for f in frames if not f.refine_failed and math.isfinite(f.gof))
    return "refined" if all(f.n_params > 0 for f in usable) else "fixed"


def _free_fractions(fr: FrameRietveldResult) -> int:
    """自由な相分率の数。和=1 で 1 つ、``lock_fractions`` (総量の拘束) が効けばさらに 1 つ減る。"""
    locked = fr.alkali_constraint_applied == "lock_fractions"
    return max(len(fr.phase_names) - 1 - int(locked), 0)


def charged_params(f: FrameRietveldResult, b: FrameRietveldResult) -> "tuple[int, int] | None":
    """相集合の違う 2 つの fit の罰に使う母数 (前方, 後方) (#262)。

    段の受理は Rwp で決まるので、2 つの fit で**受理された段が違う**ことがある。相を足した側で
    プロファイルや格子の段が revert されると総数は少ない相数の側を下回り、足した相の罰が 0 や負に
    なる (合成データの実測: 1 相 15 変数・2 相 13 変数)。相の有無と関係ない差なので、相集合が
    包含関係にあるとき、多い側の数は「少ない側の数 + 増えた自由な相分率 + 足した相の変数」を
    下回らせない。

    包含関係に無い (A→B の入れ替わり) ときは「少ない側」が無いので、相に属さない変数と共通の相の
    変数を**両側とも多い方**にそろえ、違う相の変数だけで差が付くようにする。

    必要な相ごとの数 (``phase_n_params``) が無ければ ``None`` — 相の罰を決められないので、呼び出し側は
    固定母数へ落とす。失敗した fit は bic が inf で母数を使わないので、実際の数をそのまま返す。
    """
    nf, nb = int(f.n_params), int(b.n_params)
    names_f, names_b = frozenset(f.phase_names), frozenset(b.phase_names)
    if names_f == names_b or f.refine_failed or b.refine_failed:
        return nf, nb
    nested = names_f < names_b or names_b < names_f
    for fr, names in ((f, names_f), (b, names_b)):
        needed = names - (names_f & names_b) if nested else names
        if not needed <= fr.phase_n_params.keys():
            return None

    def own(fr: FrameRietveldResult, names: "frozenset[str]") -> int:
        return sum(int(fr.phase_n_params[p]) for p in names)

    df, db = _free_fractions(f), _free_fractions(b)
    if names_f < names_b:
        return nf, max(nb, nf + max(db - df, 0) + own(b, names_b - names_f))
    if names_b < names_f:
        return max(nf, nb + max(df - db, 0) + own(f, names_f - names_b)), nb
    shared = names_f & names_b
    common = max(nf - own(f, names_f) - df, nb - own(b, names_b) - db)
    common += sum(max(int(f.phase_n_params[p]), int(b.phase_n_params[p])) for p in shared)
    return common + own(f, names_f - shared) + df, common + own(b, names_b - shared) + db


def _delta_bic(
    f: FrameRietveldResult, b: FrameRietveldResult, cfg: AnchorConfig,
) -> "dict[str, object]":
    """1 フレームの ΔBIC (後方 − 前方) を両方の数え方で (#262)。定まらない差は None。"""
    charged = charged_params(f, b)
    cf, cb = charged or (int(f.n_params), int(b.n_params))

    def diff(basis: str) -> "float | None":
        value = frame_bic(b, cfg, basis, cb) - frame_bic(f, cfg, basis, cf)
        return value if math.isfinite(value) else None

    known = charged is not None and f.n_params > 0 and b.n_params > 0
    return {
        "frame": f.frame_index, "refined": diff("refined") if known else None,
        "fixed": diff("fixed"),
        "n_params_forward": int(f.n_params), "n_params_backward": int(b.n_params),
        "n_charged_forward": cf, "n_charged_backward": cb,
    }


def _new_phase_fraction(fr: FrameRietveldResult, new_phases: "frozenset[str]") -> float:
    return sum(float(fr.phase_fractions.get(p, 0.0)) for p in new_phases)


def _is_monotonic(
    inner: "list[int]", s: int, fwd: "dict[int, FrameRietveldResult]",
    bwd: "dict[int, FrameRietveldResult]", new_phases: "frozenset[str]",
) -> bool:
    """crossover 位置 s で組んだ経路の新相分率が非減少 (転移方向に単調増加) か。"""
    fracs = []
    for idx, j in enumerate(inner):
        src = fwd if idx < s else bwd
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


def bond_valid(fr: FrameRietveldResult, specs: "Iterable[PhaseSpec]", cfg: AnchorConfig) -> bool:
    """1 フレームの結合距離/配位数が妥当か (`select_crossover` の結合ゲートと同じ判定)。"""
    from ...autorietveld.validity import check_bond_validity  # 遅延 import

    by_name = {s.phase_name: s for s in specs}
    return _bond_ok_frame(fr, by_name, cfg, check_bond_validity, {}, direction="")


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

    # --- #290 相ごとの admissibility (ON のときだけ; OFF は以下すべて旧挙動) ---
    adm = cfg.admissibility
    bad_f = _inadmissible(fr_, inner, seg.left, seg.right, cfg) if adm else {}
    bad_b = _inadmissible(br_, inner, seg.right, seg.left, cfg) if adm else {}
    rejected = tuple(
        {"frame": j, "direction": d, "reasons": list(bad[j])}
        for j in inner
        for d, bad in (("forward", bad_f), ("backward", bad_b))
        if bad.get(j)
    )

    def _with_adm(choice: CrossoverChoice, adopted: "dict[int, tuple[str, ...]]") -> CrossoverChoice:
        if not adm:
            return choice
        unconverged = {j: r for j, r in adopted.items() if r}
        return dataclasses.replace(
            choice, admissibility="unconverged" if unconverged else "kept",
            rejected=rejected, unconverged=unconverged,
        )

    # 片方向のみ (端点区間 or 片パス空) → 存在する方を全採用 (非許容は「収束せず」と印を付ける)
    if have_f != have_b:
        src, bad = (fr_, bad_f) if have_f else (br_, bad_b)
        basis = bic_basis((src[j] for j in inner if j in src), cfg)
        tb = sum(frame_bic(src[j], cfg, basis) for j in inner if j in src)
        return _with_adm(
            CrossoverChoice(None, tb, reason="single_direction", bic_basis=basis), dict(bad)
        )

    left_names = frozenset(seg.left.phase_names) if seg.left is not None else frozenset()
    right_names = frozenset(seg.right.phase_names) if seg.right is not None else frozenset()

    # 同一相集合 → 毎フレーム Rwp 最小 (パラメータ数同一で公平)。ON では許容な方を優先
    if left_names == right_names:
        if not adm:
            tb = sum(min(fr_[j].rwp, br_[j].rwp) for j in inner)
            return CrossoverChoice(None, tb, reason="rwp_per_frame")
        tb = 0.0
        adopted: dict[int, tuple[str, ...]] = {}
        for j in inner:
            # 精密化の失敗も「使えない」と数える (収束した非許容の fit より失敗を優先しない)
            use_fwd = _rwp_pick(fr_[j], br_[j], bool(bad_f.get(j)) or fr_[j].refine_failed,
                                bool(bad_b.get(j)) or br_[j].refine_failed)
            tb += fr_[j].rwp if use_fwd else br_[j].rwp
            adopted[j] = (bad_f if use_fwd else bad_b).get(j, ())
        return _with_adm(CrossoverChoice(None, tb, reason="rwp_per_frame"), adopted)

    # 異相集合 → 総 bic 最小の crossover を全探索 (s = 前方採用する先頭フレーム数)
    new_phases = right_names - left_names
    basis = bic_basis((src[j] for src in (fr_, br_) for j in inner), cfg)
    charged = [charged_params(fr_[j], br_[j]) for j in inner]
    if any(c is None for c in charged):
        basis = "fixed"  # 相ごとの数が無く、足した相の罰を決められない
    pairs = [c or (0, 0) for c in charged]
    fb = [frame_bic(fr_[j], cfg, basis, c[0]) for j, c in zip(inner, pairs)]
    bb = [frame_bic(br_[j], cfg, basis, c[1]) for j, c in zip(inner, pairs)]
    m = len(inner)
    cands: list[tuple[int, float, bool]] = []
    for s in range(0, m + 1):
        tb = sum(fb[:s]) + sum(bb[s:])
        mono = _is_monotonic(inner, s, fr_, br_, new_phases)
        cands.append((s, tb, mono))
    # #290 (ON): 候補を (失敗の数, 非許容の数) の辞書式で絞る — 失敗した fit は収束した非許容の fit
    #   より常に悪く、非許容が 0 で済む経路があれば非許容な経路は勝てない。OFF は全候補 (旧挙動)。
    pool = cands
    if adm:
        def _rank(s: int) -> "tuple[int, int]":
            fwd_part, bwd_part = inner[:s], inner[s:]
            fails = sum(fr_[j].refine_failed for j in fwd_part) + sum(br_[j].refine_failed for j in bwd_part)
            bads = sum(bool(bad_f.get(j)) for j in fwd_part) + sum(bool(bad_b.get(j)) for j in bwd_part)
            return fails, bads

        ranks = {c[0]: _rank(c[0]) for c in cands}
        best_rank = min(ranks.values())
        pool = [c for c in cands if ranks[c[0]] == best_rank]
    best_tb = float("inf")
    best_s = pool[0][0]
    best_mono = False
    for s, tb, mono in pool:
        if tb < best_tb - 1e-9:
            best_tb, best_s, best_mono = tb, s, mono
        elif tb <= best_tb + cfg.bic_tie and mono and not best_mono:
            best_s, best_mono = s, mono  # 同点内は単調な s を優先 (best_tb は据え置き)

    # --- FR-335 結合距離/配位数ゲート (REQ-1013) ---
    # bic は「相を増やせば残差は下がる」を罰するが、**増やした相の構造が物理的に有り得るか**は見ない。
    # 崩壊セルの偽相が僅差で勝つ実データ病理 (K₂Mn[Fe(CN)₆]) を、crossover 近傍フレームの
    # 結合距離で棄却する。異相集合 crossover 限定 — 相集合が同一な区間には偽相の混入余地が無い。
    bond_gate = ""
    if cfg.require_bond_validity:
        checker = bond_checker
        if checker is None:
            from ...autorietveld.validity import check_bond_validity as checker  # 遅延 import
        specs = {}
        for anc in (seg.left, seg.right):
            if anc is not None:
                for sp in anc.phase_specs:
                    specs.setdefault(sp.phase_name, sp)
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
            band = sorted(  # admissibility ON では絞った候補 (`pool`) の中だけ
                ((tb, s, mono) for s, tb, mono in pool if tb <= best_tb + cfg.bic_tie),
                key=lambda t: (not t[2], t[0], t[1]),
            )
            bond_gate = "no_valid_candidate"
            for tb, s, mono in band:
                if _ok(s):
                    best_s, best_mono = s, mono
                    bond_gate = "moved"
                    break

    crossover_frame = inner[best_s - 1] if best_s > 0 else None
    onset_frame = inner[best_s] if best_s < m else None
    # total_bic は**採用経路**の bic を報告する。`best_tb` は僅差帯の基準点 (raw bic 最小) として
    # 走査中ずっと据え置く必要があるので、報告値とは別物 — 単調性 tie-break や結合ゲートで採用 s が
    # 動いたとき、best_tb をそのまま返すと**棄却した別経路の bic** を渡すことになる。③ は
    # `crossovers[].total_bic` で相数選定を検算すると教わっているため、食い違うと検算が狂う。
    adopted_tb = cands[best_s][1]
    choice = CrossoverChoice(
        crossover_frame=crossover_frame, total_bic=adopted_tb, onset_frame=onset_frame,
        monotonic=best_mono, reason="bic_crossover", bond_gate=bond_gate, bic_basis=basis,
        delta_bic=tuple(_delta_bic(fr_[j], br_[j], cfg) for j in inner),
    )
    adopted = {j: (bad_f if idx < best_s else bad_b).get(j, ()) for idx, j in enumerate(inner)}
    return _with_adm(choice, adopted)


def _inadmissible(
    results: "dict[int, FrameRietveldResult]", inner: "list[int]", start: "Anchor | None",
    other: "Anchor | None", cfg: AnchorConfig,
) -> "dict[int, tuple[str, ...]]":
    """パスの各フレームの非許容理由 (空タプル = 許容)。"""
    if start is None:
        return {}
    return {j: pass_inadmissibility(results[j], start, other, cfg) for j in inner if j in results}


def _rwp_pick(f: FrameRietveldResult, b: FrameRietveldResult, f_bad: bool, b_bad: bool) -> bool:
    """同一相集合区間のフレーム選択: 許容な方を優先し、同格なら Rwp の小さい方 (True = 前方)。"""
    if f_bad != b_bad:
        return not f_bad
    return f.rwp <= b.rwp


def assemble_path(
    seg: Segment, fwd: SegmentPass, bwd: SegmentPass, choice: CrossoverChoice,
) -> dict[int, FrameRietveldResult]:
    """選定結果に従い内側フレーム番号→採用 FrameRietveldResult を組む。"""
    inner = list(seg.frame_indices)
    fr_, br_ = dict(fwd.results), dict(bwd.results)
    out: dict[int, FrameRietveldResult] = {}

    if choice.reason == "single_direction":
        src = fr_ if any(j in fr_ for j in inner) else br_
        for j in inner:
            if j in src:
                out[j] = src[j]
        return _mark(out, choice)
    if choice.reason == "rwp_per_frame":
        rejected = {(r["frame"], r["direction"]) for r in choice.rejected}
        on = bool(choice.admissibility)  # OFF (""): 旧規則 (Rwp 最小) のまま
        for j in inner:
            f, b = fr_[j], br_[j]
            use_fwd = _rwp_pick(
                f, b, (j, "forward") in rejected or (on and f.refine_failed),
                (j, "backward") in rejected or (on and b.refine_failed),
            )
            out[j] = f if use_fwd else b
        return _mark(out, choice)
    if choice.reason == "bic_crossover":
        s = 0 if choice.crossover_frame is None else inner.index(choice.crossover_frame) + 1
        for idx, j in enumerate(inner):
            out[j] = fr_[j] if idx < s else br_[j]
        return _mark(out, choice)
    return out


def _mark(
    out: "dict[int, FrameRietveldResult]", choice: CrossoverChoice,
) -> "dict[int, FrameRietveldResult]":
    """#290: 採用経路で条件を満たさないフレームに「収束せず」の印を付ける (黙って最良を採らない)。"""
    for j, reasons in choice.unconverged.items():
        if j in out:
            out[j] = dataclasses.replace(out[j], inadmissible=tuple(reasons))
    return out
