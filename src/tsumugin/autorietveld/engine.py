"""GSAS-II 駆動の自動 Rietveld エンジン (M7)。

HistogramSpec/PhaseSpec を GSAS-II プロジェクトに変換し、段階解放レシピ (recipe.py) の
宣言的フラグを GSAS-II 呼び出しへ翻訳して順に精密化する。各段階で Rwp が悪化した場合は
直前スナップショット (.gpx コピー) へ revert して当該段階なしで継続する (REQ-105 / FR-202)。
精密化失敗は例外でなく chi2=inf 相当 (converged=False, rwp=inf) に変換しガードレール的に
扱う (REQ-403)。全段階遷移を Ledger へ追記する (NFR-105)。

GSAS-II は本モジュール内で遅延 import するため、tsumugin コア import は numpy のみを維持する。

信頼性: 🔵 T1 プロトタイプの段階進行 (Rwp 45→13.7→11.2→9.84) を production 化。
"""

from __future__ import annotations

import contextlib
import math
import re
import shutil
import tempfile
import warnings
from dataclasses import dataclass, field
from dataclasses import replace as _dc_replace
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

import numpy as np

from .._json import finite_or_none
from ..gpxstore import ArtifactPlan, GpxContext, ManifestEntry, active_context, plan_output
from ..gpxstore import read_manifest
from ..gpxstore import record_artifact as _record_artifact
from ..gpxstore import unique_path as _unique_path  # TOPAS の CIF の書き出しと共有する名前の付け方
from ..store import Ledger
from .absorption import apply_absorption_correction
from .atomrows import (
    atom_labels,
    atom_row,
    coord_esd_states,
    free_index_from_site_symmetry,
    tied_axis_groups,
)
from .bounds import (
    BoundHit,
    BoxBound,
    GSAS_SIZE_WRITEBACK_RANGE,
    SizeWritebackClamp,
    cell_box_bounds,
    detect_bound_hits,
    detect_size_writeback_clamps,
    displacement_box_bounds,
    negative_iso_mustrain,
    size_strain_box_bounds,
)
from .diagnostics import (
    CovarianceRecord,
    RefinementDiagnostics,
    WeakVariable,
    data_term_rwp,
    included_rwp,
    read_covariance_record,
    read_diagnostics,
    read_variable_esds,
    read_variable_values,
    split_weak_variables,
)
from .model import (
    AutoRietveldResult,
    CellEsd,
    CoordEsd,
    FinalPolish,
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
    StabilityOptions,
    StageResult,
    ValidityReport,
    atomic_number,
    check_phase_spec_labels,
    check_unique_atom_labels,
    element_rank_labels,
    resolve_uiso_targets,
)
from .blas import blas_thread_report, with_blas_threads
from .recipe import (
    build_recipe,
    check_flag_false_values,
    check_preferred_orientation_values,
    refuse_topas_only_flag_values,
    check_phase_scoped_flags,
    validate_correlation_groups,
)
from .restraint_dlg import RefineProgressStub
from .contacts import SiteAtom, short_contact_warnings
from .constraint_groups import (
    AtomSite,
    merge_equiv_groups,
    partially_released_groups,
    polar_origin_constraints,
    refuse_polar_origin_with_ranked_coords,
    unknown_labels,
)
from ..errors import InvalidPhaseSpecError
from .stagepolicy import (
    StageMetrics,
    cell_failure_phase,
    check_freeze_threshold,
    decide_stage,
    failed_stage_warnings,
    next_cell_hold,
    revert_reason,
    reverted_after_clamp,
    should_refine_cell,
)
from .validity import (
    check_initial_uiso,
    check_profile_physicality,
    check_validity,
    warn_occupancy_uiso_coupling,
)


def _g2sc():
    """遅延 import + 出力抑制済みの GSASIIscriptable モジュール。"""
    from GSASII import GSASIIscriptable as G2sc

    try:
        G2sc.SetPrintLevel("none")
    except Exception:
        pass
    return G2sc


def _snap_special_positions(spec: PhaseSpec, out_dir: Path):
    """GSAS に渡す前に CIF の原子を特殊位置へ射影する (CIF 以外は記録だけして素通し)。"""
    from .special_positions import SnapReport, snap_for_gsas

    if spec.format_hint.upper() != "CIF":
        return SnapReport(
            phase=spec.phase_name, status="skipped", path=spec.structure_path,
            source=spec.structure_path,
            reason=f"format_hint={spec.format_hint!r} (CIF 以外は射影しない)",
        )
    return snap_for_gsas(spec.structure_path, out_dir, phase_name=spec.phase_name)


class RefinementFailedError(RuntimeError):
    """GSAS-II の精密化が失敗したことを示す (段階ごとの inf 化 → revert 経路に載せるため)。"""


def _refine_failure_message(ok: object, rvals: object) -> str | None:
    """``GSASIIstrMain.Refine`` の戻り値 ``(OK, Rvals)`` を失敗文 (or None) に写す。

    ``OK`` が偽なら失敗。GSAS の ``Rvals['msg']`` があれば理由として添える (ledger に残す)。
    msg が無くても**失敗は失敗**として扱う (沈黙させない)。
    """
    if ok:
        return None
    msg = ""
    if isinstance(rvals, Mapping):
        msg = str(rvals.get("msg", "") or "").strip()
    return f"GSAS-II 精密化が失敗を返しました: {msg}" if msg else "GSAS-II 精密化が失敗を返しました"


@contextlib.contextmanager
def _capture_refine_status(_module: object | None = None, dlg: object | None = None):
    """``GSASIIstrMain.Refine`` の戻り値を捕まえる scoped パッチ (``{"ok","msg","calls"}`` を yield)。

    **なぜ必要か (CaTeO3 frame180 実測)**: GSAS-II の ``G2Project.refine`` は
    ``G2strMain.Refine(self.filename, makeBack=makeBack)`` を**戻り値を受け取らずに**呼ぶ。
    ``Refine`` は失敗を例外でなく ``(False, {'msg': …})`` で返すため (実測:
    ``'divide by zero encountered in scalar divide'`` / ``'**** ERROR: Refinement failed ****'``)、
    **失敗しても例外が飛ばない**。その場合 ``Refine`` は covData を書かずに戻るので gpx の
    ``Covariance`` は前段のまま残り、`_rvals` は**前段とビット同一**の rwp/gof/n_params を返す。
    段階ループは「悪化していない」と判断して revert しないため、**その段で立てた精密化フラグが
    残ったまま次段へ進み、以降の全段が同じ理由で失敗し続ける** (実測: 二相試行が S2 以降 7 段
    すべて no-op = 相分率と背景しか精密化されていない fit が「完走」した)。Rwp にも
    ``reverted`` フラグにも一切現れない。

    ここで戻り値を捕まえて `RefinementFailedError` に変換すると、既存の
    ``except Exception → chi2=inf → 直前スナップショットへ revert + ledger`` 経路にそのまま
    載る (CLAUDE.md 不変条件「精密化バックエンドの失敗は例外でなく chi2=inf の結果に変換し、
    ガードレールに処理させる」)。revert はフラグごと巻き戻すので**後続段の連鎖失敗も止まる**。

    **同じパッチ点で ``dlg`` も注入する** (REQ-SAR-203): ``G2Project.refine`` は
    ``G2strMain.Refine(self.filename, makeBack=makeBack)`` としか呼ばず ``dlg`` を渡す口が無い。
    ``Refine`` 自身は ``dlg`` を公開パラメータに持つので、既にここで包んでいる呼び出しへ
    キーワードとして挿し込むのが**唯一の非侵襲な経路**である (GSAS 本体を書き換えない)。
    ``dlg`` を渡すと ``Refine`` は成功時に ``(True, Rvals)`` を返す (無指定時は暗黙 ``None``) が、
    失敗判定は既存の `_refine_failure_message` がそのまま扱える。

    :param _module: パッチ対象モジュール (テスト注入用)。None なら ``GSASII.GSASIIstrMain``
    :param dlg: 注入する duck-typed プログレス受け口 (`restraint_dlg.RefineProgressStub`)。
        None (既定) なら**一切触らない** = 現行と完全に同一の呼び出し。既に ``dlg`` が
        与えられている呼び出し (位置引数 2 個目/キーワード) は上書きしない — GSAS 内部の
        ``Refine(..., None, allDerivs=True)`` のような別用途を壊さないため
    :returns: ``{"ok": bool, "msg": str, "calls": int}``。1 回でも失敗があれば ``ok=False``。
        GSAS 不在・``Refine`` 属性なし・一度も呼ばれなかった場合は **fail open** (``ok=True``)
    """
    status: dict[str, object] = {"ok": True, "msg": "", "calls": 0}
    mod = _module
    if mod is None:
        try:
            from GSASII import GSASIIstrMain as mod  # type: ignore[no-redef]
        except Exception:  # noqa: BLE001 — GSAS 不在は fail open (numpy-only 経路を壊さない)
            mod = None
    if mod is None or not hasattr(mod, "Refine"):
        yield status
        return

    original = mod.Refine

    def _wrapped(*args, **kwargs):
        if dlg is not None and len(args) < 2 and "dlg" not in kwargs:
            kwargs["dlg"] = dlg
        out = original(*args, **kwargs)
        status["calls"] = int(status["calls"]) + 1  # type: ignore[arg-type]
        ok = out[0] if isinstance(out, tuple) and out else True
        rvals = out[1] if isinstance(out, tuple) and len(out) > 1 else None
        failure = _refine_failure_message(ok, rvals)
        if failure is not None and status["ok"]:
            status["ok"] = False
            status["msg"] = failure
        return out

    mod.Refine = _wrapped
    try:
        yield status
    finally:
        mod.Refine = original


def _rvals(gpx) -> tuple[float, float, int]:
    """精密化後の (Rwp, GOF, nvar) を Covariance から取り出す。"""
    cov = gpx.data["Covariance"]["data"]
    rv = cov.get("Rvals", {})
    rwp = float(rv.get("Rwp", float("inf")))
    gof = float(rv.get("GOF", float("inf")))
    nvar = len(cov.get("varyList", []))
    return rwp, gof, nvar


def _data_rwp(gpx, rwp: float, *, split: bool) -> "tuple[float, float | None, float]":
    """段の判定に使う **データ項 Rwp** と、penalty 込みの生 Rwp / penalty 量を返す。

    :param split: 分離を試みるか。**``StabilityOptions.enable_restraints`` が真のときだけ真**に
        すること。penalty が χ² に入るのは ``dlg`` を渡した精密化だけであり、渡していない
        精密化でも ``Rvals['RestraintSum']`` はゲートの外で報告される (実測 4.66e9) ため、
        フラグを見ずに引くと**拘束を登録しただけの既定経路で値が変わる**。
        偽なら `Rvals` を 1 度も読まず ``(rwp, None, 0.0)`` を返す = 現行とビット同一。
    :returns: ``(データ項 Rwp, penalty 込み Rwp or None, RestraintSum)``。
        第 2 要素は**実際に penalty が分離できたときだけ**非 None (None = 分離不要)。
    """
    if not split or not math.isfinite(rwp):
        return rwp, None, 0.0
    try:
        rv = gpx.data["Covariance"]["data"].get("Rvals", {})
    except (KeyError, TypeError, AttributeError):  # 共分散なし → 分離材料なし (fail open)
        return rwp, None, 0.0
    penalty = float(rv.get("RestraintSum", 0.0) or 0.0)
    data = data_term_rwp(rwp, rv.get("chisq"), penalty)
    if data is None or data == rwp:
        return rwp, None, penalty
    return data, rwp, penalty


def _included_rwp(g2hists, rwp: float) -> "tuple[float | None, tuple[str, ...]]":
    """除外窓を使った fit の Rwp を残した点だけで測り直し、警告と組で返す (#192)。"""
    try:
        rows = []
        for hist in g2hists:
            x, yobs, weight = hist.data["data"][1][:3]
            factor = float(hist.data["data"][0].get("wtFactor", 1.0))
            limits = hist.data["Limits"]
            rows.append((x, yobs, factor * np.ma.getdata(weight), limits[1], limits[2:]))
        if not any(len(r[4]) for r in rows):
            return None, ()
        value = included_rwp(rwp, rows)
    except Exception as exc:  # noqa: BLE001 — 観測の失敗でフィットを落とさない。黙りもしない
        return None, (f"除外窓の外だけの Rwp を計算できませんでした ({type(exc).__name__}: {exc})",)
    if value is None:
        return None, ("除外窓の外だけの Rwp を計算できません (報告値が有限でないか、残した点が無い)",)
    return value, (
        f"除外窓を使っているため、報告 Rwp {rwp:.2f}% は小さく出ています — 残した点だけでは {value:.2f}% "
        "(rwp_included)。受理基準と、除外窓の違う fit との比較にはこちらを使う",
    )


def _restraint_sum(gpx) -> float:
    """gpx の現在状態の ``Rvals['RestraintSum']`` (= penalty の二乗和) を返す。

    最終報告 (`AutoRietveldResult.final_restraint_penalty`) を「採用状態」に揃えるための
    読み出し。共分散が無い/読めない場合は 0.0 へ縮退する (fail open)。
    """
    try:
        rv = gpx.data["Covariance"]["data"].get("Rvals", {})
        return float(rv.get("RestraintSum", 0.0) or 0.0)
    except (KeyError, TypeError, AttributeError, ValueError):
        return 0.0


def _converged(gpx) -> bool:
    cov = gpx.data["Covariance"]["data"]
    return bool(cov.get("Rvals", {}).get("converged", True))


def _nobs(gpx) -> int:
    """精密化に用いた実観測点数 (全ヒストグラム総和) を Covariance の Rvals から取り出す。

    レンジ制限 (two_theta_limits) 適用後の点数を反映する。未取得は 0 (利用側が代替源へ縮退)。
    """
    rv = gpx.data["Covariance"]["data"].get("Rvals", {})
    try:
        return int(rv.get("Nobs", 0))
    except (TypeError, ValueError):
        return 0


@dataclass
class _ClampLog:
    """`_refine_once` が 1 段の中で溜める「GSAS が Rvals の後で丸めた変数」の記録 (可変・段ローカル)。

    :param bound_raw: 箱 (``parmMin``/``parmMax``) の外へ出て凍結された変数 → **丸める前**の値
        (値が読めなければ NaN)。回し直すと varyList から消えるので、ここにしか残らない
    :param bound_rwps: 箱の丸めが起きた精密化の (生の) Rwp。gpx に存在しない状態の値
    :param size_rounds: 書き戻しの丸め (`detect_size_writeback_clamps`) の回ごとの検出
    :param size_pinned: engine が置き直して凍結した Size
    :param unresolved: 置き直せずに残った丸め (空でなければ記録 Rwp の状態を保存できていない)
    :param held_occupancy_esd: 占有率が 0–1 の境界で止まったため esd を失った占有率 (拘束で結ばれた相手を
        含む) → **止める前の** esd。回し直した共分散には無いが、データがその占有率をどれだけ決めているかは
        変わらない。落とすとアルカリ量の誤差伝播 (`insitu.charge`) がその寄与を黙って 0 にする
    :param retries: 初期 λ を上げた再試行で通った精密化の、初回の失敗理由
    """

    bound_raw: dict[str, float] = field(default_factory=dict)
    bound_rwps: list[float] = field(default_factory=list)
    size_rounds: list[tuple[SizeWritebackClamp, ...]] = field(default_factory=list)
    size_pinned: list[str] = field(default_factory=list)
    unresolved: tuple[SizeWritebackClamp, ...] = ()
    held_occupancy_esd: dict[str, float] = field(default_factory=dict)
    retries: list[str] = field(default_factory=list)

    @property
    def variables(self) -> set[str]:
        """境界値・置き直した値で凍結された変数。"""
        return set(self.bound_raw) | set(self.size_pinned)

    def notes(self) -> list[str]:
        """段の note に足す語 (段ループ・最終研磨・プローブで同じ書き方にする)。"""
        out: list[str] = []
        if self.bound_raw:
            out.append(f"bound_refit={len(self.bound_raw)}")
        if self.size_pinned:
            out.append(f"size_pinned={len(set(self.size_pinned))}")
        if self.retries:
            out.append(f"lm_retry={len(self.retries)}")
        return out


def _refine_once(
    gpx, dlg: object | None = None, clamps: "_ClampLog | None" = None, *, strict: bool = True
) -> None:
    """精密化し、**記録される Rwp が保存状態の Rwp になる**まで回し直す (#263 / #265 / #214)。

    GSAS は精密化の結果を 2 か所で、**Rvals を計算した後に**黙って書き換える:

    - `GSASIIstrMain.dropOOBvars`: 箱 (格子・変位・サイズ・占有率・``profile_bounds``) の外へ出た
      変数を境界値へ丸めて凍結する
    - `GSASIIstrIO.SetHistogramPhaseData`: Size を ``[0.001, 10]`` µm へ丸める

    どちらも再評価しないので、そのままだと Rwp・Ycalc・共分散は丸める前、格子などの保存値は丸めた後を
    指す。段の判定が実際より良い Rwp で行われ、次の段は悪い開始点から始まって revert され続ける。
    丸めが起きたら、その変数を丸めた値で凍結したまま (= varyList から外れる) 残りの変数を精密化し直す。
    回し直しで別の変数が外へ出れば繰り返す。1 回ごとに変数が 1 つ以上減るので必ず止まる。
    **丸めが起きなければ 1 回で返り、何も変えない。**

    変数が途中で減るので、**元の変数集合のままの共分散・シフトが要る検査** (`posthoc_shift_esd`・
    反証プローブ) は `_refine_with_retry` を使う。

    :param clamps: 丸めと再試行の記録先。結果を返す呼び手は渡して note と結果に出すこと
    :param strict: 置き直せない丸めが残ったら `RefinementFailedError` を送出する (状態と食い違う Rwp を
        返さない)。False なら ``clamps.unresolved`` を見て呼び手が扱う (段ループの ``gate:size_clamp``)
    """
    log = clamps if clamps is not None else _ClampLog()
    occupancy_esds: dict[str, float] = {}
    while True:
        frozen_before = _frozen_variables(gpx)
        first_error = _refine_with_retry(gpx, dlg, keep_partial_retry=True)
        if first_error:
            log.retries.append(first_error)
        dropped = sorted(_frozen_variables(gpx) - frozen_before)
        values = read_variable_values(gpx)
        log.unresolved = detect_size_writeback_clamps(values)
        if not dropped and not log.unresolved:
            if occupancy_esds:
                left = read_variable_esds(gpx)
                log.held_occupancy_esd.update(
                    {n: v for n, v in occupancy_esds.items() if n not in left}
                )
            return
        if dropped:
            log.bound_raw.update({n: values.get(n, float("nan")) for n in dropped})
            log.bound_rwps.append(_rvals(gpx)[0])
            if any("::Afrac:" in n for n in dropped):
                for n, v in read_variable_esds(gpx).items():
                    if "::Afrac:" in n:
                        occupancy_esds.setdefault(n, v)
        pinned: list[str] = []
        if log.unresolved:
            found = tuple(_clip_pin_to_box(gpx, c) for c in log.unresolved)
            pinned = _pin_clamped_sizes(gpx, found)
            log.size_rounds.append(found)
            log.size_pinned.extend(pinned)
        if not dropped and not pinned:
            break  # 1 つも凍結できない → 回しても同じ結果になる
    if strict:
        names = ", ".join(c.variable for c in log.unresolved)
        raise RefinementFailedError(f"GSAS が丸めた Size を置き直せない: {names}")


def _refine_with_retry(
    gpx, dlg: object | None = None, *, keep_partial_retry: bool = False
) -> "str | None":
    """1 回精密化し、GSAS が**戻り値で返す**失敗を例外へ変換する。

    `_capture_refine_status` を通す唯一の経路 (`_refine_once` の 1 回分)。段の初回精密化と、未収束時の追加サイクル
    (REQ-SAR-101) の**両方**がここを通ることで、「追加サイクルだけ無言失敗を見逃す」穴を
    作らない (無言失敗は rwp にも reverted にも現れないため、経路ごとに塞ぐしかない)。

    :param dlg: restraint を χ² に入れるための ``dlg`` スタブ (REQ-SAR-203)。None (既定) は
        現行と完全に同一の呼び出し。**ここも経路ごとに塞ぐ**対象なので、追加サイクルでも
        同じスタブが渡る (段の途中で拘束の有無が切り替わると段列の意味が壊れる)

    **失敗したら初期 λ を減衰させて 1 回だけ回し直す**: GSAS の LM (`GSASIImath.HessianLSQ`) は
    試行ステップで目的関数が評価できない (例: Size/Mustrain の符号が飛んで全反射の幅が負 →
    ``index -1 is out of bounds``) と λ を上げて再試行せず**精密化全体を失敗**にする。初期 λ
    (``Controls['Marquardt']``, 既定 −3 = 10⁻³) を上げると最初のステップが短くなり、同じ段が
    通る (実測 T4 CaF2 Uiso 凍結: S5 が 36.4 → 12.7%)。GSAS は精密化ごとに λ を −3 へ戻すが、
    失敗した精密化は保存されないので、ここで必ず元へ戻す。再試行が中断した場合
    (``Rvals['Aborted']``: ある回でどの λ でも χ² が下がらない) GSAS は成功を返すが、失敗として扱う —
    受理すると「失敗した段」が変化なしの段に化ける。

    :param keep_partial_retry: 中断までに χ² を意味のある幅で下げた再試行 (`_aborted_without_progress`) を
        未収束の結果として受け取る。段の精密化用。収束した χ² やシフトが要る検査 (反証プローブ・
        `posthoc_shift_esd`) は既定の False のまま使う

    :returns: 再試行で通ったときの初回の失敗理由。1 回目で通れば None
    """
    try:
        _refine_attempt(gpx, dlg)
    except RefinementFailedError as first:
        controls = gpx.data["Controls"]["data"]
        had, prev = "Marquardt" in controls, controls.get("Marquardt")
        controls["Marquardt"] = _RETRY_MARQUARDT
        try:
            _refine_attempt(gpx, dlg)
            if _aborted(gpx) and not (
                keep_partial_retry and not _aborted_without_progress(gpx)
            ):
                raise RefinementFailedError("再試行は χ² を下げられずに中断した")
        except RefinementFailedError as second:
            raise RefinementFailedError(
                f"{second} (初期 λ=10^{_RETRY_MARQUARDT:g} の再試行も失敗; 初回: {first})"[:2000]
            ) from first
        finally:
            controls = gpx.data["Controls"]["data"]
            if had:
                controls["Marquardt"] = prev
            else:
                controls.pop("Marquardt", None)
        return str(first)
    return None


#: 精密化が失敗したときの再試行で使う LM の初期 λ の指数 (GSAS 既定 −3)。
_RETRY_MARQUARDT = 0.0


def _final_rvals(gpx) -> "Mapping[str, object]":
    return gpx.data.get("Covariance", {}).get("data", {}).get("Rvals", {})


def _aborted(gpx) -> bool:
    """直前の精密化が途中の回で中断したか (それまでの回が進んでいても立つ)。"""
    return bool(_final_rvals(gpx).get("Aborted"))


def _aborted_without_progress(gpx) -> bool:
    """中断した精密化が、開始点から χ² を GSAS の収束判定の幅 (``min dM/M``) 以上に下げていないか。

    開始点の χ² は ``GOF0`` から出す (restraint の項数を含めない自由度で割ってある)。
    比べる値が無ければ、進んだとは言えないので True。
    """
    rvals = _final_rvals(gpx)
    try:
        tol = float(gpx.data["Controls"]["data"].get("min dM/M", 0.001))
        start = float(rvals["GOF0"]) ** 2 * (int(rvals["Nobs"]) - int(rvals["Nvars"]))  # type: ignore[arg-type]
        return not float(rvals["chisq"]) < start * (1.0 - tol)  # type: ignore[arg-type]
    except (KeyError, TypeError, ValueError):
        return True


def _refine_attempt(gpx, dlg: object | None) -> None:
    """GSAS の GPX 索引を捨ててから 1 回精密化する (`_refine_with_retry` の本体)。

    `GSASIIstrIO.IndexGPX` は各節のファイル内オフセットを**プロセス大域**に覚え、
    「ファイルのバイト数が前回と同じ」なら索引を作り直さない。revert でスナップショットを
    書き戻した後や失敗した精密化の後に、同じバイト数で中身の配置が違う gpx を読むと
    古いオフセットで unpickle して ``UnpicklingError`` になる (実測 T4: S5 失敗 → revert →
    S6 が ``invalid load key`` / ``unpickling stack underflow`` で revert)。
    """
    _invalidate_gpx_index()
    with _capture_refine_status(dlg=dlg) as status:
        gpx.do_refinements([{}])
    if not status["ok"]:
        raise RefinementFailedError(str(status["msg"]))


def _invalidate_gpx_index() -> None:
    """GSAS の大域 GPX 索引を無効にする (次の読み出しで必ず作り直させる)。"""
    try:
        from GSASII import GSASIIstrIO
    except Exception:  # noqa: BLE001 — GSAS が無ければ索引も無い
        return
    GSASIIstrIO.gpxSize = -1


def _run_convergence_cycles(
    diagnostics: RefinementDiagnostics,
    cycle,
    *,
    max_shift_esd: float,
    extra_cycles: int,
) -> "tuple[RefinementDiagnostics, object | None, int]":
    """未収束なら**同じ段のまま**追加サイクルで回し直す (REQ-SAR-101)。

    `is_converged` が ``None`` (判定材料なし = 共分散が無い) のときは**回さない** — 情報が
    無いことを「未収束」と断じると、共分散を持たない精密化で全段が無限に回ってしまう
    (fail open)。受理/revert の最終判断は呼び出し側が最終診断で行う。

    :param cycle: 1 サイクル精密化して ``(新しい診断, 付随値)`` を返す callable。付随値には
        engine 側の ``((rwp, gof, nvar), converged)`` を載せる (GSAS 依存をここへ持ち込まない)
    :param extra_cycles: 追加サイクルの上限 (負値は 0 に丸める)
    :returns: ``(最終診断, 最後の付随値 or None, 実際に回した追加サイクル数)``
    """
    used = 0
    payload: object | None = None
    limit = max(0, int(extra_cycles))
    while (
        diagnostics.is_converged(max_shift_esd=max_shift_esd) is False and used < limit
    ):
        used += 1
        diagnostics, payload = cycle()
    return diagnostics, payload, used


def _is_noop_stage(
    prev_rwp: float, prev_gof: float, prev_nvar: int, rwp: float, gof: float, nvar: int
) -> bool:
    """その段が「何もしていない」か — no-op 段の検出 (REQ-SAR-102)。

    **判定の本体は `autorietveld.stagepolicy` に一本化した** (M12 T7): 同じ方針を GSAS 経路と
    TOPAS 経路が別実装で持つと、片方で学んだ検出がもう片方に効かない (実際 TOPAS の T4 では
    S3/S5 がこのクラスのまま完走していた)。本関数は既存の呼び出し形を保つ薄い委譲である。
    """
    return decide_stage(
        StageMetrics(prev_rwp, prev_gof, prev_nvar), StageMetrics(rwp, gof, nvar)
    ).is_noop


def _prune_candidates(
    weak_vars: "Sequence[WeakVariable]", already_frozen: "set[str]", exempt: "Sequence[str]"
) -> "tuple[WeakVariable, ...]":
    """`esd >= |値|` の変数から**凍結の候補になり得るもの**を選ぶ (REQ-SAR-103, 純関数)。

    既に凍結済みの変数は除く (同じ凍結を二重登録しない)。``exempt`` は ``esd/|値|`` の比が
    構造的に意味を持たない変数名トークン (`diagnostics.split_weak_variables` に根拠)。

    ⚠ **これは「凍結すべき」ではなく「凍結できる」の列挙である。** 実際に凍結するかは
    タイミングの判断 (救済 / 最終研磨 / opt-in の毎段プルーニング) であり、呼び出し側が持つ。
    比の悪い順 (`weak_variables` の並び) を保つので、先頭が**最弱**の変数になる。
    """
    judged, _exempt = split_weak_variables(weak_vars, exempt)
    return tuple(w for w in judged if w.name not in already_frozen)


def _needs_rescue(diagnostics: RefinementDiagnostics, *, max_shift_esd: float) -> bool:
    """その段が**行き詰まっている**か — 救済プルーニングの発火条件 (純関数)。

    2 つの直接証拠だけを見る:

    * ``Rvals['SVD0'] > 0`` — GSAS が特異な変数を検出した = 悪条件の**直接**証拠。
      収束フラグが立っていても発火させる (特異行列の上に載った「収束」は信用できない)。
    * 収束していない (`is_converged` が明示的に ``False``)。判定材料が無い ``None`` は
      **発火させない** (情報が無いことを異常と断じない, fail open)。

    **``not reverted`` (= うまく行っている段) では発火しない**のが要点である。途中段階の
    大きな esd は「決定不能」ではなく「まだ決まっていない」だけなので、順調な段で凍結すると
    後段で決まるようになったパラメータを二度と解放できない (不可逆なラチェット)。
    """
    if diagnostics.svd_singularities > 0:
        return True
    return diagnostics.is_converged(max_shift_esd=max_shift_esd) is False


def _run_rescue_freezes(
    diagnostics: RefinementDiagnostics,
    freeze,
    cycle,
    *,
    max_shift_esd: float,
    exempt: "Sequence[str]",
    already_frozen: "set[str]",
    max_freeze: int,
    max_rounds: int,
) -> "tuple[RefinementDiagnostics, object | None, int, tuple[str, ...]]":
    """行き詰まった段を**最弱の変数を落として**回し直す (REQ-SAR-103 の救済経路)。

    GSAS-II 自身の `GSASIImath.HessianLSQ` の ``dropTerms`` と同じ思想 — 特異/悪条件のときだけ
    母数を減らす。違いは「何を落としたかを台帳に残す」ことである (GSAS は黙って落とす)。

    凍結は `Controls['parmFrozen']` に載るので、**段が revert されればスナップショット復元と
    一緒に巻き戻る** (呼び出し側が `already_frozen` の追跡からも外すこと)。

    :param freeze: 変数名の列を凍結し**実際に凍結できた名前**を返す callable (GSAS 依存を注入)
    :param cycle: 1 サイクル精密化して ``(新しい診断, 付随値)`` を返す callable
    :param max_freeze: 1 回あたり凍結する最大数 (0 以下は 1 に丸める — 「救済するが何も
        落とさない」は無限ループの元)
    :param max_rounds: 段あたりの救済回数上限 (0 で救済なし)
    :returns: ``(最終診断, 最後の付随値 or None, 実施回数, 凍結した変数名)``
    """
    frozen_all: list[str] = []
    payload: object | None = None
    rounds = 0
    limit = max(0, int(max_rounds))
    per_round = max(1, int(max_freeze))
    seen = set(already_frozen)
    while rounds < limit and _needs_rescue(diagnostics, max_shift_esd=max_shift_esd):
        candidates = _prune_candidates(diagnostics.weak_vars, seen, exempt)
        if not candidates:
            break  # 落とせる変数が無い = 救済では直せない (呼び出し側の revert に任せる)
        got = list(freeze([w.name for w in candidates[:per_round]]))
        if not got:
            break  # 1 つも凍結できなかった → 回しても同じ結果になる (無限ループを作らない)
        frozen_all.extend(got)
        seen.update(got)
        rounds += 1
        diagnostics, payload = cycle()
    return diagnostics, payload, rounds, tuple(frozen_all)


def _freeze_variables(gpx, names: "Sequence[str]") -> list[str]:
    """変数を GSAS の Frozen リストへ入れ、**以降の段の varyList から外す** (REQ-SAR-103)。

    `GSASIIstrMain.Refine` は精密化の直前に ``Controls['parmFrozen']['FrozenList']`` に載る
    変数を varyList から除く。値は動かさず「精密化しない」だけなので、非破壊であり
    スナップショット復元 (revert) でも一貫して巻き戻る (Controls は gpx ツリーの一部)。

    変数名が GSAS の変数記法として解釈できない等の失敗は**その変数だけ諦めて継続**する
    (診断由来の付加機能が精密化本体を落とさない, fail open)。

    :returns: 実際に凍結できた変数名
    """
    frozen: list[str] = []
    for name in names:
        try:
            if gpx.set_Frozen(name, mode="add"):
                frozen.append(name)
        except Exception:  # noqa: BLE001 — 解釈不能な変数名は当該変数のみスキップ
            continue
    return frozen


def _release_frozen(gpx, names: "Iterable[str]") -> None:
    """GSAS の丸めで止まった変数 (置き直した Size・箱の端の格子) の凍結を解く。

    ``parmFrozen`` に載った変数は精密化フラグが立っていても varyList に入らない。解かないと、Size を
    何度も解放する段列 (本気フィットの ``all_open`` 等) で、最初の行き過ぎがそのまま最後まで残る。
    """
    drop = set(names)
    try:
        frozen = gpx.data["Controls"]["data"]["parmFrozen"]
        frozen["FrozenList"] = [v for v in frozen["FrozenList"] if str(v) not in drop]
    except (KeyError, TypeError):
        return  # 凍結の表が無い = 解くものが無い


_CELL_TERM = re.compile(r"^(\d+)::A[0-5]$")


def _restart_stopped_cells(
    gpx, g2phases, stage, clamped: "set[str]", cells_before: "Mapping[int, Sequence[float]]"
) -> "tuple[set[str], list[str]]":
    """箱の端で止まった格子を、この段が格子を解放する相に限って解き、止まる前の値からやり直す (#321)。

    ``parmFrozen`` に載った格子項は、後の段が ``cell`` を立てても動かない。他のパラメータが未熟な段で
    少数相の格子が主相の強いピークへ走ると、端に張り付いたまま最後まで残る。解くだけでは足りない:
    端は谷の外にあり、そこから始めると反対側の端へ走ることがある (合成データで実測)。
    ``_apply_stage`` の後に呼ぶ。やり直しで段が revert されたら、呼び手はやり直さずに同じ段を回し直す
    (格子が外れただけで、同じ段の他のパラメータの改善まで捨てない)。

    動くかどうかは格子のフラグ (``Cell[0]``) で決める。``auto_frozen_cells`` の名前では決めない: 自動の固定は
    前の段で立ったフラグを下ろさないので、名前が出ても格子は動いている。止まった軸だけを凍結したまま残りが
    動くと、角度が歪んだ解へ進む (実データで実測)。

    :param clamped: 受理された段で止まった変数 (剪定・救済で凍結したものは含まない)
    :param cells_before: 相 id → その格子が止まった段の直前の格子 (``General.Cell[1:8]``)
    :returns: (解いた変数, やり直した相の名前)
    """
    released: set[str] = set()
    names: list[str] = []
    if not stage.flags.get("cell"):
        return released, names
    only = stage.flags.get("cell_phases")
    scope = set(only) if isinstance(only, (list, tuple)) else None
    stopped = clamped & _frozen_variables(gpx)
    for ph in g2phases:
        mine = {v for v in stopped if (m := _CELL_TERM.match(v)) and int(m[1]) == ph.id}
        cell = ph.data["General"]["Cell"]
        if not mine or not cell[0] or (scope is not None and ph.name not in scope):
            continue  # この段で動かない相を戻すと、直されない値だけが残る
        # 剪定・救済で凍結した軸があれば、値は戻さず凍結だけを解く (戻すと、動かせない軸が黙って古い
        #   値になる)。無ければ格子を丸ごと戻す: 端で止まった間に動いた他の軸と角度は、その端に
        #   合わせてずれている。
        held = _frozen_variables(gpx) - clamped
        if not any((m := _CELL_TERM.match(v)) and int(m[1]) == ph.id for v in held):
            cell[1:8] = list(cells_before[ph.id])
        released |= mine
        names.append(ph.name)
    if released:
        _release_frozen(gpx, released)
    return released, names


#: それだけでは「格子のほかに解放するもの」にならない段フラグ (`_cell_hold_after_failure`)。
_NOT_A_RELEASE = frozenset({"cell", "cell_phases", "freeze_others", "scale"})


def _cell_hold_after_failure(
    g2phases, g2hists, stage, free: "Sequence[int]", tried: "Sequence[frozenset[int]]",
    failed: "Sequence[int]",
) -> "frozenset[int] | None":
    """格子の発散で失敗した段をやり直すときに格子を止める相 (`stagepolicy.next_cell_hold`, #190)。

    `StabilityOptions.bound_cell` では防げない: 箱は精密化の**後**に値を丸めるだけで、発散は計算の途中で
    起きる (実測: ±1% でも同じ段が同じ失敗をする)。相分率が読めなければ相の並び順で試す。
    """
    try:
        fractions = _phase_fraction_map(g2phases, g2hists)
    except Exception:  # noqa: BLE001 — 順番を決めるだけなので、読めなくても続ける
        fractions = {}
    by_id = {ph.id: fractions.get(ph.name, 0.0) for ph in g2phases}
    return next_cell_hold(
        sorted(free, key=lambda p: (by_id.get(p, 0.0), p)), tried, failed,
        others_released=any(v is not False and k not in _NOT_A_RELEASE
                            for k, v in stage.flags.items()),
    )


def _record_cell_restart(
    ledger: Ledger, stage: str, reverted: bool, phases: "Sequence[str]", variables: "set[str]",
    trial: "Mapping[str, object] | None" = None,
) -> None:
    """箱の端で止まった格子のやり直しを台帳へ残す。

    :param trial: 捨てた試行の観測 (Rwp・理由・当たった端など)。その段の他の記録は、残した 2 回目の
        ものだけになる
    """
    ledger.append(
        "m7_stage_cell_restart",
        {
            "stage": stage,
            "reverted": reverted,
            "phases": list(phases),
            "variables": sorted(variables),
            **(trial or {}),
            "note": "箱の端で止まっていた格子を解いてやり直した"
            + (" → 段が revert されたので、端で止めたまま同じ段を回し直す" if reverted else ""),
        },
    )


def _record_clamps(ledger: Ledger, stage: str, reverted: bool, clamps: _ClampLog) -> None:
    """GSAS の丸めと LM の再試行を台帳へ残す (revert された段でも。起きなければ何も書かない)。"""
    if clamps.bound_raw:
        # `m7_stage_bound_hit` は `StabilityOptions` の箱しか見ないので、占有率・`profile_bounds` の
        #   凍結はここにだけ現れる。
        ledger.append(
            "m7_stage_bound_refit",
            {
                "stage": stage,
                "reverted": reverted,
                "variables": [
                    {"variable": n, "raw": finite_or_none(v)}
                    for n, v in sorted(clamps.bound_raw.items())
                ],
                # 丸める前の状態の Rwp (penalty 込みの生値)。保存 gpx には無い状態の値。
                "rwp_before_clamp": [finite_or_none(v) for v in clamps.bound_rwps],
                "note": "境界値で凍結して残りを精密化し直した。段の Rwp は丸めた後の状態の値",
            },
        )
    if clamps.size_rounds:
        ledger.append(
            "m7_stage_size_clamp",
            {
                "stage": stage,
                "reverted": reverted,
                "window_um": list(GSAS_SIZE_WRITEBACK_RANGE),
                "rounds": [[c.to_dict() for c in r] for r in clamps.size_rounds],
                "pinned": list(clamps.size_pinned),
                "unresolved": [c.to_dict() for c in clamps.unresolved],
            },
        )
    if clamps.retries:
        ledger.append(
            "m7_stage_lm_retry",
            {"stage": stage, "reverted": reverted, "first_errors": [e[:200] for e in clamps.retries]},
        )


def _run_final_polish(
    gpx,
    g2sc,
    *,
    gpx_path: Path,
    snap_path: Path,
    undetermined: "Sequence[WeakVariable]",
    exempt: "Sequence[WeakVariable]",
    already_frozen: "set[str]",
    stab: StabilityOptions,
    stage_results: "list[StageResult]",
    dlg: object | None,
    split_penalty: bool,
    max_cyc: int,
    radiations,
    histograms,
    ledger: Ledger,
    clamped: "set[str] | None" = None,
    held_occupancy_esd: "dict[str, float] | None" = None,
) -> "tuple[object, FinalPolish, tuple[WeakVariable, ...], tuple[WeakVariable, ...]]":
    """**最終研磨** (opt-in): 決まらなかった変数を凍結して 1 回だけ精密化し、再報告する。

    **なぜ既定 OFF なのか**: 研磨後の値は「一部の変数を凍結した fit」のものであり、拘束なしの
    run と同じ列に並べて比較できない。出版値の意味を黙って切り替えないため、有効化は明示に限り、
    有効時は ``final polish`` という**独立した段**を段列の末尾に足して結果から判別できるようにする
    (`FinalPolish` も同時に返る)。

    **なぜ悪化しても採用するのか**: 凍結は自由度を減らすので Rwp は普通わずかに悪化する。それを
    revert 条件にすると研磨は決して適用されない。破棄するのは**破綻**だけ — GSAS の失敗・
    非有限 Rwp・格子崩壊/プロファイル非物理 (既存の revert ガードと同じ基準)。

    **``exempt`` を引数で受けるのは早期 return のためである**: 研磨しなかった (凍結対象なし) /
    revert した経路では、呼び出し側が**研磨前に算出して ledger `m7_undetermined` へ書いた**
    判定対象外リストがそのまま正しい。ここで空タプルを返すと呼び出し側の再代入で握り潰され、
    結果 (`AutoRietveldResult.undetermined_exempt` → ② の同名キー) が **ledger の
    ``exempt_variables`` と食い違う**。実測 T1 で ``dA*`` 12 個が exempt に載るので実データで
    必ず踏む。「捨てずに別列で返す — 報告が何を見なかったかを隠さない」(REQ-SAR-103) は
    **研磨の有無で切り替わってはならない**。

    :param undetermined: 研磨前に判定した「決まらなかったパラメータ」
    :param exempt: 研磨前に判定した「判定対象外」(``dAx`` 等)。早期 return ではこれをそのまま返す
    :param clamped: 研磨が採用されたとき、上下限で止まった変数を足す集合 (結果の ``clamped_parameters``)
    :param held_occupancy_esd: 同じく、境界で止まった占有率の esd を足す辞書 (`_ClampLog.held_occupancy_esd`)
    :returns: ``(gpx, 研磨の記録, 研磨後の undetermined, 研磨後の判定対象外)``。gpx は
        revert 時にスナップショットから読み直した**新しい** `G2Project` になり得る
    """
    names = [w.name for w in undetermined if w.name not in already_frozen]
    rwp_before = stage_results[-1].rwp if stage_results else float("inf")
    if not names:
        # 「決まらなかった変数が無い」= 研磨する対象が無い。**成功でも失敗でもない**ので
        #   理由を残す (有効にしたのに何も起きなかった、を静かにしない)。
        polish = FinalPolish(
            applied=False,
            rwp_before=rwp_before,
            rwp_after=rwp_before,
            reason="凍結対象なし (決まらなかったパラメータが無い)",
        )
        ledger.append("m7_final_polish", polish.to_dict())
        # 研磨していない = 研磨前の判定がそのまま最終判定。**exempt を空で潰さない**。
        return gpx, polish, tuple(undetermined), tuple(exempt)

    gpx.save()
    shutil.copyfile(gpx_path, snap_path)
    frozen = tuple(_freeze_variables(gpx, names))
    reason = ""
    clamps = _ClampLog()
    try:
        if not frozen:
            raise RefinementFailedError("凍結できた変数が 0 個 (GSAS が変数名を解釈できない)")
        _refine_once(gpx, dlg, clamps)
        rwp, gof, nvar = _rvals(gpx)
        rwp, penalized, _penalty = _data_rwp(gpx, rwp, split=split_penalty)
        if not math.isfinite(rwp):
            raise RefinementFailedError("研磨後の Rwp が非有限")
        if not _cells_physical(gpx.phases()) or not _profiles_physical(
            gpx.histograms(), radiations, histograms
        ).passed:
            raise RefinementFailedError("研磨後の格子/プロファイルが非物理")
    except Exception as exc:  # noqa: BLE001 — 破綻は revert に変換 (既存ガードと同じ規律)
        reason = repr(exc)[:200]
        shutil.copyfile(snap_path, gpx_path)
        gpx = g2sc.G2Project(gpxfile=str(gpx_path))
        gpx.data["Controls"]["data"]["max cyc"] = max_cyc
        polish = FinalPolish(
            applied=False,
            frozen=frozen,
            rwp_before=rwp_before,
            rwp_after=float("inf"),
            reverted=True,
            reason=reason,
        )
        ledger.append("m7_final_polish", polish.to_dict())
        # revert = 研磨前の状態へ戻した = 研磨前の判定がそのまま最終判定 (exempt も同じ)。
        return gpx, polish, tuple(undetermined), tuple(exempt)

    if clamped is not None:
        clamped |= clamps.variables
    if held_occupancy_esd is not None:
        held_occupancy_esd.update(clamps.held_occupancy_esd)
    _record_clamps(ledger, "final polish", False, clamps)
    diag = read_diagnostics(gpx, corr_threshold=stab.corr_threshold)
    after, after_exempt = split_weak_variables(
        diag.weak_vars, stab.esd_ratio_exempt_tokens
    )
    stage_results.append(
        StageResult(
            label="final polish",
            rwp=rwp,
            gof=gof,
            n_params=nvar,
            converged=_converged(gpx),
            reverted=False,
            # 出版値がこの段の産物であることを ③ が読める形で残す (② は note を返す)。
            note="; ".join(
                ["final polish", f"frozen_undetermined={len(frozen)}", *clamps.notes()]
            ),
            # 研磨が最終段になると `final_rwp_penalized` はこの段から採られる。ここを None の
            # ままにすると「研磨を有効にしただけで penalty 込み Rwp が消える」= 出版値の
            # 一貫性が研磨の有無で切り替わってしまう (`final_restraint_penalty` は最終 gpx
            # から読むので、揃えないと両者が別の状態を指す)。
            rwp_penalized=penalized,
        )
    )
    polish = FinalPolish(
        applied=True, frozen=frozen, rwp_before=rwp_before, rwp_after=rwp
    )
    ledger.append(
        "m7_final_polish",
        {
            **polish.to_dict(),
            "n_undetermined_after": len(after),
            "variables_after": [w.to_dict() for w in after],
            "note": "出版値は一部の変数を凍結した fit のもの (REQ-SAR-103)",
        },
    )
    return gpx, polish, after, after_exempt


def _cells_physical(
    g2phases, min_length: float = 0.5, max_length: float = 1000.0
) -> bool:
    """全相の格子が物理的 (有限・妥当な長さ・幾何学的に可能な計量テンソル) かを判定する。

    多相・高分解能データではプロファイル/サイズ解放時に格子が 0 へ崩壊する発散が起こり得る
    (近ゼロ崩壊)。加えて Issue #49: 少数相の相分率が 0 に近づくと格子が悪条件化し、
    近ゼロ崩壊とは逆に長さが桁違いに**爆発**したり、角度が幾何学的に不可能な組み合わせ
    (計量テンソルが非正定値 = "Invalid cell metric tensor") に発散する場合がある。
    これらは chi2=inf 化されず validity のみ False になって結果に残留し得るため、
    revert 対象として検出する。参照格子 (前フレーム/CIF) に依存しないため operando の
    フレーム単位判定にもそのまま使える。

    判定は 3 種:
    1. 近ゼロ崩壊: a/b/c いずれかが非有限、または min_length 未満。
    2. 爆発: a/b/c いずれかが max_length を超過。
    3. 無効計量テンソル: α/β/γ が非有限、または体積項
       t = 1 - cos²α - cos²β - cos²γ + 2·cosα·cosβ·cosγ が非有限あるいは 0 以下
       (退化・非正定値 = 幾何学的に構成不可能な格子)。
    """
    for ph in g2phases:
        cell = ph.get_cell()
        for key in ("length_a", "length_b", "length_c"):
            v = float(cell[key])
            if not math.isfinite(v) or v < min_length or v > max_length:
                return False

        angles = []
        for key in ("angle_alpha", "angle_beta", "angle_gamma"):
            a = float(cell[key])
            if not math.isfinite(a):
                return False
            angles.append(a)
        alpha, beta, gamma = (math.radians(a) for a in angles)
        ca, cb, cg = math.cos(alpha), math.cos(beta), math.cos(gamma)
        t = 1.0 - ca * ca - cb * cb - cg * cg + 2.0 * ca * cb * cg
        if not math.isfinite(t) or t <= 0.0:
            return False
    return True


# 内省・物理性判定で抽出するプロファイル関連キー (CW + TOF)。
# Lam (波長) は較正 (calibrate_instrument_from_standard, Issue #61) で hist_profile に露出するため含める。
# FWHM/物理性判定は U,V,W,X,Y のみを用いるので Lam の追加は非破壊 (余分キーは無視される)。
_PROFILE_INTROSPECT_KEYS = (
    "Lam", "U", "V", "W", "X", "Y", "SH/L", "Zero",
    "sig-0", "sig-1", "sig-2", "alpha", "beta-0", "beta-1", "difC", "difA",
)


def _extract_profile(g2hists) -> tuple[dict[str, tuple[float, bool]], ...]:
    """各ヒストグラムの GSAS Instrument Parameters から {key: (value, refined)} を抽出する。

    GSAS 格納形は ``hist.data['Instrument Parameters'][0][key] = [default, value, refine_flag]``。
    プロファイル関連キー (_PROFILE_INTROSPECT_KEYS) のみ拾い、値・解放フラグを取り出す。
    ``Instrument Parameters`` 不在や要素構造差は当該ヒストグラムを空 dict に縮退する (EDGE-001)。
    GSAS を import しない純データ抽出のため numpy 決定論テスト可能。
    """
    out: list[dict[str, tuple[float, bool]]] = []
    for h in g2hists:
        d: dict[str, tuple[float, bool]] = {}
        try:
            inst = h.data["Instrument Parameters"][0]
        except (KeyError, IndexError, TypeError, AttributeError):
            out.append(d)
            continue
        for key in _PROFILE_INTROSPECT_KEYS:
            entry = inst.get(key) if hasattr(inst, "get") else None
            if not entry:
                continue
            try:
                if len(entry) >= 2:
                    val = float(entry[1])
                    ref = bool(entry[2]) if len(entry) >= 3 else False
                else:
                    val = float(entry[0])
                    ref = False
            except (IndexError, TypeError, ValueError):
                continue
            d[key] = (val, ref)
        out.append(d)
    return tuple(out)


def _profile_ranges(
    g2hists, radiations, profiles, histograms=None
) -> tuple[tuple[float, float] | None, ...]:
    """各ヒストグラムのプロファイル評価レンジ (CW=2θ°, TOF=d) を返す。

    評価レンジは **精密化に用いる区間** に限定する: getdata("x") の観測範囲を、指定があれば
    HistogramSpec.two_theta_limits で切り詰める。プロファイルはこの区間でのみ実際に使われるため、
    区間外 (ノイズ tail 等) の幅関数負値で誤 revert しないための処置 (T4 非回帰)。TOF は切り詰め後の
    範囲 (TOF μs) を d≈(t-Zero)/difC で d に換算する (difC,Zero は profiles から)。getdata 失敗・空・
    difC 欠落/0 は None に縮退し、利用側がレンジ依存判定を skip する (EDGE-003)。
    """
    out: list[tuple[float, float] | None] = []
    for i, (h, rad, prof) in enumerate(zip(g2hists, radiations, profiles)):
        try:
            xs = h.getdata("x")
        except Exception:  # noqa: BLE001 — 取得失敗は非致命 skip
            out.append(None)
            continue
        if xs is None or len(xs) == 0:
            out.append(None)
            continue
        lo, hi = float(min(xs)), float(max(xs))
        # 精密化レンジ (two_theta_limits) で切り詰める (残差抽出のマスクと同じ区間)。
        if histograms is not None and i < len(histograms):
            lim = histograms[i].two_theta_limits
            if lim is not None:
                lo, hi = max(lo, float(lim[0])), min(hi, float(lim[1]))
                if lo >= hi:  # 交差が空 (限界指定が観測外) → レンジ判定を skip
                    out.append(None)
                    continue
        if getattr(rad, "is_tof", False):
            dif_c = prof.get("difC", (0.0, False))[0]
            zero = prof.get("Zero", (0.0, False))[0]
            if dif_c == 0.0:
                out.append(None)
                continue
            d_lo, d_hi = (lo - zero) / dif_c, (hi - zero) / dif_c
            out.append((min(d_lo, d_hi), max(d_lo, d_hi)))
        else:
            out.append((lo, hi))
    return tuple(out)


def _profiles_physical(g2hists, radiations, histograms=None) -> ValidityReport:
    """プロファイル物理性を判定する薄いラッパ (_cells_physical と同格の revert ガード用)。

    抽出不能 (全 hist が空 dict) は passed=True に縮退する (判定 skip, EDGE-001)。
    """
    profiles = _extract_profile(g2hists)
    if not any(profiles):
        return ValidityReport(passed=True)
    ranges = _profile_ranges(g2hists, radiations, profiles, histograms)
    return check_profile_physicality(
        profiles=profiles, radiations=radiations, ranges=ranges
    )


def _profile_keys(radiation: Radiation) -> list[str]:
    """CW (X 線/中性子) の Gaussian プロファイル係数キー U,V,W。

    Lorentzian (X,Y) + Zero は別段階 (recipe の "profile_lorentzian") で revert ガード付きで追加する
    (同段階に混ぜると悪化時に U,V,W ごと revert され T3/T4 が回帰するため分離)。TOF は本段階では
    精密化しない (呼び出し側でスキップ)。TOF の装置プロファイル (sig/alpha/beta) はキャリブレーション
    依存で、ピーク形状は size/mustrain で処理する。
    """
    return ["U", "V", "W"]


def _tof_profile_keys() -> list[str]:
    """TOF (PNT) 装置プロファイルの較正キー。

    近似 instprm (Z-Code Type0m → GSAS PNT の変換で厳密でない sig/alpha/beta) を実測へ寄せる較正用。
    支配的な **Gaussian 幅の d 依存 (sig-1/sig-2)** のみに限定する。alpha/beta (立ち上がり/減衰) は
    ``1/alpha``・``1/beta`` を含みゼロ近傍で発散するため既定では解放しない (実 GSAS で div-by-zero を確認)。
    opt-in 段階 (既定レシピには含めない, T4 非回帰)。実測で幅較正が Rwp を改善する (17.3→16.2%)。
    """
    return ["sig-1", "sig-2"]


def _refuse_duplicate_atom_labels(ph, phase_name: str) -> None:
    """GSAS が読んだ相の原子行に同じラベルが 2 つ以上あれば、精密化の前に止める。

    GSAS-II の CIF インポータは重複した ``_atom_site_label`` を別原子として残す (警告を出す
    だけ)。原子ごとのフラグは ``set_refinements({"Atoms": {label: …}})`` で付き、GSAS はラベルを
    ``G2Phase.atom(label)`` = **先頭**の一致で引き当てるので、2 番目以降の原子は座標・Uiso・
    占有率が出発値のまま黙って凍結される。一方 `_setup_constraints` の ``label_to_idx`` と結果の
    写像 (`_atom_result_maps`) は**末尾**が勝つ。PbSO4 (O2 を ``O1`` に改名) の実測では既定
    レシピが完走し validity も合格、Rwp は 11.0191% (正しいラベルで 11.0181%)、報告の
    ``atom_uiso["O1"]`` は精密化されていない方の 0.01 だった — Rwp では検出できない。

    添字で引き当て直さないのは、結果・相の指定・初期占有率・拘束がすべてラベルキーで、
    精密化だけ直しても報告が潰れる (誤りが fit から報告へ移るだけ) から。TOPAS 経路
    (`topas.structure.structure_to_topas_phase`) も重複ラベルを拒否する。比較は完全一致
    (``G2Phase.atom`` と同じ) — 空白・大小違いは GSAS が別原子として正しく引き当てる。

    :raises DuplicateAtomLabelError: 重複があるとき (② は error dict へ縮退する)
    """
    check_unique_atom_labels(
        f"相 {phase_name!r}",
        atom_labels(ph.data["Atoms"], ph.data["General"]["AtomPtrs"]),
        consequence=(
            "GSAS は原子ごとの精密化フラグをラベルの先頭の一致にしか付けないため、2 番目以降の"
            "原子は座標・Uiso・占有率が出発値のまま黙って凍結され、結果もラベルで潰れます"
        ),
    )
def _atom_labels(ph) -> "list[str]":
    """相の原子行のラベル列 (行の並び)。相の指定のラベルはこれと突き合わせて引き当てる。"""
    ct = ph.data["General"]["AtomPtrs"][1]
    return [row[ct - 1] for row in ph.data["Atoms"]]


def _phase_atom_info(ph, spec: PhaseSpec) -> dict:
    """相の原子メタ情報 (座標可変ラベル・全ラベル・混合占有ラベル) を収集する。

    座標精密化は自由座標を 1 つ以上持つ原子のみに限定する。対称性で完全に固定された特殊位置
    (例 garnet 16a/24d, 自由座標 0) の座標解放はセル発散を招く (T2 実測)。一方 Pnma 4c のような
    部分特殊位置 (自由座標 x,z) は精密化する。判定は GSAS-II の GetCSxinel(site symmetry) で行う。
    """
    from GSASII import GSASIIspc as G2spc

    atoms = ph.data["Atoms"]
    cx, ct, cs, cia = ph.data["General"]["AtomPtrs"]
    labels = _atom_labels(ph)
    coord_atoms = []
    for row in atoms:
        try:
            free = G2spc.GetCSxinel(row[cs])[0]
            has_free = any(free)
        except Exception:
            has_free = str(row[cs]).strip() == "1"
        if has_free:
            coord_atoms.append(row[ct - 1])
    # 原子ラベル→元素記号 (GSAS 原子行の type 列)。重原子順の段階解放に使う。
    element_of: dict[str, str] = {}
    for row in atoms:
        try:
            element_of[str(row[ct - 1])] = str(row[ct]).strip()
        except Exception:  # noqa: BLE001 — 形が違う行は元素不明として飛ばす (fail open)
            continue
    # 座標凍結ラベル (剛体固定原子) は coords 段の解放対象から除く。
    frozen = set(spec.frozen_coord_labels)
    if frozen:
        coord_atoms = [lab for lab in coord_atoms if lab not in frozen]
    mixed = {lab for grp in spec.mixed_occupancy_groups for lab in grp}
    free_occ = set(spec.free_occupancy_labels)
    equiv_occ = {lab for grp in spec.occupancy_equiv_groups for lab in grp}
    sum_occ = {lab for grp in spec.occupancy_sum_groups for lab in grp}
    return {
        "labels": labels, "coord_atoms": coord_atoms,
        "mixed": mixed, "free_occ": free_occ, "equiv_occ": equiv_occ | sum_occ,
        # None (未指定 = 全原子解放) と [] (明示的に凍結) を型で区別して運ぶ (#189)。
        "uiso_labels": (
            None if spec.free_uiso_labels is None else list(spec.free_uiso_labels)
        ),
        "frozen_uiso": set(spec.frozen_uiso_labels),
        # Uiso の等値の組 (混合占有の組と合併済み)。`uiso_equiv_groups` を指定したときだけ
        # 張り・検査する — 混合占有だけの既存経路の挙動は変えない (fit-then-judge P1a)。
        "uiso_groups": (
            merge_equiv_groups(
                _known_label_groups(spec.mixed_occupancy_groups, labels), spec.uiso_equiv_groups
            )
            if spec.uiso_equiv_groups
            else ()
        ),
        "refine_cell": spec.refine_cell,
        # 原子ラベル→元素記号 (重原子から順に解放する "本気フィット" 手順で使う)
        "element_of": element_of,
    }


def _element_rank_labels(info: dict, labels: "list[str]", rank: object) -> "list[str]":
    """``labels`` のうち **重い方から rank 番目の元素**に属するものだけを返す。

    規約の本体は `model.element_rank_labels` (TOPAS 経路と共有する 1 箇所, #222)。bool は全解放、
    int はそのランクの元素だけ、それ以外は `ValueError` (未実装の展開宣言を黙って全解放に
    化けさせない)。
    """
    return element_rank_labels(info.get("element_of") or {}, labels, rank)



def _freeze_all(hists, phases, atom_flag_maps, radiations, keep: "set[str]") -> None:
    """現在解放されている精密化フラグを一旦すべて落とす (``keep`` の名前は残す)。

    GSAS の ``clear_refinements`` / ``clear_HAP_refinements`` を使う。背景とヒストグラム
    スケールは "本気フィット" 手順で常時解放の前提なので触らない。

    ``keep`` の語彙: ``cell`` / ``displacement`` / ``profile`` / ``size_strain`` / ``atoms`` /
    ``zero_offset`` (② `mcp._recipe_spec` が同じ閉じた集合で検証する)。
    """
    if "cell" not in keep:
        for ph in phases:
            try:
                ph.clear_refinements({"Cell": True})
            except Exception:  # noqa: BLE001
                pass
    if "displacement" not in keep:
        for hist in hists:
            for keys in (["Shift", "Transparency"], ["DisplaceX", "DisplaceY"]):
                try:
                    hist.clear_refinements({"Sample Parameters": keys})
                except Exception:  # noqa: BLE001 — 当該ジオメトリに無いキーは無視
                    pass
    if "profile" not in keep:
        # ゼロ点は `zero_offset` の名前で残せる (fit-then-judge P1a: 位置の項として格子と一緒に
        # 解くため、幅の項 U,V,W,X,Y と別に残したい)。
        profile_keys = ("U", "V", "W", "X", "Y", "Zero", "SH/L", "alpha", "beta-0", "beta-1",
                        "sig-0", "sig-1", "sig-2")
        if "zero_offset" in keep:
            profile_keys = tuple(k for k in profile_keys if k != "Zero")
        for hist in hists:
            for key in profile_keys:
                try:
                    hist.clear_refinements({"Instrument Parameters": [key]})
                except Exception:  # noqa: BLE001
                    pass
    if "size_strain" not in keep:
        for ph in phases:
            for key in ("Size", "Mustrain", "Pref.Ori."):
                try:
                    ph.clear_HAP_refinements({key: True}, histograms=list(hists))
                except Exception:  # noqa: BLE001
                    pass
    if "atoms" not in keep:
        for ph, fmap in zip(phases, atom_flag_maps):
            try:
                ph.clear_refinements({"Atoms": list(fmap)})
            except Exception:  # noqa: BLE001
                pass
            fmap.clear()

def _resolve_uiso_targets(info: dict) -> "list[str]":
    """uiso 段で Uiso を解放する原子ラベルを解決する (#189/#211)。

    `None` = 未指定 → 全原子、`[]` = 明示的に凍結 → 0 原子、非空 → その原子のみ。
    `frozen_uiso` はそこから差し引く (`frozen_coord_labels` と同じ規約 = 凍結が解放指定に勝つ)。

    ⚠ `info.get("uiso_labels") or info["labels"]` と書くと**空リストが「未指定」に化け、
    凍結したつもりで全原子が解放される** (#189 の本体)。
    """
    # 規約の本体は `model.resolve_uiso_targets` (TOPAS 経路と共有する 1 箇所)。
    return resolve_uiso_targets(
        info["labels"], info.get("uiso_labels"), info.get("frozen_uiso") or ()
    )


def _uiso_all_frozen(phase_infos: "list[dict]", stage_flags) -> bool:
    """その段が「**全相で Uiso を凍結した結果**の no-op」かを判定する (#211)。

    全相凍結の uiso 段は `set_refinements` を一度も呼ばずに完走するので、rwp/n_params が
    前段とビット同一・`reverted` も立たない — **CLAUDE.md が「無言失敗を疑え」と定めた
    シグネチャそのもの**になる (GSAS の `Refine` が失敗戻り値を捨てていた件と同じ像)。
    意図的な凍結ならその事実を段の note と ledger に残し、真の無言失敗と区別できるようにする。

    相が 1 つも無いときは False (**空を「正常」と答えない** — ② の規律と同じ)。
    """
    if "uiso" not in stage_flags or not phase_infos:
        return False
    return all(not _resolve_uiso_targets(info) for info in phase_infos)


def _update_atom_flags(flag_map: dict[str, str], info: dict, stage_flags) -> bool:
    """段階フラグに応じて per-atom フラグ (X/U/F) の集合を更新する。変化があれば True。

    - coords: 一般位置原子に "X" (frozen_coord_labels は除外済)
    - uiso: `free_uiso_labels` が `None` (未指定) なら全原子、`()` なら 0 原子、非空ならその原子に
      "U"。`frozen_uiso_labels` はそこから差し引く (#189/#211)
    - occupancy: 混合占有原子 + 単独解放原子 (free_occ) に "F"
    """
    changed = False

    def add(label: str, ch: str) -> None:
        nonlocal changed
        cur = flag_map.get(label, "")
        if ch not in cur:
            flag_map[label] = "".join(c for c in "XUF" if c in cur + ch)
            changed = True

    if "coords" in stage_flags:
        for lab in _element_rank_labels(info, info["coord_atoms"], stage_flags["coords"]):
            add(lab, "X")
    if "uiso" in stage_flags:
        for lab in _element_rank_labels(info, _resolve_uiso_targets(info), stage_flags["uiso"]):
            add(lab, "U")
        # 等値の組の一部だけに U が立つと、拘束が「動く変数」と「動かない変数」を結ぶ。
        #   黙って別の手順に化けさせず、例外 → 既存の inf→revert→ledger 経路に載せる。
        partial = partially_released_groups(
            info.get("uiso_groups", ()),
            {lab for lab, f in flag_map.items() if "U" in f},
        )
        if partial:
            raise InvalidPhaseSpecError(
                f"Uiso の等値の組の一部だけが解放される段です: {partial}。"
                "組の原子は全員解放か全員凍結にしてください (free/frozen_uiso_labels・元素ランク)"
            )
    if "occupancy" in stage_flags:
        occ_labels = (
            list(info["mixed"]) + list(info.get("free_occ", set()))
            + list(info.get("equiv_occ", set()))
        )
        for lab in _element_rank_labels(info, occ_labels, stage_flags["occupancy"]):
            add(lab, "F")  # 等値グループ (例 Fe=C=N) も解放 ([0,1] 拘束は張らない)
    return changed


def _fixed_profile_flags(histograms) -> list[bool]:
    """各ヒストグラムが装置プロファイル固定か (instrument_profile 指定) を返す (numpy, Issue #38)。"""
    return [getattr(h, "instrument_profile", None) is not None for h in histograms]


def _seed_instrument_profile(g2hist, profile) -> None:
    """InstrumentProfile.values を GSAS Instrument Parameters に書き込む (GSAS 依存, Issue #38)。

    inst[0][key][1] = value。存在しないキー・構造差は無視する (EDGE-001)。
    """
    try:
        inst = g2hist.data["Instrument Parameters"][0]
    except (KeyError, IndexError, TypeError, AttributeError):
        return
    for key, val in profile.values.items():
        entry = inst.get(key) if hasattr(inst, "get") else None
        if entry is None or len(entry) < 2:
            continue
        try:
            entry[1] = float(val)
        except (TypeError, ValueError):
            continue


def _should_refine_cell(info: dict, fraction: float | None, threshold: float | None) -> bool:
    """相のセル (格子) 解放可否を判定する (Issue #47 手動凍結 + Issue #80 自動閾値凍結)。

    規則の正本は `stagepolicy.should_refine_cell` (TOPAS 経路と共有)。basis は Scale 正規化の
    相分率で wt% ではない (``_phase_fraction_map`` 由来; ③ 側の警告は `skills/insitu`・
    `skills/operando-diagnose`・`AGENT_PLAYBOOK` の「分率の閾値は Scale 基準」節)。
    """
    return should_refine_cell(bool(info.get("refine_cell", True)), fraction, threshold)


def _require_harmonics(ph, order: int) -> None:
    """球面調和の ``order`` 次までに、この相で解く係数があることを確かめる (#188)。

    対称性によっては項が無い (立方晶の 2 次)。そのまま精密化すると変数が 1 つも増えないのに段は
    通り、「配向を入れたが効かなかった」と読める。

    :raises ValueError: 係数が 1 つも無いとき (呼び出し元が段の失敗に変換する)
    """
    if all(hap["Pref.Ori."][5] for hap in ph.data["Histograms"].values()):
        return
    raise ValueError(
        f"相 {ph.name!r} の対称性には球面調和 {order} 次までに解く係数がありません。次数を上げるか、"
        "preferred_orientation_phases でこの相を外してください"
    )


def _apply_stage(
    gpx, hists, phases, phase_infos, atom_flag_maps, radiations, stage, fixed_profile=None,
    auto_freeze_minor_cells: float | None = None,
) -> list[str]:
    """段階の宣言的フラグを GSAS-II 精密化フラグへ翻訳して適用する (原則 enable のみ)。

    例外は明示の凍結: ``cell: False`` (全相の Cell) と ``hydrostatic_strain: false`` (HStrain) は
    解放を落とし、同じ段の他のフラグはそのまま適用する。それ以外のフラグの ``false`` は
    `recipe.check_flag_false_values` が精密化の前に拒否する。

    revert は .gpx スナップショット復元で行うため、ここでは有効化だけを担う。
    原子フラグは GSAS-II が「置換」セマンティクスのため、per-atom の累積マップを毎回設定する。
    `fixed_profile[i]=True` のヒストグラムは装置プロファイル (U,V,W/X,Y/SH·L) を解放しない (Issue #38)。

    :param auto_freeze_minor_cells: 分率連動の自動セル凍結閾値 (Issue #80)。**basis は Scale**
        (``_phase_fraction_map``; wt% ではない — `_should_refine_cell` 参照)。None で無効
        (従来動作)。有効時は "cell" 段の適用時点で ``_phase_fraction_map`` により**その時点の
        live な** g2phases/g2hists から相分率を取得し (フラグ解放前の直近値; 分率段が未実行の
        単相/初期状態では 1.0 または初期 Scale)、閾値未満の相のみ自動凍結する。
    :returns: この呼び出しで自動閾値により凍結された相名のリスト (手動凍結は含まない;
        cell 段以外や凍結なしなら空リスト)。ledger/StageResult で挙動を可視化するため。
    """
    auto_frozen: list[str] = []
    if fixed_profile is None:
        fixed_profile = [False] * len(hists)
    flags = stage.flags
    # 【凍結 (freeze_others)】: 段のフラグは既定で**累積 (enable のみ)** なので、一度解放した
    #   パラメータは以降ずっと自由 = 「段を分けた」だけでは相関は切れない。"本気フィット" の
    #   順次解放/凍結手順 (1 つ解放 → 精密化 → 凍結 → 次) を表現するために、段の適用前に
    #   **既存の解放を一旦落とす**。値に名前の列を与えるとそれらは凍結しない (例 cell を
    #   常時解放へ移行したあと)。背景/スケールは常時解放の前提なので対象外。
    keep = flags.get("freeze_others")
    if keep:
        keep_names = set(keep) if isinstance(keep, (list, tuple, set)) else set()
        _freeze_all(hists, phases, atom_flag_maps, radiations, keep_names)
    if "background" in flags:
        bg = flags["background"]
        default_n = int(bg.get("coeffs", 6))  # type: ignore[union-attr]
        by_index = bg.get("by_index", {})  # type: ignore[union-attr]
        bg_type = bg.get("type")  # type: ignore[union-attr]
        # ヒストグラム毎に背景項数を設定 (ND は正規化 TOF で背景が支配的なため過剰項を避け少なめに)。
        for i, hist in enumerate(hists):
            n = int(by_index.get(i, default_n))
            spec = {"no. coeffs": n, "refine": True}
            if bg_type is not None:
                spec["type"] = bg_type
            hist.set_refinements({"Background": spec})
    # scale: GSAS-II はヒストグラムスケールを既定で精密化するため単相では no-op。
    if flags.get("cell") is False:
        # 【凍結 (cell: False)】: 段のフラグは既定で**累積 (enable のみ)** なので、一度解放した
        #   格子は以降の段でも自由なまま = 「段を分けた」だけでは相関は切れない。試料変位のように
        #   格子と強く相関するパラメータを**交互に**精密化する (cell → shift(cell 凍結) → cell)
        #   には明示的な凍結が要る。値 False の cell 段は全相の Cell 解放を落とす。
        #   **同じ段の他のフラグは適用する** — 以前はここで ``return`` しており、
        #   ``{"cell": False, "displacement": …}`` の変位が黙って解放されなかった (TOPAS は適用する)。
        for ph in phases:
            ph.set_refinements({"Cell": False})
    elif "cell" in flags:
        # refine_cell=False の相 (副相/不純物の格子固定, Issue #47) は Cell 解放をスキップする。
        # auto_freeze_minor_cells 有効時は加えて、この段階適用時点の live な相分率
        # (_phase_fraction_map, Issue #80) が閾値未満の相も自動でスキップする (手動 > 自動)。
        fraction_map: dict[str, float] | None = None
        if auto_freeze_minor_cells is not None:
            try:
                fraction_map = _phase_fraction_map(phases, hists)
            except Exception:  # noqa: BLE001 — 分率抽出不能は fail open (凍結しない)
                fraction_map = None
            # 【全相の Scale が 0 以下 = 分率不明】: `_phase_fraction_map` はこのとき全相 0.0 を
            #   返すので、そのまま比べると**全相の格子を凍結**する。分率が決まっていないのだから
            #   fail open (TOPAS `_live_phase_fractions` と同じ入力を共有規則へ渡す, #249)。
            if fraction_map and len(fraction_map) > 1 and not any(fraction_map.values()):
                fraction_map = None
        # 【相を絞る (fit-then-judge P1-1B)】: ``cell_phases`` があれば名前の合う相だけ。手動/自動の
        #   凍結には勝たない (`_should_refine_cell` の判定はそのまま通す)。
        only = flags.get("cell_phases")
        scope = set(only) if isinstance(only, (list, tuple)) else None
        for ph, info in zip(phases, phase_infos):
            if scope is not None and ph.name not in scope:
                continue
            fraction = fraction_map.get(ph.name) if fraction_map else None
            if _should_refine_cell(info, fraction, auto_freeze_minor_cells):
                ph.set_refinements({"Cell": True})
            elif info.get("refine_cell", True) and fraction is not None:
                # 手動凍結ではなく自動閾値により凍結された相のみ記録する。
                auto_frozen.append(ph.name)
    if "displacement" in flags:
        mapping = flags["displacement"]
        for idx, keys in mapping.items():  # type: ignore[union-attr]
            if 0 <= idx < len(hists):
                hists[idx].set_refinements({"Sample Parameters": list(keys)})
    if "profile" in flags:
        # フラグ値がキー列なら**そのキー集合**を解放する (分解能抽出で U,V,W,X,Y を同時解放して
        # 相関局所解を脱出するため; GSAS set_refinements は Instrument Parameters を置換するので
        # 別段階に分けると先の U,V,W が凍結される)。True/未指定なら CW 既定 U,V,W (build_recipe 互換)。
        pf = flags["profile"]
        for i, hist in enumerate(hists):
            rad = radiations[i] if i < len(radiations) else Radiation.XRAY_LAB
            # TOF の装置プロファイル (sig/alpha/beta) はキャリブレーション依存のため精密化しない。
            # TOF のピーク形状は最後の size/mustrain (HAP) で処理する (チュートリアル T4 準拠)。
            if rad.is_tof or fixed_profile[i]:
                continue
            keys = list(pf) if isinstance(pf, (list, tuple)) else _profile_keys(rad)
            hist.set_refinements({"Instrument Parameters": keys})
    if "absorption" in flags:
        # 試料吸収を解放する opt-in 段階。TOF 中性子は λ(=TOF) 依存吸収でピーク強度の d 依存を補正
        # (Cu/Fe 等の吸収)。既定レシピ非搭載。悪化時は本段階ごと revert。
        for hist in hists:
            hist.set_refinements({"Sample Parameters": ["Absorption"]})
    if "tof_profile" in flags:
        # TOF 装置プロファイル (sig/alpha/beta) を較正する opt-in 段階。既定レシピには含めない
        # (T4 非回帰)。近似 instprm 初期値を実測へ寄せ ND フィットを改善する。悪化時は本段階ごと revert。
        # フラグ値がリストならそのキー集合、True なら既定キー (_tof_profile_keys)。
        tp = flags["tof_profile"]
        keys = list(tp) if isinstance(tp, (list, tuple)) else _tof_profile_keys()
        for i, hist in enumerate(hists):
            rad = radiations[i] if i < len(radiations) else Radiation.XRAY_LAB
            if not rad.is_tof:
                continue
            hist.set_refinements({"Instrument Parameters": keys})
    if "preferred_orientation" in flags:
        # 選択配向 (preferred orientation) を解放する opt-in 段階。既定レシピには含めない。
        # 値が偶数なら球面調和 (SH) その次数、1 なら March-Dollase、True なら SH order 4。PBA 等の
        # 系統的ピーク強度ズレ (obs>calc) を配向分布で吸収する。悪化時は本段階ごと revert。
        val = flags["preferred_orientation"]
        order = 4 if val is True else int(val)
        po_only = flags.get("preferred_orientation_phases")
        po_scope = set(po_only) if isinstance(po_only, (list, tuple)) else None
        for ph in phases:
            if po_scope is not None and ph.name not in po_scope:
                continue
            # 【引数名は ``PO``】 (#188): ``Pref.Ori.`` は `set_HAP_refinements` 側の名前で、ここへ渡すと
            #   例外になる。以前はそれを握り潰し、何次を指定しても March–Dollase で走っていた。例外は
            #   段の失敗 (revert + ``m7_stage_error``) として表に出す。
            ph.HAPvalue("PO", order)
            if order != 1:
                _require_harmonics(ph, order)
            ph.set_HAP_refinements({"Pref.Ori.": True}, histograms=list(hists))
    if flags.get("profile_lorentzian"):
        # Lorentzian (X,Y) + Zero を X 線に追加解放する (別段階, revert ガード)。実験室/放射光 X 線は
        # Lorentzian 成分が支配的で U,V,W だけでは実測ピーク形状に合わない (CaTeO3: 43%→13%)。悪化時は
        # 本段階ごと revert され U,V,W は保持される (T3/T4 非回帰)。TOF/中性子は除外。
        # キー列なら**その部分集合だけ** (fit-then-judge P1a: Zero を X,Y と束ねない — 位置の項は
        # `zero_offset` で格子と同じ段に解く)。True は従来どおり X,Y,Zero (既定経路は不変)。
        # 判定は値の真偽 — ``false`` を「解放する」と読むと検証 (`released_group_members`) や
        # TOPAS と解釈が食い違う (以前は ``in flags`` で ``false`` でも解放していた)。
        lorentz = flags["profile_lorentzian"]
        lorentz_keys = (
            list(lorentz) if isinstance(lorentz, (list, tuple)) else ["X", "Y", "Zero"]
        )
        for i, hist in enumerate(hists):
            rad = radiations[i] if i < len(radiations) else Radiation.XRAY_LAB
            if rad.is_tof or rad.is_neutron or fixed_profile[i]:
                continue
            hist.set_refinements({"Instrument Parameters": lorentz_keys})
    if flags.get("zero_offset"):
        # ゼロ点だけを解放する (fit-then-judge P1a)。CW なら放射源によらず位置の項なので、
        # Lorentzian と違い CW 中性子も対象。TOF (Zero の意味が違う) と装置プロファイル固定
        # (較正済みのゼロ点) は除外。
        for i, hist in enumerate(hists):
            rad = radiations[i] if i < len(radiations) else Radiation.XRAY_LAB
            if rad.is_tof or fixed_profile[i]:
                continue
            hist.set_refinements({"Instrument Parameters": ["Zero"]})
    if "profile_asymmetry" in flags:
        # 軸発散非対称 (SH/L) を X 線に別段階で追加解放する (分割擬フォークト相当の経験的ピーク形状;
        # 物理解釈を要さない)。低角の非対称に効くが常には改善しないため X,Y,Zero とは分け、悪化時は
        # 本段階のみ revert する (X,Y,Zero を保持)。TOF/中性子は除外。
        for i, hist in enumerate(hists):
            rad = radiations[i] if i < len(radiations) else Radiation.XRAY_LAB
            if rad.is_tof or rad.is_neutron or fixed_profile[i]:
                continue
            hist.set_refinements({"Instrument Parameters": ["SH/L"]})
    if "size_strain" in flags:
        # サイズ/微小歪みは分解能の低い CW 中性子 (例 D1a) を多ヒストグラム時に除外し、
        # X 線/放射光・TOF (高分解能) に張る。理由: 低分解能 CW 中性子の幅は器械分解能に
        # 支配され試料由来の情報が乏しく、joint で張ると過剰母数化してフィットを希釈する
        # (T3 実測: X線+CW中性子で CW 中性子を外すと 8.4%→6.7%)。一方 TOF POWGEN は高分解能で
        # 試料ピーク幅情報を持つため張る (T4)。単一 or 全て CW 中性子なら全ヒストグラムに張る (T2)。
        # フラグ値が文字列なら mustrain type を選択 (isotropic/uniaxial/generalized)。True は既定
        # isotropic (後方互換)。**異方 (uniaxial/generalized) は X 線に限定**する: 中性子 (特に TOF)
        # はピーク幅が装置分解能関数 (difC/sig/alpha/beta) に支配され異方 mustrain を分離できず発散する
        # (NaCuHCF·nD₂O iMATERIA 実測: ND 一般化 mustrain で ND Rwp 15→51%・係数 0 崩壊)。
        val = flags["size_strain"]
        allowed = {"isotropic", "uniaxial", "generalized"}
        mtype = val if (isinstance(val, str) and val in allowed) else "isotropic"
        non_lowres = [
            h for h, r in zip(hists, radiations) if r is not Radiation.NEUTRON_CW
        ]
        if mtype == "isotropic":
            targets = non_lowres if (non_lowres and len(hists) > 1) else list(hists)
        else:
            # 異方 mustrain は X 線ヒストグラムに限定 (中性子は分離不能で発散するため除外)。
            # X 線が無ければ従来の non_lowres へフォールバック (revert ガードが最終的な安全網)。
            xray = [h for h, r in zip(hists, radiations) if r.is_xray]
            targets = xray or (non_lowres if (non_lowres and len(hists) > 1) else list(hists))
        for ph in phases:
            ph.set_HAP_refinements(
                {
                    "Size": {"type": "isotropic", "refine": True},
                    "Mustrain": {"type": mtype, "refine": True},
                },
                histograms=targets,
            )
    if "hydrostatic_strain" in flags:
        # ヒストグラム間の温度差を per-histogram の静水圧歪み Dij で吸収する (REQ-103)。
        # 格子は共有したまま各ヒストグラムに独立の実効格子ずれを許す。
        # ``false`` は ``cell: False`` と同じく凍結 (TOPAS `_apply_cell_strain(enable=False)` と同じ)。
        # 以前は ``in flags`` だけを見ていたので ``false`` でも解放していた。
        for ph in phases:
            ph.set_HAP_refinements({"HStrain": bool(flags["hydrostatic_strain"])})
    if "phase_fraction_sum" in flags:
        # 多相の相分率 (HAP Scale) を全ヒストグラムで解放する。和=1 制約は _setup_constraints で登録済み。
        for ph in phases:
            ph.set_HAP_refinements({"Scale": True}, histograms=list(hists))
    # 原子フラグ (per-atom, 累積)
    # 【占有率を解放する相を絞る (fit-then-judge P1-1B)】: ``occupancy_phases`` に無い相には
    #   ``occupancy`` を見せない (座標/Uiso は相の `frozen_*_labels` で絞れるが占有率には凍結の欄が無い)。
    occ_only = flags.get("occupancy_phases")
    occ_scope = set(occ_only) if isinstance(occ_only, (list, tuple)) else None
    for ph, info, fmap in zip(phases, phase_infos, atom_flag_maps):
        phase_flags = flags
        if occ_scope is not None and ph.name not in occ_scope and "occupancy" in flags:
            phase_flags = {k: v for k, v in flags.items() if k != "occupancy"}
        if _update_atom_flags(fmap, info, phase_flags):
            active = {lab: fl for lab, fl in fmap.items() if fl}
            if active:
                ph.set_refinements({"Atoms": active})
    return auto_frozen


def _bound_occupancy(gpx, frac: str) -> None:
    """占有率パラメータを物理範囲 [0,1] に登録拘束する (GSAS-II parmMin/parmMax)。

    範囲外へ出た占有率は GSAS-II が境界で凍結する (dropOOBvars)。部分占有水など**単独解放**
    (free_occupancy_labels) の占有率が [0,1] を外れるのを防ぐ。

    注意: **占有率和=1 (add_EqnConstr) を張った共有サイトには効かない**。和=1 拘束下では GSAS-II は
    個々の Afrac でなく制約生成変数を varyList に入れるため、個別 Afrac の parmMin/parmMax は
    freeze 判定に載らない (NaCuHCF の Na2/O1 は和=1 のため境界を超えても凍結されない)。共有サイトの
    非物理占有は**正しいモデル選択で解消する**のが本筋 (model5→model6 で Ow が過剰密度を吸収し物理化)。
    """
    try:
        gpx.set_Controls("parmMin", 0.0, variable=frac)
        gpx.set_Controls("parmMax", 1.0, variable=frac)
    except Exception:
        # 古い GSAS-II で parmMin/parmMax 未対応でも精密化自体は継続させる (ガードのみ諦める)。
        pass


def _apply_profile_bounds(gpx, histograms) -> None:
    """`HistogramSpec.profile_bounds` を GSAS parmMin/parmMax に登録する (Issue #38 拘束抽出)。

    装置パラメータの変数名は ``:{hist_index}:{key}`` (例 ``:0:X``)。片側 None は登録しない。
    分解能抽出で U,W,X,Y≥0 を課し、相関非物理解 (負の Lorentzian) を避け転写可能な分解能を得る。
    古い GSAS で parmMin/parmMax 未対応でも精密化継続 (拘束のみ諦める, `_bound_occupancy` 流儀)。
    """
    for i, h in enumerate(histograms):
        bounds = getattr(h, "profile_bounds", None)
        if not bounds:
            continue
        for key, (lo, hi) in bounds.items():
            var = f":{i}:{key}"
            try:
                if lo is not None:
                    gpx.set_Controls("parmMin", float(lo), variable=var)
                if hi is not None:
                    gpx.set_Controls("parmMax", float(hi), variable=var)
            except Exception:  # noqa: BLE001 — 拘束未対応でも継続
                pass


def _plan_box_bounds(
    g2phases, g2hists, histograms, stab: StabilityOptions
) -> "tuple[BoxBound, ...]":
    """`StabilityOptions` の箱拘束設定を GSAS 変数名つきの箱へ展開する (REQ-SAR-201)。

    展開に必要な「相 id / ヒストグラム id / 初期格子 / 宣言ジオメトリ」は GSAS オブジェクトと
    spec の両方に散っているため、engine 側で束ねて `bounds` の純関数へ渡す
    (`bounds` モジュールは GSAS を一切知らない = テストが `-m "not gsas"` で回る)。

    **構造パラメータ (占有率・Uiso・座標) は決して含めない** (P-SAR-1)。
    """
    planned: list[BoxBound] = []
    for i, ph in enumerate(g2phases):
        pid = getattr(ph, "id", i)
        if stab.bound_cell is not None:
            try:
                cell = ph.get_cell()
                cell6 = [
                    float(cell[k])
                    for k in (
                        "length_a", "length_b", "length_c",
                        "angle_alpha", "angle_beta", "angle_gamma",
                    )
                ]
            except (KeyError, TypeError, ValueError, AttributeError):
                cell6 = []  # 格子が読めない相は箱なし (fail open)
            if cell6:
                planned.extend(cell_box_bounds(pid, cell6, stab.bound_cell))
        if stab.bound_size_strain:
            for j, hist in enumerate(g2hists):
                hid = getattr(hist, "id", j)
                planned.extend(
                    size_strain_box_bounds(
                        pid,
                        hid,
                        min_size=stab.min_size,
                        max_size=stab.max_size,
                        min_mustrain=stab.min_mustrain,
                        max_mustrain=stab.max_mustrain,
                    )
                )
    if stab.bound_displacement is not None:
        for j, hist in enumerate(g2hists):
            hid = getattr(hist, "id", j)
            spec = histograms[j] if j < len(histograms) else None
            bragg = getattr(spec, "geometry", None) is not Geometry.DEBYE_SCHERRER
            planned.extend(
                displacement_box_bounds(
                    hid, stab.bound_displacement, bragg_brentano=bragg
                )
            )
    return tuple(planned)


def _apply_box_bounds(gpx, planned: "Sequence[BoxBound]") -> "tuple[BoxBound, ...]":
    """箱を GSAS の ``parmMin``/``parmMax`` へ登録する (REQ-SAR-201)。

    ⚠ **これは最適化中の制約ではない**: `GSASIIstrMain.dropOOBvars` が精密化**後**に
    「範囲外なら境界へ丸めて ``parmFrozen`` へ追加」する事後処理である。したがって拘束は
    発散を*防ぐ*のではなく*止める*。止めた事実は `detect_bound_hits` が所見にする
    (REQ-SAR-202 — 握り潰さない)。

    古い GSAS で parmMin/parmMax 未対応でも精密化は継続する (`_bound_occupancy` 流儀)。

    :returns: **実際に登録できた側だけ**を持つ箱。片側の登録に失敗しても、成功した側は
        境界検出の対象に残す — 登録された箱で凍結が起きたのに所見が出ない (= 検出できない
        失敗を作る, P-SAR-2) のを避けるため。両側とも失敗した箱は落とす
        (張っていない箱の「境界到達」は報告しない)。
    """
    applied: list[BoxBound] = []
    for b in planned:
        lo, hi = None, None
        if b.lo is not None:
            try:
                gpx.set_Controls("parmMin", float(b.lo), variable=b.variable)
                lo = b.lo
            except Exception:  # noqa: BLE001 — 未対応/解釈不能な変数名は当該側のみ諦める
                pass
        if b.hi is not None:
            try:
                gpx.set_Controls("parmMax", float(b.hi), variable=b.variable)
                hi = b.hi
            except Exception:  # noqa: BLE001
                pass
        if lo is None and hi is None:
            continue
        applied.append(BoxBound(variable=b.variable, lo=lo, hi=hi, kind=b.kind, reason=b.reason))
    return tuple(applied)


def _frozen_variables(gpx) -> "set[str]":
    """``Controls['parmFrozen']['FrozenList']`` を文字列集合として読む。

    境界到達 (REQ-SAR-202) の検出源。`GSASIIstrMain.dropOOBvars` は箱の外へ出た変数を
    ここへ追加する。**esd プルーニング (REQ-SAR-103) も同じリストへ書く**ため、呼び出し側は
    「箱を張った変数だけ」に絞り (`detect_bound_hits`)、さらに**自分が凍らせた名前を差分の
    基準側へ入れる** (`_bound_hit_baseline`) ことで取り違えを避ける。
    """
    try:
        return {str(v) for v in gpx.get_Frozen()}
    except Exception:  # noqa: BLE001 — 未対応/未初期化は「凍結なし」へ縮退 (fail open)
        return set()


def _hap_entries(gpx) -> "dict[str, tuple[object, dict]]":
    """``"p:h"`` (GSAS 変数名の相/ヒストグラム id) → (相, その相の HAP 辞書)。"""
    out: dict[str, tuple[object, dict]] = {}
    hist_ids = {h.name: getattr(h, "id", j) for j, h in enumerate(gpx.histograms())}
    for i, ph in enumerate(gpx.phases()):
        pid = getattr(ph, "id", i)
        for hname, hap in ph.data.get("Histograms", {}).items():
            if hname in hist_ids:
                out[f"{pid}:{hist_ids[hname]}"] = (ph, hap)
    return out


def _iso_hap_values(gpx) -> dict[str, float]:
    """保存状態の等方/uniaxial Size・Mustrain の値を GSAS 変数名で読む (``p:h:Size;i`` 等)。"""
    out: dict[str, float] = {}
    for prefix, (_ph, hap) in _hap_entries(gpx).items():
        for item in ("Size", "Mustrain"):
            try:
                kind, vals = hap[item][0], hap[item][1]
                if kind in ("isotropic", "uniaxial"):
                    out[f"{prefix}:{item};i"] = float(vals[0])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
    return out


def _clip_pin_to_box(gpx, clamp: SizeWritebackClamp) -> SizeWritebackClamp:
    """置き直す値を、その変数に張られた箱 (``parmMin``/``parmMax``) の中へ収める。

    箱が GSAS の書き戻し範囲より狭いとき、`SizeWritebackClamp.pinned` をそのまま置くと
    利用者が指定した箱の外の値で固定してしまう。
    """
    try:
        controls = gpx.data["Controls"]["data"]
        lows = {str(k): float(v) for k, v in controls.get("parmMinDict", {}).items()}
        highs = {str(k): float(v) for k, v in controls.get("parmMaxDict", {}).items()}
    except (KeyError, TypeError, ValueError, AttributeError):
        return clamp  # 箱が読めない = 箱なしとして扱う
    pinned = max(clamp.pinned, lows.get(clamp.variable, clamp.pinned))
    pinned = min(pinned, highs.get(clamp.variable, pinned))
    return clamp if pinned == clamp.pinned else _dc_replace(clamp, pinned=pinned)


def _pin_clamped_sizes(gpx, clamps: "Sequence[SizeWritebackClamp]") -> list[str]:
    """GSAS が書き戻しで丸めた Size を ``pinned`` へ置き、凍結する (返り値 = 凍結できた変数名)。

    丸めは Rvals の**後**に起きるので、置き直さずに凍結だけすると ``max(0.001, 負の巨大値)``
    = 最大の広がりのまま固定される (T4 実測で 12.76 → 27.4%)。値は HAP の
    ``Size[1][0]`` (``;i``) / ``Size[1][1]`` (``;a``) に書き、凍結は `_freeze_variables` と
    同じ ``parmFrozen`` 経路 (revert でスナップショットごと巻き戻る)。
    """
    entries = _hap_entries(gpx)
    names: list[str] = []
    for c in clamps:
        prefix, key = c.variable.rsplit(":", 1)
        target = entries.get(prefix)
        if target is None:
            continue
        try:
            target[1]["Size"][1][0 if key == "Size;i" else 1] = c.pinned
        except (KeyError, IndexError, TypeError):
            continue
        names.append(c.variable)
    return _freeze_variables(gpx, names)


def _bound_hit_baseline(
    frozen_before: "Iterable[str]", rescue_frozen: "Iterable[str]"
) -> "set[str]":
    """境界到達の差分基準 = 精密化前の凍結集合 ∪ **自分が救済で凍らせた変数** (REQ-SAR-202)。

    `detect_bound_hits` は「箱を張った変数が新たに凍結された」を境界到達と読むが、救済
    プルーニング (REQ-SAR-103) は**同じ ``parmFrozen`` へ書く**うえ、その凍結対象は箱付きの
    変数と名前空間が重なる (``0::A0`` / ``:0:Shift`` / ``0:0:Size;i`` はいずれも弱くなり得る)。
    救済は精密化呼び出しの**後**に走るので、素の ``frozen_before`` と突き合わせると
    **自分で凍らせた変数を「箱の外へ出た」と誤報する** — 箱もモデルも正しいのに
    「箱が間違っている」と読める所見が出る、最悪の静かな嘘になる。

    救済で凍らせた名前を基準側へ入れることで、救済の再精密化サイクル中に**本当に**箱の外へ
    出た変数 (別名) は引き続き拾える (窓を狭めるのではなく、帰属の判っている分だけ除く)。
    """
    return set(frozen_before) | set(rescue_frozen)


def _equiv_positions(gpx, pid, idxs, axes: "Sequence[int]" = (0, 1, 2)) -> None:
    """原子群の座標 (dAx/dAy/dAz shift) を等値拘束する (共有サイト/共位置を保つ)。

    GSAS-II の座標精密化は shift 変数 (dAx 等) で行うため、shift を等値にすれば共位置の原子が
    同じだけ動き相対位置を保つ (初期共位置が前提)。

    :param axes: 等値にする軸 (`_independent_axes`)。結束した特殊位置 (x,x,x 等) の従属軸 (dAy/dAz) は既に
        サイト対称で代表軸の従属変数なので、原子間でさらに等値にすると GSAS が ``Constraint error`` で精密化を
        拒む (座標の段が毎回 revert され、座標を一度も精密化しないフィットが完走する)。代表軸だけを渡す
    """
    if len(idxs) < 2:
        return
    for axis in axes:
        coord = ("dAx", "dAy", "dAz")[axis]
        try:
            gpx.add_EquivConstr([f"{pid}::{coord}:{i}" for i in idxs])
        except Exception:
            pass


def _independent_axes(ph, idxs, getcsxinel=None) -> "tuple[int, ...]":
    """共位置の組の座標の独立変数 (結束の代表軸)。site symmetry が読めないなら 3 軸 (従来どおり)。

    :raises InvalidPhaseSpecError: 組の原子の site symmetry が食い違う (本当は共位置でない・桁落ちで特殊位置から
        外れた)。3 軸の等値へ黙って戻すと結束した側で GSAS が ``Constraint error`` を出し、座標の段が毎回 revert
        される。TOPAS (`structure_to_topas_phase`) も同じ入力を拒む
    """
    if getcsxinel is None:
        try:
            from GSASII import GSASIIspc as G2spc

            getcsxinel = G2spc.GetCSxinel
        except Exception:  # noqa: BLE001 — GSAS 無しは従来の 3 軸
            return (0, 1, 2)
    try:
        cs = int(ph.data["General"]["AtomPtrs"][2])
        syms = {str(ph.data["Atoms"][i][cs]).strip() for i in idxs}
    except Exception:  # noqa: BLE001 — 読めなければ従来の 3 軸
        return (0, 1, 2)
    if len(syms) != 1:
        ct = int(ph.data["General"]["AtomPtrs"][1])
        labels = [str(ph.data["Atoms"][i][ct - 1]) for i in idxs]
        raise InvalidPhaseSpecError(
            f"共位置の組 {labels} の原子の site symmetry が違います ({sorted(syms)})。組の原子は同じ座標に置いてください"
        )
    try:
        return tuple(rep for rep, _members in tied_axis_groups(getcsxinel, syms.pop()))
    except Exception:  # noqa: BLE001 — 読めなければ従来の 3 軸
        return (0, 1, 2)


def _known_label_groups(groups, labels) -> tuple[tuple[str, ...], ...]:
    """組から相に無いラベルを除く (混合占有の組は既存経路で未知ラベルを許容している)。"""
    known = set(labels)
    return tuple(tuple(lab for lab in g if lab in known) for g in groups)


def _checked_uiso_groups(spec: PhaseSpec, labels: "list[str]") -> tuple[tuple[str, ...], ...]:
    """`uiso_equiv_groups` を検査し、混合占有の組と合併した Uiso の等値の組を返す (P1a)。

    **精密化の前に分かる誤りはここで止める** (段ごとの revert に溶かすと、全 uiso 段が
    ``revert_reason="error"`` のまま「Uiso を一度も精密化しない」フィットが完走する):
    相に無いラベル・2 原子未満の組・free/frozen_uiso_labels で静的に割れる組。
    元素ランクの段で動的に割れる場合だけは段の例外 (`_update_atom_flags`) に任せる。

    :raises InvalidPhaseSpecError: 上の誤り (② は error dict へ縮退する)
    """
    bad = [list(g) for g in spec.uiso_equiv_groups if len(set(g)) < 2]
    if bad:
        raise InvalidPhaseSpecError(
            f"相 {spec.phase_name!r} の uiso_equiv_groups に 2 原子未満の組があります: {bad}"
        )
    missing = unknown_labels(spec.uiso_equiv_groups, labels)
    if missing:
        raise InvalidPhaseSpecError(
            f"相 {spec.phase_name!r} の uiso_equiv_groups に原子が無いラベルがあります: {missing}"
        )
    merged = merge_equiv_groups(
        _known_label_groups(spec.mixed_occupancy_groups, labels), spec.uiso_equiv_groups
    )
    declared = labels if spec.free_uiso_labels is None else list(spec.free_uiso_labels)
    released = set(declared) - set(spec.frozen_uiso_labels)
    split = partially_released_groups(merged, released)
    if split:
        raise InvalidPhaseSpecError(
            f"相 {spec.phase_name!r} の Uiso の等値の組 {split} が free_uiso_labels/"
            "frozen_uiso_labels で一部だけ解放されます。組の原子は全員解放か全員凍結にしてください"
        )
    return merged


def _setup_constraints(gpx, g2phases, g2hists, specs, getcsxinel=None) -> None:
    """占有率和=1・Uiso 等価 (混合占有) と相分率和=1 (多相) の制約を登録する (REQ-102/104)。

    占有率和=1 (add_EqnConstr) がないと占有率解放が発散し、Uiso 等価 (add_EquivConstr) が
    ないと少数占有原子の Uiso が発散する (T2 実測)。混合占有・単独解放の占有率は物理範囲 [0,1] に
    拘束する。多相では各ヒストグラムで相分率和=1 を課す。

    相の指定のラベルは `run_auto_rietveld` が ``add_phase`` 直後に `check_phase_spec_labels` で
    検査済み (相にある・1 原子だけを指す・組は異なる 2 原子以上)。ここで相に無いラベルを
    **飛ばさない** — 以前の ``if lab in label_to_idx`` / ``len(idxs) < 2: continue`` は綴り違いの
    拘束を黙って捨てていた。検査を経ずに来たら ``KeyError`` で落ちる方が正しい。
    """
    # 混合占有: 占有率和=1 + Uiso 等価 + [0,1] 拘束。単独解放 (free_occ) も [0,1] 拘束。
    for ph, spec in zip(g2phases, specs):
        atoms = ph.data["Atoms"]
        ct = ph.data["General"]["AtomPtrs"][1]
        label_to_idx = {row[ct - 1]: i for i, row in enumerate(atoms)}
        pid = ph.id
        # Uiso の等値の組 (fit-then-judge P1a): 指定があれば混合占有の Uiso 等価と**合併して
        #   1 回だけ**張る (同じ変数を 2 つの組に入れない)。指定が無ければ従来どおり混合占有の
        #   組ごとに張る (既存経路はビット同一)。
        uiso_groups: tuple[tuple[str, ...], ...] = ()
        if spec.uiso_equiv_groups:
            uiso_groups = _checked_uiso_groups(spec, list(label_to_idx))
        for group in spec.mixed_occupancy_groups:
            idxs = [label_to_idx[lab] for lab in group]
            fracs = [f"{pid}::Afrac:{i}" for i in idxs]
            uisos = [f"{pid}::AUiso:{i}" for i in idxs]
            gpx.add_EqnConstr(1.0, fracs, [1.0] * len(fracs))
            if not spec.uiso_equiv_groups:
                gpx.add_EquivConstr(uisos)
            for frac in fracs:
                _bound_occupancy(gpx, frac)
            # 共有サイトは共位置: 座標 (dAx/dAy/dAz) も等値拘束する (結束した特殊位置は代表軸だけ)。
            _equiv_positions(gpx, pid, idxs, _independent_axes(ph, idxs, getcsxinel))
        for group in uiso_groups:
            idxs = [label_to_idx[lab] for lab in group if lab in label_to_idx]
            if len(idxs) >= 2:
                gpx.add_EquivConstr([f"{pid}::AUiso:{i}" for i in idxs])
        # 明示的な座標等値グループ (共位置 H/D 対など)。
        for group in spec.position_equiv_groups:
            idxs = [label_to_idx[lab] for lab in group]
            _equiv_positions(gpx, pid, idxs, _independent_axes(ph, idxs, getcsxinel))
        for lab in spec.free_occupancy_labels:
            _bound_occupancy(gpx, f"{pid}::Afrac:{label_to_idx[lab]}")
        # 占有率等値 (D₂O の D を親水 O に連動): add_EquivConstr で 1 変数に束ねる。
        for group in spec.occupancy_equiv_groups:
            gpx.add_EquivConstr([f"{pid}::Afrac:{label_to_idx[lab]}" for lab in group])
        # 占有率和 (H/D ミキシング): (親, 子1, 子2, ...) で Σ子 − 親 = 0 を課す。
        for group in spec.occupancy_sum_groups:
            parent = label_to_idx[group[0]]
            children = [label_to_idx[lab] for lab in group[1:]]
            variables = [f"{pid}::Afrac:{i}" for i in children] + [f"{pid}::Afrac:{parent}"]
            gpx.add_EqnConstr(0.0, variables, [1.0] * len(children) + [-1.0])

    # 多相: 各ヒストグラムで相分率 (HAP Scale) 和 = 1 (REQ-104)
    if len(g2phases) > 1:
        for hist in g2hists:
            hid = hist.id
            scales = [f"{ph.id}:{hid}:Scale" for ph in g2phases]
            gpx.add_EqnConstr(1.0, scales, [1.0] * len(scales))


def _atomic_number(raw: str) -> int:
    """GSAS の原子 type (例 "Fe+2") から原子番号を返す (不明は 0)。"""
    return atomic_number(raw)


def _polar_origin_plan(g2phases, specs, getcsxinel=None) -> list[tuple]:
    """`fix_polar_origin` の相ごとに、原点固定の拘束を**決める** (登録はしない)。

    原子の選び方は座標の値に依らない (散乱能・site symmetry・凍結の有無だけ) ので、座標の初期摂動の
    前に決めても後に決めても同じ。摂動 (`_apply_coord_jitter`) はこれで原点を決める原子を知り、
    その原子を動かさない (fit-then-judge P1-1B)。

    :returns: ``(相, spec, polax, 拘束の列, ラベル→原子行の添字)`` の列
    :raises InvalidPhaseSpecError: 原点を固定できない (`polar_origin_constraints` の ValueError)
    """
    plan: list[tuple] = []
    targets = [(ph, spec) for ph, spec in zip(g2phases, specs) if spec.fix_polar_origin]
    if not targets:
        return plan
    if getcsxinel is None:
        from GSASII import GSASIIspc as G2spc

        getcsxinel = G2spc.GetCSxinel
    for ph, spec in targets:
        general = ph.data["General"]
        polax = str(general["SGData"].get("SGPolax", ""))
        cx, ct, cs, cia = general["AtomPtrs"]
        frozen = set(spec.frozen_coord_labels)
        sites: list[AtomSite] = []
        index_of: dict[str, int] = {}
        for i, row in enumerate(ph.data["Atoms"]):
            label = str(row[ct - 1])
            index_of[label] = i
            sym = str(row[cs]).strip()
            try:
                xid, xcoef = getcsxinel(row[cs])[:2]
                has_free = any(xid)
            except Exception:  # noqa: BLE001 — `_phase_atom_info` と同じ規則
                # 解釈できない原子: engine は "1" 以外を凍結する。凍結された原子は (どの方向へも
                # 動けるものとして) 原点を決めているので、一般位置の形で「精密化しない」と置く。
                xid, xcoef = (1, 2, 3), (1.0, 1.0, 1.0)
                has_free = sym == "1"
            sites.append(
                AtomSite(
                    label=label,
                    z=float(_atomic_number(row[ct])),
                    xid=tuple(int(v) for v in xid),  # type: ignore[arg-type]
                    xcoef=tuple(float(v) for v in xcoef),  # type: ignore[arg-type]
                    refined=has_free and label not in frozen,
                )
            )
        try:
            constraints = polar_origin_constraints(polax, sites)
        except ValueError as exc:
            raise InvalidPhaseSpecError(
                f"相 {spec.phase_name!r} の極性原点を固定できません: {exc}"
            ) from exc
        plan.append((ph, spec, polax, constraints, index_of))
    return plan


def polar_origin_atoms(g2phases, specs, getcsxinel=None) -> dict[str, set[str]]:
    """相名 → 極性原点を決める (固定される) 原子ラベル。"""
    return {
        phase: set(atoms) for phase, atoms in polar_origin_axes(g2phases, specs, getcsxinel).items()
    }


def polar_origin_axes(g2phases, specs, getcsxinel=None) -> dict[str, dict[str, set[int]]]:
    """相名 → 極性原点を決める原子 → 固定される座標の軸 (0=x,1=y,2=z)。座標の摂動から外すのに使う。"""
    out: dict[str, dict[str, set[int]]] = {}
    for _ph, spec, _polax, constraints, _index in _polar_origin_plan(g2phases, specs, getcsxinel):
        for label, terms in constraints:
            axes = out.setdefault(spec.phase_name, {}).setdefault(label, set())
            axes.update("xyz".index(axis) for axis, _ in terms)
    return out


def _coord_jitter_skips(
    g2phases, specs, getcsxinel=None
) -> "tuple[dict[str, tuple[str, ...]], dict[str, dict[str, set[int]]]]":
    """座標の初期摂動で動かさないもの (fit-then-judge P1-1B)。

    - 凍結した原子 (``frozen_coord_labels``) は原子ごと
    - 極性原点を決める原子は**固定される軸だけ** (その原子の他の自由軸は振る — 原子ごと外すと試験して
      いない軸を「試験した」と数える)

    :returns: (相名 → 動かさないラベル, 相名 → 原点を決める原子 → 動かさない軸)
    """
    origin_axes = polar_origin_axes(g2phases, specs, getcsxinel)
    skip = {p.phase_name: tuple(p.frozen_coord_labels) for p in specs}
    return skip, origin_axes


def _colocated_groups(specs) -> "dict[str, tuple[tuple[str, ...], ...]]":
    """相名 → 共位置の原子ラベルの組 (座標シフトを等値にする組 = `_setup_constraints` の `_equiv_positions` と同じ:
    混合占有の組と ``position_equiv_groups``。重なる組は推移的に合併する)。座標の初期摂動で組を一緒に動かすのに使う。"""
    out: dict[str, tuple[tuple[str, ...], ...]] = {}
    for spec in specs:
        groups = merge_equiv_groups(spec.mixed_occupancy_groups, spec.position_equiv_groups)
        if groups:
            out[spec.phase_name] = tuple(tuple(g) for g in groups)
    return out


def _apply_polar_origin(gpx, g2phases, specs, getcsxinel=None) -> list[dict]:
    """`PhaseSpec.fix_polar_origin` の相に、極性方向の原点固定を登録する (fit-then-judge P1a)。

    精密化する原子の判定は `_phase_atom_info` と同じ規則 (自由座標を持つ原子 −
    `frozen_coord_labels`)。site symmetry を解釈できない原子は engine が座標を凍結するので、
    「動けるが凍結された原子」(= 原点を決めている) として扱う (その原子は
    `coordinate_freedom_mismatches` に現れる)。拘束の決め方は `_polar_origin_plan` (摂動と共用)。

    :param getcsxinel: site symmetry → `GetCSxinel` の戻り値 (テスト注入用。None なら GSAS)。
    :returns: 登録した固定の記録 (ledger 用)。
    """
    applied: list[dict] = []
    for ph, spec, polax, constraints, index_of in _polar_origin_plan(g2phases, specs, getcsxinel):
        for label, terms in constraints:
            idx = index_of[label]
            names = [f"{ph.id}::dA{axis}:{idx}" for axis, _ in terms]
            if len(terms) == 1:
                gpx.add_HoldConstr(names)
            else:
                gpx.add_EqnConstr(0.0, names, [c for _, c in terms])
            applied.append(
                {
                    "phase": spec.phase_name,
                    "polax": polax,
                    "atom": label,
                    "terms": [[axis, c] for axis, c in terms],
                }
            )
    return applied


def _apply_content_constraint(gpx, g2phases, g2hists, content_constraint) -> None:
    """相間の線形 Scale 拘束 Σ cᵢ·Scaleᵢ = 0 を登録する (FR-318 lock_fractions, T12)。🔵

    総アルカリ量拘束はモル量 ∝ Scaleᵢ·Zᵢ を使うと Scale について**線形**:
    ``Σ Scaleᵢ·Zᵢ·(xᵢ − x_total) = 0``。係数 ``cᵢ = Zᵢ·(xᵢ − x_total)`` を相名キーで受け取り、
    各ヒストグラムの Scale 変数へ `add_EqnConstr` する (相 id 混在の前例 = 相分率和=1)。

    ⚠ **2 相では和=1 と合わせ相分率が完全決定される** — XRD は分率に寄与しなくなり Rwp が
    一致度の検定量になる。既定モードにしない理由 (設計 Correction A)。**実行可能性
    (feasibility) と縮退 (xᵢ 等値) のゲートは呼び出し側の責務** (`operando.coulometry.feasibility`)
    — 本関数は機械的に登録するだけ。係数が全て ~0 (縮退) の場合のみ安全側で skip する。
    """
    if not content_constraint or len(g2phases) < 2:
        return
    for hist in g2hists:
        hid = hist.id
        variables: list[str] = []
        mults: list[float] = []
        for ph in g2phases:
            c = content_constraint.get(ph.name)
            if c is None or not math.isfinite(float(c)):
                continue
            variables.append(f"{ph.id}:{hid}:Scale")
            mults.append(float(c))
        if len(variables) >= 2 and any(abs(m) > 1e-12 for m in mults):
            gpx.add_EqnConstr(0.0, variables, mults)


def _apply_coord_jitter(
    g2phases,
    jitter_ang: "Mapping[str, float]",
    seed: int,
    getcsxinel=None,
    *,
    frozen: "Mapping[str, Iterable[str]] | None" = None,
    frozen_axes: "Mapping[str, Mapping[str, Iterable[int]]] | None" = None,
    fixed_magnitude: bool = False,
    sign: int = 1,
    moved: "list[str] | None" = None,
    shifts: "dict[str, float] | None" = None,
    colocated: "Mapping[str, Sequence[Sequence[str]]] | None" = None,
) -> int:
    """原子座標に**対称性を壊さない**初期摂動を掛ける (マルチスタートの構造軸)。

    Rietveld の局所解は主に**構造 (原子座標)** にあり、格子だけ振っても「格子のベイスンが
    1 つ」しか言えない。ここが Issue #13 で「原子座標摂動は M-later」と書かれていた欠落である。

    **対称性が自由な軸だけを動かす**。特殊位置の原子を動かすと空間群が壊れるので、
    `GetCSxinel` の 3 状態 (`atomrows.free_index_from_site_symmetry`) を見て:

    - ``0`` (対称拘束で固定) の軸は**触らない**
    - 正値が他軸と一致する (結束) 軸は**代表の乱数 1 回ぶんを係数どおり一緒に**動かす
      (`atomrows.tied_axis_groups`)。GSAS の結束はシフトの等値であり、精密化の前に従属座標を
      揃え直さない — 代表だけを書き換えると結束が壊れた出発点のずれが最終座標に残り、
      偽のベイスン分岐になる (実測: `tests/autorietveld/test_coord_jitter_tied_gsas.py`)

    **精密化しない原子も動かさない** (``frozen``)。摂動は「精密化が初期値から同じ解へ戻るか」の
    試験であり、coords 段が解放しない原子 (`_phase_atom_info` が除外する `frozen_coord_labels`)
    を動かすと**摂動値がそのまま最終解**になる — 開始点ごとに違う値で固定されるので、
    `agreement` はそれを偽のベイスン分岐として報告する。

    :param jitter_ang: 相名 → 変位の大きさ (**Å**)。分率にしないのは軸ごとに意味が変わるため
        (a=5Å と c=20Å では分率 0.01 の実距離が 4 倍違う)
    :param seed: 乱数種。同じ種なら何度実行してもビット同一 (NFR-102)
    :param frozen: 相名 → 動かさない原子ラベル (``PhaseSpec.frozen_coord_labels``)。
        凍結原子は乱数を消費しない。凍結の無い入力は従来とビット同一だが、乱数列は全相で
        1 本なので、凍結原子を持つ相より**後ろの相**は引く値がずれる (決定論は保たれる)
    :param frozen_axes: 相名 → 原子ラベル → 動かさない軸 (0=x,1=y,2=z)。極性原点の hold のように
        **軸単位で**固定された座標を外す (原子ごと外すと、その原子の他の自由軸を試験しないまま
        「試験した」と数えることになる — fit-then-judge P1-1B)
    :param fixed_magnitude: 真なら変位の大きさを ``amp`` に固定し、向きだけを乱数で決める
        (初期値プローブ用: 一様乱数だと一致の許容幅より小さい変位が混ざり「戻った」が空虚になる)
    :param sign: ``fixed_magnitude`` のとき全変位に掛ける向き (±δ の 2 開始点)
    :param moved: 与えると、動かした座標のキー ``"<相>.<ラベル>.<x|y|z>"`` を追記する (結束の組は
        従属側も含めて全軸 — 初期値を一緒に書き換えたので試験している)。値ごとの証人 (`claims`) が
        「この座標は試験した」を判定するのに使う
    :param shifts: 与えると、同じキー → 実際に動かした分率の絶対値を書く。結束の組の従属軸は係数比ぶんしか
        動かないので、claims は「振った量が許容幅を超えたか」を軸ごとにこれで判定する
    :param colocated: 相名 → 共位置の原子ラベルの組 (`_colocated_groups`: 混合占有・``position_equiv_groups``)。
        組の原子には**同じ変位**を掛ける (乱数は組の最初の原子で 1 回だけ引く)。engine は共位置を座標シフトの
        等値 (`_equiv_positions`) で保つだけで値を揃え直さないので、原子ごとに別の乱数を掛けると出発点で開いた
        共位置のずれが最終座標に残り、偽の「初期値依存」になる (P1.5 の S-dev, 混合占有の Fe2/Mg2)。
        組の 1 原子でも凍結なら組ごと動かさず、軸単位の固定 (``frozen_axes``) は組の和集合を全員に当てる。
        組の無い入力はビット同一
    :returns: **実際に動かした独立変数の数** (結束の組は 3 軸を書き換えても 1 と数える — 書き換えた軸の一覧は
        ``moved``)。0 は「この軸では試験していない」を意味し、呼び出し側はそれを傍証と呼んではならない
        (高対称構造では全軸が固定され得る)
    """
    if not jitter_ang:
        return 0
    if getcsxinel is None:
        try:
            from GSASII import GSASIIspc as G2spc

            getcsxinel = G2spc.GetCSxinel
        except Exception:  # noqa: BLE001 — GSAS 無しは「動かさない」へ縮退 (fail open)
            return 0
    rng = np.random.default_rng(seed)
    n_moved = 0
    for ph in g2phases:
        amp = jitter_ang.get(ph.name)
        if not amp or not math.isfinite(float(amp)) or float(amp) <= 0.0:
            continue
        try:
            atoms = ph.data["Atoms"]
            ptrs = ph.data["General"]["AtomPtrs"]
            cx, ct, cs = int(ptrs[0]), int(ptrs[1]), int(ptrs[2])
            cell = ph.get_cell()
            lengths = (
                float(cell["length_a"]), float(cell["length_b"]), float(cell["length_c"])
            )
        except Exception:  # noqa: BLE001 — 構造が読めない相はスキップ
            continue
        skip = {str(lab) for lab in (frozen or {}).get(ph.name, ())}
        skip_axes = {
            str(lab): {int(a) for a in axes}
            for lab, axes in ((frozen_axes or {}).get(ph.name, {}) or {}).items()
        }
        # 共位置の組: 1 原子でも凍結なら組ごと凍結、軸の固定は組の和集合 (全員が同じだけ動くように)
        group_of: dict[str, int] = {}
        for gi, group in enumerate((colocated or {}).get(ph.name, ()) or ()):
            labels = [str(lab) for lab in group]
            if any(lab in skip for lab in labels):
                skip.update(labels)
            held_union = set().union(*(skip_axes.get(lab, set()) for lab in labels))
            for lab in labels:
                group_of[lab] = gi
                if held_union:
                    skip_axes[lab] = set(held_union)
        group_delta: dict[tuple[int, int], float] = {}
        for row in atoms:
            label = str(row[ct - 1])
            if skip and label in skip:
                continue
            gi = group_of.get(label)
            # 0 = 対称固定は触らない / 結束軸は代表の乱数 1 回ぶんを係数どおり従属軸にも掛ける
            #   (GSAS は精密化前に従属座標を揃え直さないので、代表だけ動かすと結束が壊れたまま残る)
            for rep_axis, members in tied_axis_groups(getcsxinel, row[cs]):
                held = skip_axes.get(label, ())
                if any(m in held for m, _ in members):
                    # 軸単位で固定された座標 (極性原点の hold 等) を含む組は動かさない — 結束の組は
                    #   1 変数なので、一部の軸だけ動かすと結束が壊れる
                    continue
                # Å の変位を分率へ直す。**どの軸の変位も amp Å 以下**: 組の中で |倍率|·軸長 が最大の
                #   軸で割る ((x,2x,z) の y は x の 2 倍動くので)。組が 1 軸なら代表の軸長で割るのと
                #   同じ (結束の無い構造はビット同一)
                span = max(
                    abs(ratio) * (lengths[m] if lengths[m] > 0 else 1.0) for m, ratio in members
                )
                shared = None if gi is None else group_delta.get((gi, rep_axis))
                if shared is not None:
                    # 共位置の組の 2 番目以降: 最初の原子と同じ変位 (乱数を引かない・独立変数に数えない)
                    delta = shared
                elif fixed_magnitude:
                    # 大きさは amp に固定、向きだけ乱数 (± の 2 開始点で sign が反転する)
                    unit = 1.0 if float(rng.uniform(-1.0, 1.0)) >= 0.0 else -1.0
                    delta = sign * unit * float(amp) / span
                else:
                    # 一様 [-amp, +amp]
                    delta = float(rng.uniform(-1.0, 1.0)) * float(amp) / span
                try:
                    shifted = [(m, float(row[cx + m]) + ratio * delta) for m, ratio in members]
                except Exception:  # noqa: BLE001 — 読めない行はスキップ
                    continue
                for m, value in shifted:
                    row[cx + m] = value
                if shared is None:
                    n_moved += 1
                    if gi is not None:
                        group_delta[(gi, rep_axis)] = delta
                for m, ratio in members:
                    key = f"{ph.name}.{label}.{'xyz'[m]}"
                    if moved is not None:
                        # 書き換えた座標を全部記録する (結束の従属側も初期値を一緒に動かしたので試験した)
                        moved.append(key)
                    if shifts is not None:
                        shifts[key] = abs(ratio * delta)
    return n_moved


def _apply_initial_occupancies(g2phases, occupancies: Mapping[str, Mapping[str, float]]) -> None:
    """原子占有率を initial_occupancies で初期化する (FR-318 fix/warm-start 用, T8)。🔵

    `_apply_initial_fractions` (Scale シーダー) の占有率版。add_phase 直後・制約登録前に呼ぶ。
    値のみ差し替え、精密化フラグ (F) は触らない — **fix (凍結) は構造的に実現される**:
    原子がどの占有率グループ (`mixed_occupancy_groups`/`free_occupancy_labels` 等) にも属さなければ
    `_update_atom_flags` が F フラグを立てず、seed 値のまま固定される。逆に diagnose の
    warm-start では占有率グループ宣言と併用し、seed から精密化を出発させる。

    fail-open: 未知の相名/ラベル・非有限値は無視 (分率シーダーと同じ規律)。
    **範囲検証 ([0,1]) は `run_auto_rietveld` 冒頭で実施済み** (GSAS に触れる前に大声で失敗)。
    """
    if not occupancies:
        return
    for ph in g2phases:
        vals = occupancies.get(ph.name)
        if not vals:
            continue
        try:
            atoms = ph.data["Atoms"]
            cx, ct, _cs, _cia = ph.data["General"]["AtomPtrs"]
            label_to_idx = {str(row[ct - 1]): i for i, row in enumerate(atoms)}
        except Exception:  # noqa: BLE001 — 構造差は相ごとスキップ
            continue
        for lab, v in vals.items():
            idx = label_to_idx.get(str(lab))
            if idx is None or not math.isfinite(float(v)):
                continue
            atoms[idx][cx + 3] = float(v)


def _apply_bond_restraints(gpx, g2phases, bond_restraints) -> None:
    """相名→結合距離ソフト拘束を GSAS-II Bond restraint として登録する (O–H/D 漂流防止の意図)。

    ``ph.addDistRestraint`` は**現在座標**で origin×target の距離が ``[bond/factor, bond*factor]`` に入る
    対を探して登録するため、**初期座標が理想幾何のうちに呼ぶ**必要がある (呼出は精密化開始前)。
    拘束は gpx データツリーに保存され revert (スナップショット復元) 後も保持される。不正 spec・GSAS
    未対応・ラベル不一致は当該拘束のみスキップして継続する (EDGE)。

    **weight は相単位**: GSAS の ``setDistRestraintWeight`` が相全体の wtFactor を設定するため、同一相の
    複数 spec で異なる weight を与えても**最後に指定された値**が相全体に適用される (per-bond 重みは不可)。
    通常は同一相の全 spec に同じ weight を渡す。既定 1000.0。

    ⚠ **本バージョンの GSAS-II では headless 最小二乗で距離拘束として機能しない** (Issue #112,
    PbSO4 統制実験で確定)。``_apply_chem_comp_restraints`` と同根: ``GSASIIstrMath.errRefine`` が
    penalty 残差を ``if len(pVals) and dlg:`` (L5203) でゲートし headless (dlg=None) では χ² から
    除外する。``penaltyFxn``/``penaltyDeriv`` は Bond/Angle/ChemComp を共有処理するため Bond も
    同じゲート下。ChemComp が完全不動なのに対し Bond は HessRefine 経由 (Vec/Hess は非ゲート) で
    **小さな飽和摂動**を注入するが、距離ターゲットには追従しない (実測: ターゲット 1.9/2.3 Å で
    最終 S–O2 がビット同一・データ値近傍に留まる = target-invariant) — 距離拘束としては非機能で、
    むしろ Rwp を僅かに悪化させる。よって**登録はするが拘束効果は期待しないこと**。NaCuHCF の
    「ND 18→14.7% 頑健改善」(PR #42) は bond restraint でなく水 O/D の **U (ADP) 自由精密化** が
    主因だった (memo [nacuhcf-dh-determinability] と整合)。GSAS-II 更新で修復された場合に検知する
    カナリアが ``tests/autorietveld/test_charge_constraint_gsas.py::TestBondRestraintHeadlessCanary``
    (target-invariance が破れたら fail → 本 caveat と依存機能を再検証する)。
    """
    if not bond_restraints:
        return
    rroot = gpx.data.setdefault("Restraints", {"data": {}})
    rdata = rroot.setdefault("data", {})
    for ph in g2phases:
        specs = bond_restraints.get(ph.name)
        if not specs:
            continue
        # 相ごとの Bond 拘束ツリーを初期化 (addDistRestraint が参照する既定構造)。
        entry = rdata.setdefault(ph.name, {})
        entry.setdefault("Bond", {"wtFactor": 1.0, "Range": 1.1, "Bonds": [], "Use": True})
        weight = 1000.0  # 相単位 wtFactor (最後に指定された spec の weight を採用)
        for spec in specs:
            try:
                # 必須/任意キーの取り出しも try 内 (不正 spec は当該拘束のみスキップ)。
                origin = [str(a) for a in spec["origin"]]  # type: ignore[index]
                target = [str(a) for a in spec["target"]]  # type: ignore[index]
                dist = float(spec["distance"])  # type: ignore[index]
                esd = float(spec.get("esd", 0.02))  # type: ignore[union-attr]
                factor = float(spec.get("factor", 1.5))  # type: ignore[union-attr]
                weight = float(spec.get("weight", weight))  # type: ignore[union-attr]
                ph.addDistRestraint(origin, target, dist, factor=factor, ESD=esd)
            except Exception:  # noqa: BLE001 — 不正 spec/ラベル不一致/未対応はスキップし継続
                continue
        try:
            ph.setDistRestraintWeight(weight)
        except Exception:  # noqa: BLE001
            pass


def _apply_chem_comp_restraints(gpx, g2phases, chem_comp_restraints) -> None:
    """相名→組成 (ChemComp) ソフト拘束を GSAS-II Restraints ツリーへ直接注入する (FR-318 T10)。🔵

    GSAS-II 本体は化学組成拘束を実装している (`GSASIIstrMath` の penalty:
    ``calc = Σ mult·occ·factor`` vs ``obs`` を ``esd`` 重みで罰し、``Afrac`` 微分も持つ) が、
    scriptable API は Bond 拘束しか露出していない。そこで `_apply_bond_restraints` と同じ手口で
    ``gpx.data['Restraints']['data'][phase]['ChemComp']['Sites']`` へ
    ``[ranIds, factors, obs, esd]`` を直接書く。Restraints ツリーは gpx に保存されるため
    revert (スナップショット復元) 後も保持される (Bond と同じ性質)。

    ⚠ **本バージョンの GSAS-II では headless 最小二乗で restraint penalty が機能しない**
    (FR-318 実測, 3 経路で確認):

    1. 既定 (analytic Hessian, dlg=None): `errRefine` が penalty 項を ``if len(pVals) and dlg:``
       ゲート内で χ² に連結するため **目的関数から除外** — Marquardt は penalty を無視して
       データ解へ収束する (ChemComp 目標 3.2 [occ 0.8] vs 収束 occ 1.018, 重み 4e8 でも不動)。
    2. ダミー dlg 注入 (penalty を χ² に含める): `HessRefine` の penalty 勾配符号がデータ側と
       逆 (`Vec -=` vs データ `Vec +=`, dy=obs−calc は同一) のためステップが**逆方向** (occ
       1.0→1.2) に出て全ステップ棄却 → `Aborted: True` でロールバック。
    3. analytic Jacobian + ダミー dlg: shift/esd 0.000 (全パラメータ不動)。

    よって **soft モードは注入まで実装するが実質無効** — `insitu.charge.plan_frame_constraint`
    は soft を diagnose へ縮退させ警告する。GSAS-II 更新で修復された場合に検知するカナリアが
    `tests/autorietveld/test_charge_constraint_gsas.py::TestChemCompRestraint` (fail したら
    soft モードを再有効化する)。既存 `bond_restraints` も同じゲートの影響下にある (Issue 化)。

    **単位**: ``total`` は **セルあたり原子数** (Σ mult·occ·factor の目標値)。式単位あたり量 x を
    拘束したい場合は呼び出し側が ``x × Z`` に換算して渡す (①コアは GSAS ネイティブ単位)。

    各 spec: ``{"labels": [原子ラベル…], "total": セルあたり目標, "esd": 目標の esd,
    "factors": ラベル毎係数 (省略時 1.0), "weight": 相単位 wtFactor}``。
    不正 spec・ラベル不一致は当該拘束のみスキップして継続する (Bond と同じ縮退規律)。
    """
    if not chem_comp_restraints:
        return
    rroot = gpx.data.setdefault("Restraints", {"data": {}})
    rdata = rroot.setdefault("data", {})
    for ph in g2phases:
        specs = chem_comp_restraints.get(ph.name)
        if not specs:
            continue
        entry = rdata.setdefault(ph.name, {})
        cc = entry.setdefault("ChemComp", {"wtFactor": 1.0, "Sites": [], "Use": True})
        try:
            atoms = ph.data["Atoms"]
            _cx, ct, _cs, cia = ph.data["General"]["AtomPtrs"]
            # ChemComp の ids は**原子 ranId** (row[cia+8])。行 index ではない。
            label_to_ranid = {str(row[ct - 1]): row[cia + 8] for row in atoms}
        except Exception:  # noqa: BLE001 — 構造差は相ごとスキップ
            continue
        weight = 1.0
        for spec in specs:
            try:
                labels = [str(x) for x in spec["labels"]]  # type: ignore[index]
                total = float(spec["total"])  # type: ignore[index]
                esd = float(spec.get("esd", 0.1))  # type: ignore[union-attr]
                factors = [
                    float(f)
                    for f in spec.get("factors", [1.0] * len(labels))  # type: ignore[union-attr]
                ]
                weight = float(spec.get("weight", weight))  # type: ignore[union-attr]
                if len(factors) != len(labels):
                    continue
                ids = [label_to_ranid[lab] for lab in labels]
                cc["Sites"].append([ids, factors, total, esd])
            except Exception:  # noqa: BLE001 — 不正 spec/ラベル不一致はスキップし継続
                continue
        cc["wtFactor"] = weight
        cc["Use"] = True


@dataclass(frozen=True)
class AtomMaps:
    """`_atom_result_maps` の戻り値 — **タプルではなく dataclass** にしてある理由。

    元は 4 要素タプルで、事前警告の呼び出し側が ``_, uiso_init, _, _ = ...`` と位置で
    受けていた。座標/座標 esd/自由度指標/Uiso esd を足して 8 要素にすると、次に 9 要素目を
    足した人が**位置をずらして静かに別の値を読む**。名前で受ければその事故が起きない。
    """

    occupancy: dict[str, dict[str, float]]
    uiso: dict[str, dict[str, float]]
    multiplicity: dict[str, dict[str, float]]
    occupancy_esd: dict[str, dict[str, "float | None"]]
    coords: dict[str, dict[str, tuple[float, float, float]]]
    coord_esd: dict[str, dict[str, CoordEsd]]
    coord_free_index: dict[str, dict[str, tuple[int, int, int]]]
    uiso_esd: dict[str, dict[str, "float | None"]]


def _atom_result_maps(g2phases, *, getcsxinel=None) -> AtomMaps:
    """ラベルキーの原子パラメータを抽出する (FR-318 T7/T11 + 構造一致判定の土台)。🔵

    `AutoRietveldResult.atom_occupancy`/`atom_uiso` は宣言されながら未配線だった
    (`_extract_state` は validity 用の位置リストしか作らない)。本関数がラベルキーで充填する。

    esd は `diagnostics.read_variable_esds` 経由で引く (``depSigDict`` を第一情報源にする唯一の
    実装)。**得られなかった変数は写像に載らない**ので、載っていないこと自体が「決まっていない」
    の信号になる — 呼び出し側が第 2 の規則を持たなくてよい。占有率/Uiso は 2 状態
    (``>0.0``/``None``)、座標は 3 状態 (対称固定の ``0.0`` を含む, `atomrows.coord_esd_states`)。

    抽出不能は当該相をスキップし例外を送出しない。⚠ **自由度指標の失敗で相を落としてはならない**
    — `GetCSxinel` は sytsym 名の変更で KeyError を出すことがあり (GSAS 自身が
    `GSASIIstrIO.py:1746-1749` でその場パッチしている)、それが相ごとの ``except`` に届くと
    その相の ``uiso`` まで落ちて `check_initial_uiso` が黙って弱まる。実際の防御は
    `atomrows.free_index_from_site_symmetry` の内部縮退にあり、ここで try を重ねる必要はない。

    :param getcsxinel: `GSASIIspc.GetCSxinel` の注入シーム (None で遅延 import)。
        **テストがこの機械に GSAS が入っているかで結果を変えないため**に必須の引数である —
        注入が無いと、GSAS 有りの環境では実関数が走り無しの環境では縮退経路が走るので、
        同じテストが CI とローカルで別の答えを出す (CI 導入時に 44 件が踏んだ穴と同型)。
    """
    occ: dict[str, dict[str, float]] = {}
    uiso: dict[str, dict[str, float]] = {}
    mult: dict[str, dict[str, float]] = {}
    occ_esd: dict[str, dict[str, float | None]] = {}
    coords: dict[str, dict[str, tuple[float, float, float]]] = {}
    coord_esd: dict[str, dict[str, CoordEsd]] = {}
    free_index: dict[str, dict[str, tuple[int, int, int]]] = {}
    uiso_esd: dict[str, dict[str, float | None]] = {}
    if getcsxinel is None:
        try:
            from GSASII import GSASIIspc as G2spc

            getcsxinel = G2spc.GetCSxinel
        except Exception:  # noqa: BLE001 — GSAS 無しは一般位置判定へ縮退 (fail open)

            def getcsxinel(_sym):  # type: ignore[misc]
                raise KeyError("GSASIIspc unavailable")

    for ph in g2phases:
        try:
            atoms = ph.data["Atoms"]
            ptrs = ph.data["General"]["AtomPtrs"]
            cs = int(ptrs[2])
            try:
                esds = read_variable_esds(ph.proj)
            except Exception:  # noqa: BLE001 — 共分散なしは「未精密化」に縮退
                esds = {}
            lookup = esds.get
            pid = ph.id
            p_occ: dict[str, float] = {}
            p_uiso: dict[str, float] = {}
            p_mult: dict[str, float] = {}
            p_occ_esd: dict[str, float | None] = {}
            p_coords: dict[str, tuple[float, float, float]] = {}
            p_coord_esd: dict[str, CoordEsd] = {}
            p_free: dict[str, tuple[int, int, int]] = {}
            p_uiso_esd: dict[str, float | None] = {}
            for i, row in enumerate(atoms):
                info = atom_row(row, ptrs)
                label = info.label
                p_occ[label] = info.occupancy
                p_mult[label] = info.multiplicity
                p_coords[label] = info.coords
                if info.uiso is not None:
                    p_uiso[label] = info.uiso
                    p_uiso_esd[label] = lookup(f"{pid}::AUiso:{i}")
                p_occ_esd[label] = lookup(f"{pid}::Afrac:{i}")
                # `GetCSxinel` の失敗は `free_index_from_site_symmetry` が内部で吸って
                # 保守的な縮退値を返す (ここで try を重ねても到達しない)。相ごとの
                # ``except`` に巻き込まれず uiso が生き残ることは
                # `test_a_failing_getcsxinel_does_not_drop_the_phase` が振る舞いで固定する。
                fi = free_index_from_site_symmetry(getcsxinel, row[cs])
                p_free[label] = fi
                p_coord_esd[label] = coord_esd_states(
                    fi, pid=pid, index=i, esd_lookup=lookup
                )
            occ[ph.name] = p_occ
            uiso[ph.name] = p_uiso
            mult[ph.name] = p_mult
            occ_esd[ph.name] = p_occ_esd
            coords[ph.name] = p_coords
            coord_esd[ph.name] = p_coord_esd
            free_index[ph.name] = p_free
            uiso_esd[ph.name] = p_uiso_esd
        except Exception:  # noqa: BLE001 — 構造差/抽出失敗は当該相をスキップし継続
            continue
    return AtomMaps(
        occupancy=occ,
        uiso=uiso,
        multiplicity=mult,
        occupancy_esd=occ_esd,
        coords=coords,
        coord_esd=coord_esd,
        coord_free_index=free_index,
        uiso_esd=uiso_esd,
    )


def _profile_esd_map(g2hists) -> tuple[dict[str, "float | None"], ...]:
    """ヒストグラム毎のプロファイル項 esd (索引順)。**2 状態** (``>0.0``/``None``)。

    ⚠ GSAS の装置変数名は ``:{hist.id}:{key}`` であって列挙索引ではない。単一プロジェクトでは
    一致するので既存の `_apply_profile_bounds` (enumerate 索引を使用) は実害を出していないが、
    ここは読み取りなので実 id を使う。
    """
    out: list[dict[str, float | None]] = []
    for h in g2hists:
        row: dict[str, float | None] = {}
        try:
            esds = read_variable_esds(h.proj)
            inst = h.data["Instrument Parameters"][0]
            hid = h.id
            for key in _PROFILE_INTROSPECT_KEYS:
                if key in inst:
                    row[key] = esds.get(f":{hid}:{key}")
        except Exception:  # noqa: BLE001 — 抽出不能は空 dict (EDGE-001 と同じ縮退)
            row = {}
        out.append(row)
    return tuple(out)


def _extract_state(phases):
    """validity 用に各相の格子/Uiso/占有率を GSAS-II から抽出する。"""
    refined_cells = {}
    uiso = {}
    occ = {}
    for ph in phases:
        cell = ph.get_cell()
        refined_cells[ph.name] = (
            float(cell["length_a"]),
            float(cell["length_b"]),
            float(cell["length_c"]),
            float(cell["angle_alpha"]),
            float(cell["angle_beta"]),
            float(cell["angle_gamma"]),
        )
        atoms = ph.data["Atoms"]
        cx, ct, cs, cia = ph.data["General"]["AtomPtrs"]
        occ[ph.name] = [float(row[cx + 3]) for row in atoms]
        uvals = []
        for row in atoms:
            if row[cia] == "I":
                uvals.append(float(row[cia + 1]))
        uiso[ph.name] = uvals
    return refined_cells, uiso, occ


def _space_group_operators(sgdata) -> "list[tuple[np.ndarray, np.ndarray]]":
    """GSAS の ``SGData`` から一般位置の対称操作を全部作る (``SGOps`` × 反転 × 格子心)。"""
    signs = (1.0, -1.0) if sgdata["SGInv"] else (1.0,)
    return [
        (sign * np.asarray(m, dtype=float), sign * np.asarray(t, dtype=float) + np.asarray(c, dtype=float))
        for c in sgdata["SGCen"] for sign in signs for m, t in sgdata["SGOps"]
    ]


def _contact_warnings(g2phases) -> tuple[str, ...]:
    """精密化後の座標で近すぎる原子の対を警告する (#198)。受理判定には使わない。"""
    out: list[str] = []
    for ph in g2phases:
        try:
            general = ph.data["General"]
            rows = [atom_row(row, general["AtomPtrs"]) for row in ph.data["Atoms"]]
            out.extend(short_contact_warnings(
                ph.name,
                [SiteAtom(r.label, r.element, r.coords, r.occupancy) for r in rows],
                _space_group_operators(general["SGData"]),
                general["Cell"][1:7],
            ))
        except Exception as exc:  # noqa: BLE001 — 観測の失敗でフィットを落とさない。黙りもしない
            out.append(f"相 {ph.name!r}: 原子間距離を検査できませんでした ({type(exc).__name__}: {exc})")
    return tuple(out)


def _phase_fraction_map(g2phases, g2hists) -> dict[str, float]:
    """相名→相分率 (先頭ヒストグラムの HAP Scale, 和=1 正規化) を返す (M9 逐次解析用)。

    単相は {name: 1.0}。多相は HAP Scale を抽出し総和で正規化する (和=1 制約下では概ね規格化済み)。
    抽出失敗の相は 0.0 を入れる。名前重複時は後勝ち (相名は一意想定)。
    """
    if not g2phases:
        return {}
    if len(g2phases) == 1:
        return {g2phases[0].name: 1.0}
    fracs = _extract_phase_fractions(g2phases, g2hists)  # g2phases 順に整列
    total = sum(f for f in fracs if math.isfinite(f) and f > 0)
    out: dict[str, float] = {}
    for ph, f in zip(g2phases, fracs):
        val = float(f) if math.isfinite(f) else 0.0
        out[ph.name] = (val / total) if total > 0 else 0.0
    return out


def _finite_or_zero(x: object) -> float:
    """非有限 (NaN/inf) を 0.0 に落として float 化する (esd の JSON 安全化)。

    esd の 0.0 は GSAS-II の慣習で「精密化していない/不確かさ不明」を表す
    (`get_cell_and_esd` も共分散なしの場合 0.0 を返す)。算出不能を同じ表現へ寄せる。
    """
    try:
        v = float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) else 0.0


def _weight_esd_or_none(x: object) -> float | None:
    """多相の重量分率 esd を純化する。**0.0 / 非有限 / 負は `None`**、正のみ値を残す (捏造防止)。

    **0.0 を捏造しない** (レビュー第6巡 HIGH — R5 の cell_esd と同型の再発): GSAS-II の
    `calcMassFracs` は相分率 (HAP Scale) が**最終精密化の共分散 varyList に無い**とき、当該
    ヒストグラムの**全相**の su を厳密に ``0.0`` にする (導関数ベクトル `Avec` が全 0 → sqrt(0))。
    これは「精密化して 0 に決まった」ではなく「**この精密化からは決まっていない**」を意味する。

    実測 (K₂Mn[Fe(CN)₆] M10 双方向解析 `publication_m10.csv`): fr213 は直前 fr212 と重量分率が
    **完全一致** (0.80115/0.19885) で su だけ 0.0、fr224 も fr223 と一致で su 0.0 — 全段 revert
    (warm-start 種のまま) で共分散に Scale が残らなかったフレームである。素通しすると
    ``wt = 0.199(0)`` = 無限精度の捏造が出版経路 (`phase_weight_fraction_esd`) へ流れる。

    **多相の real な決定では su>0 が保証される** (両分率が (0,1) にあれば `Avec` は非零・共分散の
    Scale 部分は正定値) ため、多相で su==0.0 は一意に「未決定」を指す。単相の自明な ``0.0``
    (`_weight_fraction_maps` の早期 return) は本関数を通さないので影響しない。
    """
    try:
        v = float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v <= 0.0:
        return None
    return v


#: `G2Phase.get_cell_and_esd()` の esd dict のキー (`refined_cells` と同じ a,b,c,α,β,γ 順)。
_CELL_ESD_KEYS = (
    "length_a", "length_b", "length_c", "angle_alpha", "angle_beta", "angle_gamma",
)
#: 逆格子計量テンソル項 `<pId>::A0..A5`。GSAS が格子を精密化するときの**実際の変数名**。
_CELL_A_TERMS = tuple(f"A{i}" for i in range(6))


def _cell_was_refined(ph) -> bool:
    """この相の格子が**最後に受理された精密化で実際に変数だったか**を Covariance から判定する。

    **典拠**: GSAS は格子を逆格子計量テンソル項 ``<pId>::A0..A5`` として精密化し、その名前は
    ``Covariance/data/varyList`` に載る。esd を作る `G2lat.getCellEsd` 自身が
    ``getVCov(RMnames, varyList, covMatrix)`` を引く — つまり **varyList に無い A 項の分散は 0** に
    なる。よって「varyList に A 項があるか」は「GSAS が esd を計算し得たか」と**厳密に同値**であり、
    `_cell_esd_map` の 0.0 が「精密化して 0」なのか「精密化していない」なのかを分ける authoritative
    な情報源である。

    **エンジン側の記録 (`refine_cell` / `auto_frozen`) を使わない理由**: 段階が revert されると
    gpx はセル解放前のスナップショットへ戻る (= 報告されるセルは入力 CIF 値のまま) が、
    エンジン側の「解放しようとした」という記録は残る。varyList は**報告するセルを実際に作った
    精密化**を指すため、revert を自動的に正しく扱う。

    判定不能 (Covariance 無し・構造差・未精密化) は **False** (= esd を主張しない) に倒す。
    捏造を防ぐのが目的なので、疑わしきは「無い」側が安全である。
    """
    try:
        cov = ph.proj["Covariance"]["data"]
        vary = {str(v) for v in (cov.get("varyList") or ())}
        pfx = f"{ph.id}::"
    except Exception:  # noqa: BLE001 — 共分散/構造差は「精密化していない」に縮退
        return False
    return any(f"{pfx}{term}" in vary for term in _CELL_A_TERMS)


def _phase_n_params_map(gpx, g2phases) -> dict[str, int]:
    """相名 → 最後に受理された精密化で変数だった、その相の変数の数 (相分率を除く; #262)。

    GSAS の変数名は ``<相 id>:<ヒストグラム id>:<名前>`` で、相 id が空でないものがその相に属する。
    共分散が無ければ空 (0 と答えない)。
    """
    try:
        vary = [str(v) for v in gpx.data["Covariance"]["data"]["varyList"]]
        ids = {str(ph.id): ph.name for ph in g2phases}
    except Exception:  # noqa: BLE001 — 共分散/構造差は「数えられなかった」に縮退
        return {}
    out = {name: 0 for name in ids.values()}
    for v in vary:
        parts = v.split(":")
        if parts[0] in ids and parts[-1] != "Scale":
            out[ids[parts[0]]] += 1
    for pid, n in _constrained_free_counts(gpx, vary).items():
        if pid in ids:
            out[ids[pid]] += n
    return out


def _phase_n_clamped_map(gpx, g2phases, stopped: "Iterable[str]") -> dict[str, int]:
    """相名 → 上下限で止まって varyList から外れた、その相の変数の数 (`_phase_n_params_map` の残り)。

    :param stopped: 自分が境界に当たった変数だけ (拘束で一緒に止まった相手は独立な変数ではないので渡さない)

    最後の精密化で解放フラグが立っていたもの (``varyListStart``; 凍結を除く前の並び) だけを数える。後の段が
    フラグごと下ろした変数は、止まっていなくても `_phase_n_params_map` に入らないので、同じ扱いにする。
    """
    try:
        released = {str(v) for v in gpx.data["Covariance"]["data"]["varyListStart"]}
    except Exception:  # noqa: BLE001 — 共分散が無ければ相ごとの数も空で、罰の計算に使われない
        return {}
    owners = [v.split(":")[0] for v in released.intersection(stopped) if not v.endswith(":Scale")]
    return {ph.name: owners.count(str(ph.id)) for ph in g2phases}


def _constrained_free_counts(gpx, vary: "Sequence[str]") -> dict[str, int]:
    """相 id → 線形拘束 (占有率の和など) の中に残っている自由な変数の数。

    GSAS は線形拘束 (``add_EqnConstr``) に入った変数を varyList から消し、相 id の無い
    ``::constrN`` に置き換える (実測: Ca/Sr の混合占有で ``0::Afrac:0/1`` → ``::constr0``)。
    1 つの相に閉じた拘束について「実際に解放された変数 − 拘束の本数」をその相に戻す。相を跨ぐ
    拘束 (相分率の和=1) はどの相にも数えない。等値の拘束は先頭の変数が残るので対象外。
    """
    try:
        start = {str(v) for v in gpx.data["Covariance"]["data"]["varyListStart"]} - set(vary)
        constraints = [
            [str(term[1].varname()) for term in entry[:-3]]
            for entries in gpx.data["Constraints"]["data"].values() if isinstance(entries, list)
            for entry in entries if entry[-1] == "c"
        ]
    except Exception:  # noqa: BLE001 — 拘束なし/構造差は「戻す変数なし」
        return {}
    members: dict[str, set[str]] = {}
    n_equations: dict[str, int] = {}
    for names in constraints:
        owners = {name.split(":")[0] for name in names}
        released = start.intersection(names)
        if len(owners) != 1 or not released:
            continue
        (pid,) = owners
        members.setdefault(pid, set()).update(released)
        n_equations[pid] = n_equations.get(pid, 0) + 1
    total = sum(v.startswith("::constr") for v in vary)
    return {
        pid: min(max(len(names) - n_equations[pid], 0), total) for pid, names in members.items()
    }


def _cell_esd_map(g2phases) -> dict[str, CellEsd]:
    """相名→格子の標準不確かさ (a,b,c,α,β,γ) を GSAS-II の共分散から抽出する。

    出典 `G2Phase.get_cell_and_esd()` → (cellDict, esdDict)。両者は length_a/b/c・angle_alpha/beta/
    gamma・volume をキーに持つが、``refined_cells`` は**体積を含まない 6 要素**なので同一レイアウトへ
    揃える (体積 esd は落とす)。

    **0.0 を捏造しない** (レビュー第5巡 HIGH): `get_cell_and_esd()` は**凍結した格子でも例外を出さず
    全 0.0 を返す**ため、素通しすると「精密化して 0 に決まった」と読める値が出版経路へ流れる
    (実測: 論文用 CSV の `mono_a_esd=0.0` 192/192 フレーム・`cubic` 34/211 = `auto_freeze_minor_cells`
    が凍結した分)。よって `_cell_was_refined` で解放の有無を分け、**③ が 3 状態を区別できる**表現にする:

    | 状態 | 表現 |
    |---|---|
    | 解放して精密化した項 | ``>0.0`` (共分散由来の su) |
    | 解放したセルの**対称拘束項** | ``0.0`` — mono の α/γ は厳密に 90°。**真の陳述なので残す** |
    | 格子を解放していない相 | ``None`` × 6 (手動 `refine_cell=False` / `auto_freeze_minor_cells` / |
    |  | セル段が revert された / そもそも未精密化)。このデータからは決まっていない |
    | 抽出できなかった相 | **キーごと欠落** (`get_cell_and_esd()` が例外) |

    非有限 (NaN/inf) も ``None`` にする — 「値が無い」であって「厳密に 0」ではない。
    抽出不能な相はキーごと落とし、**例外は送出しない** (バックエンド失敗は結果へ縮退する不変条件)。
    """
    out: dict[str, CellEsd] = {}
    for ph in g2phases:
        try:
            _cell, esd = ph.get_cell_and_esd()
            if not _cell_was_refined(ph):
                out[ph.name] = (None, None, None, None, None, None)
                continue
            values = tuple(finite_or_none(esd[key]) for key in _CELL_ESD_KEYS)
            out[ph.name] = values  # type: ignore[assignment]
        except Exception:  # noqa: BLE001 — 共分散欠落/キー欠落は当該相をスキップし継続
            continue
    return out


def _with_held_occupancy_esd(
    maps: AtomMaps, g2phases, held: "Mapping[str, float]"
) -> AtomMaps:
    """境界で止まった占有率に、止める前の esd を戻す (`_ClampLog.held_occupancy_esd`)。"""
    if not held:
        return maps
    out = {phase: dict(per_label) for phase, per_label in maps.occupancy_esd.items()}
    for ph in g2phases:
        per_label = out.get(ph.name)
        if per_label is None:
            continue
        labels = [atom_row(row, ph.data["General"]["AtomPtrs"]).label for row in ph.data["Atoms"]]
        for i, label in enumerate(labels):
            if per_label.get(label) is None and f"{ph.id}::Afrac:{i}" in held:
                per_label[label] = held[f"{ph.id}::Afrac:{i}"]
    return _dc_replace(maps, occupancy_esd=out)


def _cell_esd_from_covariance(ph) -> CellEsd:
    """保存した格子と最終の共分散から格子の esd を出す (varyList に無い A 項は分散 0)。

    格子を 1 項も精密化していない、または計算できなければ ``None`` × 6 (esd を主張しない)。
    """
    if not _cell_was_refined(ph):
        return (None,) * 6
    try:
        from GSASII import GSASIIlattice as G2lat

        cell = ph.get_cell()
        terms = list(G2lat.cell2A([float(cell[key]) for key in _CELL_ESD_KEYS]))
        esd = G2lat.getCellEsd(
            f"{ph.id}::", ph.data["General"]["SGData"], terms, ph.proj["Covariance"]["data"]
        )
        return tuple(finite_or_none(v) for v in esd[:6])  # type: ignore[return-value]
    except Exception:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
        return (None,) * 6


#: ラウエ類 (GSAS の ``SGLaue``) → 対称性で等しい軸長の組。`GSASIIlattice.getCellEsd` と同じ分け方。
_EQUAL_LENGTHS: dict[str, tuple[int, ...]] = {
    **dict.fromkeys(("m3", "m3m", "3R", "3mR"), (0, 1, 2)),
    **dict.fromkeys(("3", "3m1", "31m", "6/m", "6/mmm", "4/m", "4/mmm"), (0, 1)),
}


def _held_lengths(ph, names: "Iterable[str]") -> set[int]:
    """``names`` の変数が止まっているとき動かない軸長 (0=a, 1=b, 2=c)。対称性で等しい軸を含む。"""
    names = set(names)
    held = {i for i in range(3) if f"{ph.id}::A{i}" in names}
    equal = _EQUAL_LENGTHS.get(ph.data["General"]["SGData"]["SGLaue"], ())
    return held | set(equal) if held & set(equal) else held


def _mark_clamped_lengths(
    g2phases, cell_esd: "Mapping[str, CellEsd]", clamped: "set[str]"
) -> "tuple[dict[str, CellEsd], set[str]]":
    """箱で止まった格子の軸長の esd を ``None`` にし、その軸の A 項を返す。

    止まった A 項は回し直しの varyList に無いので GSAS は esd 0.0 を返す。そのままだと
    「対称性で厳密に決まる」(`_cell_esd_map` の表) と読める。軸長が対称性で決まることは無いので、
    箱に当たった相の 0.0 の軸長はすべて「境界値で止まった」である (立方晶の b・c のように、
    止まった a に等しいだけの軸も含む)。角度の 0.0 は本当に対称拘束なので触らない。
    単斜・三斜・菱面体の軸設定では、止まった軸の esd が角度の項から正の値で出る。境界で決まった軸長の
    不確かさではないので、これも ``None`` にする (`_held_lengths`)。

    さらに GSAS の `get_cell_and_esd` は、A 項が 1 つでも varyList に無いと**全軸を 0.0 にする**
    (KeyError の握り潰し)。精密化した残りの軸 (六方晶の c・単斜晶の β) の esd まで消えるので、
    ここでは共分散から計算し直す (`_cell_esd_from_covariance`)。
    """
    out = dict(cell_esd)
    terms: set[str] = set()
    for ph in g2phases:
        held = _held_lengths(ph, clamped) if ph.name in out else set()
        if not held:
            continue
        esd = _cell_esd_from_covariance(ph)
        stopped = [i for i in range(3) if i in held or not esd[i]]
        out[ph.name] = tuple(None if i in stopped else v for i, v in enumerate(esd))  # type: ignore[assignment]
        terms |= {f"{ph.id}::A{i}" for i in stopped}
    return out, terms


def _weight_fraction_maps(g2phases, g2hists) -> tuple[dict[str, float], dict[str, float | None]]:
    """相名→(重量分率, その esd) を GSAS-II 自身の質量分率計算から抽出する。

    出典 `G2PwdrData.ComputeMassFracs()` → `GSASIIstrMath.calcMassFracs(varyList, covMatrix,
    Phases, hist, hId)`。正準式は ``wtSum = Σ mass[p]*Scale[p]``・``WgtFrac[j] =
    mass[j]*Scale[j]/wtSum`` で、esd は Jacobian と共分散行列から伝播される。

    **`phase_fractions` (Scale の和=1 正規化) との違い**: Scale は単位胞の散乱能に対する係数であり、
    単位胞質量が相間で異なると重量分率と大きく乖離する。さらに mass は精密化された占有率に依存して
    フレーム毎に変わるため、静的 CIF 質量からの後付け換算では正しくない → GSAS に毎回計算させる。

    先頭ヒストグラム基準 (`phase_fractions` と同じ規約)。単相は calcMassFracs が空を返す仕様
    (``len(valDict)==1`` で早期 return) なので、自明な ({name: 1.0}, {name: 0.0}) を返す。
    共分散が無い/取得不能なら空 dict へ縮退し**例外は送出しない**。

    **esd の 3 状態を区別する** (レビュー第6巡 HIGH; R5 の cell_esd と同型): 分率精密化 (相 Scale) が
    最終共分散に残った相は ``>0.0`` (calcMassFracs の伝播 su)、単相は自明な ``{name: 0.0}`` (真の
    陳述; 早期 return)、**多相で su==0.0 は「決まっていない」**ので ``None`` に倒す
    (`_weight_esd_or_none`)。旧実装は `_finite_or_zero` で全段 revert フレームの su を ``0.0`` として
    出版経路へ流していた (実測 fr213/fr224 が直前フレームと分率一致・su=0.0 = 無限精度の捏造)。

    **値側も洗浄しない (Issue #107 事象2)**: 分率の値 (pair[0]) が非有限なら捏造 0.0 に丸めず、
    正規化 wtSum を共有する組全体を「出版値なし」({}, {}) へ縮退する (ComputeMassFracs 例外
    経路と同じ縮退)。空 dict は消費側 (insitu/model.py) が「未計算」として扱う既存契約。
    """
    if not g2phases or not g2hists:
        return {}, {}
    if len(g2phases) == 1:
        return {g2phases[0].name: 1.0}, {g2phases[0].name: 0.0}
    try:
        vals = g2hists[0].ComputeMassFracs()
    except Exception:  # noqa: BLE001 — 共分散なし (未収束/未精密化) 等は空へ縮退
        return {}, {}
    fracs: dict[str, float] = {}
    esds: dict[str, float | None] = {}
    for name, pair in dict(vals).items():
        value = pair[0]
        # 【値側の洗浄禁止 (Issue #107 事象2)】: 非有限の値を `_finite_or_zero` で捏造 0.0 に
        #   して出版経路へ流さない (esd 側 R6 と同じ「計算された 0 と計算されなかったを区別」
        #   規律)。重量分率は正規化 wtSum を全相で共有するため、1 つでも非有限なら組全体が
        #   信頼できない → ComputeMassFracs 例外と同じ「出版値なし」({}, {}) へ縮退する。
        try:
            fvalue = float(value)
        except (TypeError, ValueError):
            return {}, {}
        if not math.isfinite(fvalue):
            return {}, {}
        fracs[str(name)] = fvalue
        esds[str(name)] = _weight_esd_or_none(pair[1])
    return fracs, esds


def _microstructure_maps(g2phases, g2hists):
    """相×ヒストグラムの結晶子サイズ / 微小歪み (+ esd) を抽出する。

    **収束の判定対象は「構造 + 歪」**である (プロファイルの Caglioti は装置側の nuisance で、
    構造と歪が一致していれば最良フィットを選べば足りる)。しかし size/mustrain は HAP
    パラメータなので `hist_profile` (装置パラメータ) には入らず、これまで結果に載っていなかった
    = **歪の一致を確かめる術が無かった**。

    異方 (uniaxial/generalized) は代表成分 (先頭値) のみを載せる — 成分数が設定で変わるため
    そのまま比較すると「モデルが違う」ことと「値が違う」ことが混ざる。
    :returns: (size, mustrain, size_esd, mustrain_esd) — いずれも 相名→"hist{i}"→値
    """
    size: dict[str, dict[str, float]] = {}
    strain: dict[str, dict[str, float]] = {}
    size_esd: dict[str, dict[str, float | None]] = {}
    strain_esd: dict[str, dict[str, float | None]] = {}
    for ph in g2phases:
        try:
            esds = read_variable_esds(ph.proj)
        except Exception:  # noqa: BLE001 — 共分散なしは未精密化へ縮退
            esds = {}
        for hi, hist in enumerate(g2hists):
            try:
                hap = ph.getHAPvalues(hist)
            except Exception:  # noqa: BLE001 — HAP が無い組合せはスキップ
                continue
            key = f"hist{hi}"
            for name, values, esd_map, var in (
                ("Size", size, size_esd, "Size;i"),
                ("Mustrain", strain, strain_esd, "Mustrain;i"),
            ):
                try:
                    entry = hap[name]
                    # GSAS の HAP は [type, [値...], [refine flags...], ...] の形。
                    raw = entry[1][0] if isinstance(entry[1], (list, tuple)) else entry[1]
                    values.setdefault(ph.name, {})[key] = float(raw)
                except Exception:  # noqa: BLE001 — 形が違えばその項だけ落とす
                    continue
                esd_map.setdefault(ph.name, {})[key] = esds.get(
                    f"{ph.id}:{getattr(hist, 'id', hi)}:{var}"
                )
    return size, strain, size_esd, strain_esd


def _extract_phase_fractions(g2phases, g2hists) -> list[float]:
    """先頭ヒストグラムにおける各相の相分率 (HAP Scale) を返す (多相の和=1 検査用, M6)。

    抽出失敗の相は NaN を入れて**長さを相数に保つ** (欠落で continue すると len が縮み、
    check_validity の和=1 検査が黙って skip され偽 valid になるため)。NaN があれば和検査は fail する。
    """
    if not g2hists:
        return []
    hist = g2hists[0]
    fractions: list[float] = []
    for ph in g2phases:
        try:
            fractions.append(float(ph.getHAPvalues(hist)["Scale"][0]))
        except Exception:
            fractions.append(float("nan"))
    return fractions


def _set_initial_cell(ph, cell: tuple[float, ...]) -> None:
    """相の初期格子を絶対値 cell=(a,b,c[,α,β,γ]) に設定し体積を再計算する (ウォームスタート用)。

    add_phase 直後・精密化前に呼ぶ。逐次 (sequential) 精密化で直前フレームの精密化格子を次フレームの
    初期値として引き継ぐのに用いる。角度は与えられなければ現在値を保つ。``initial_cell_scale``
    (相対摂動) と排他: こちらは絶対セルを与える。
    """
    from GSASII import GSASIIlattice as G2lat

    cur = ph.data["General"]["Cell"]
    a, b, c = float(cell[0]), float(cell[1]), float(cell[2])
    alpha = float(cell[3]) if len(cell) > 3 else float(cur[4])
    beta = float(cell[4]) if len(cell) > 4 else float(cur[5])
    gamma = float(cell[5]) if len(cell) > 5 else float(cur[6])
    new = [a, b, c, alpha, beta, gamma]
    ph.data["General"]["Cell"][1:7] = new
    ph.data["General"]["Cell"][7] = G2lat.calc_V(G2lat.cell2A(new))


def _perturb_initial_cell(ph, scale: tuple[float, float, float]) -> None:
    """相の初期格子 a/b/c を scale 倍に摂動し体積を再計算する (マルチスタート用)。

    add_phase 直後・精密化前に呼ぶ。GSAS-II の Cell 配列 [refine, a, b, c, α, β, γ, V] の
    長さ 3 成分を掛け、体積を cell2A→calc_V で整合させる (get_cell に反映される)。
    """
    from GSASII import GSASIIlattice as G2lat

    cell = ph.data["General"]["Cell"]
    a, b, c = float(cell[1]) * scale[0], float(cell[2]) * scale[1], float(cell[3]) * scale[2]
    new = [a, b, c, float(cell[4]), float(cell[5]), float(cell[6])]
    ph.data["General"]["Cell"][1:7] = new
    ph.data["General"]["Cell"][7] = G2lat.calc_V(G2lat.cell2A(new))


def _apply_initial_cell_scale(
    g2phases,
    phases: Sequence[PhaseSpec],
    scales: Mapping[str, tuple[float, float, float]],
    perturb: "Callable[[object, tuple[float, float, float]], None] | None" = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """初期格子摂動 (マルチスタート) を**格子を精密化する相だけ**に掛ける。

    ``PhaseSpec.refine_cell=False`` (Issue #47 の副相格子固定・`resolution` の認証値固定) の相は
    cell 段で Cell フラグが立たない (`_should_refine_cell`) ので、摂動した格子が**そのまま
    最終格子**になる — 開始点ごとに違う倍率で固定され、収束確認は副相の格子差を偽のベイスン
    分岐として報告し、その相のフィットも摂動値で劣化する。だから摂動しない。

    ⚠ `auto_freeze_minor_cells` (分率連動の自動凍結) は cell 段の時点の分率で決まるので、
    ここでは判定できない (その相は従来どおり摂動される)。

    :param perturb: 1 相に倍率を掛ける関数 (既定 `_perturb_initial_cell`; テスト注入用のシーム)
    :returns: ``(摂動した相名, 倍率を頼まれたが格子凍結で飛ばした相名)`` (どちらも g2phases の順)。
        飛ばした側は ledger の監査記録に載せる — 規則をここ 1 箇所に置くため呼び出し側で
        数え直さない
    """
    perturb = perturb if perturb is not None else _perturb_initial_cell
    frozen = {p.phase_name for p in phases if not p.refine_cell}
    applied: list[str] = []
    skipped: list[str] = []
    for ph in g2phases:
        scale = scales.get(ph.name)
        if scale is None:
            continue
        if ph.name in frozen:
            skipped.append(ph.name)
            continue
        perturb(ph, scale)
        applied.append(ph.name)
    return tuple(applied), tuple(skipped)


def _apply_initial_fractions(g2phases, g2hists, fractions: Mapping[str, float]) -> None:
    """相分率 (HAP Scale) を initial_fractions で初期化する (逐次精密化ウォームスタート用, Issue #82)。

    実測動機: `run_sequential_rietveld` の warm_start は格子のみを引き継ぎ、相分率は毎フレーム既定
    HAP Scale (単相 1.0/多相は add_phase 既定の等分) から再出発するため、転移ドーム域で分率精密化が
    局所的に動かず既定値に張り付くフレームが生じる (実測 2 相 cubic+tetragonal 系列: f112 0.48, f116
    0.55, f120 0.60, **f124 0.50, f128 0.50** (未着手の seed 値そのまま), f132 0.59 — 分率 warm-start
    ありの系列は同域で ≈0.69 まで滑らかに追従した)。

    add_phase 直後・精密化前に `initial_cells` と対称の位置で呼ぶ。値は**相対値**で良い — GSAS の
    相分率和=1 制約 (`_setup_constraints` の `phase_fraction_sum`, 多相のみ登録) が精密化開始時に
    正規化する。既存の refine フラグ (解放/固定) は変更せず値のみ差し替える。

    :param g2phases: 相追加済みの G2Phase 列
    :param g2hists: 精密化対象ヒストグラム列 (Scale は HAP = 相×ヒストグラムの組ごとに持つ)
    :param fractions: 相名→相対分率。未知の相名は無視する

    fail-open (Issue #82 要件): fractions が空、または全値が非有限/ゼロなら何もしない。誤って
    全相を 0 分率に固定してしまう事故 (精密化が動けなくなる) を避けるための安全側フォールバック。
    """
    if not fractions or not g2hists:
        return
    finite_vals = [v for v in fractions.values() if math.isfinite(v)]
    if not finite_vals or not any(v != 0.0 for v in finite_vals):
        return
    for ph in g2phases:
        frac = fractions.get(ph.name)
        if frac is None or not math.isfinite(frac):
            continue
        for hist in g2hists:
            try:
                cur = ph.getHAPvalues(hist)["Scale"]
                refine_flag = cur[1]
            except (KeyError, IndexError, TypeError):
                refine_flag = True
            ph.setHAPvalues({"Scale": [float(frac), refine_flag]}, targethistlist=[hist])


def _save_gpx_artifact(
    gpx,
    src_path: str,
    plan: ArtifactPlan,
    *,
    histograms: Sequence[HistogramSpec],
    phases: Sequence[PhaseSpec],
    rwp: float,
    gof: float,
    ledger: Ledger,
    context: "GpxContext | None",
) -> str:
    """計画した保存先へ最終 gpx を複製し、索引 (manifest) と ledger に残す。

    :returns: 保存したパス。**保存しない/既定保存に失敗したときは ""**

    既定保存の失敗は ``OSError`` に限らない (``G2Project.save()`` はシリアライズ失敗で
    ``TypeError`` 等も投げる) ため広く捕まえる。

    【既定保存の失敗で精密化結果を捨てない】: 既定保存は便宜であって結果ではない。ディスクが
    一杯・権限が無いといった理由で 8 段階回した精密化を丸ごと失うのは受け入れられない。一方、
    黙って無かったことにもしないので ledger に ``m7_gpx_error`` を残す。
    **明示 ``keep_gpx`` は別扱いで例外をそのまま投げる** (``plan.run_dir`` が空 = 呼び出し側が
    置き場所を指定した経路)。頼まれた保存が失敗したことを握り潰すと、呼び出し側は空の
    ``gpx_path`` を「保存しない設定」と区別できない。
    """
    if not plan.path:
        if plan.fallback_reason:
            # 保存を計画できなかった (書けなくなった) — 「保存しない設定」と区別できるよう残す。
            ledger.append("m7_gpx_error", {"path": "", "error": plan.fallback_reason[:200]})
        return ""
    explicit = not plan.run_dir
    try:
        gpx.save()
        shutil.copyfile(src_path, plan.path)
    except Exception as exc:  # noqa: BLE001 — 下記の理由で**あえて広く捕まえる**
        # 【OSError だけでは足りない】: `G2Project.save()` は gpx をシリアライズするので、
        #   ディスク由来でない失敗 (pickle 不能なオブジェクト → TypeError 等) を投げうる。
        #   保存は便宜であって結果ではないのに、そこで例外を通すと**全段回し終えた精密化が
        #   丸ごと失われる** (バックエンドの失敗は結果へ縮退させるという不変条件と同じ規律)。
        #   明示 keep_gpx だけは従来どおり送出する (頼まれた保存の失敗を握り潰さない)。
        if explicit:
            raise
        ledger.append(
            "m7_gpx_error",
            {"path": plan.path, "error": f"{type(exc).__name__}: {exc}"[:200]},
        )
        return ""
    if plan.fallback_reason:
        # データ隣接に書けず退避した — 黙って別の場所に置かない (探せなくなる)。
        ledger.append("m7_gpx_fallback", {"run_dir": plan.run_dir, "reason": plan.fallback_reason})
    if plan.run_dir:
        # 明示 keep_gpx は呼び出し側の取り決めなので索引を作らない (run_dir が空)。
        _record_artifact(
            plan.run_dir,
            ManifestEntry(
                path=plan.path,
                role=context.role if context is not None else "single",
                label=context.label if context is not None else "",
                index=context.index if context is not None else None,
                data_paths=tuple(h.data_path for h in histograms),
                phases=tuple(p.phase_name for p in phases),
                rwp=rwp,
                gof=gof,
                backend="gsasii",
            ),
        )
    ledger.append(
        "m7_gpx_saved",
        {"path": plan.path, "run_dir": plan.run_dir, "rwp": finite_or_none(rwp)},
    )
    return plan.path


def check_gsas_supported(histograms: Sequence[HistogramSpec], phases: Sequence[PhaseSpec]) -> None:
    """GSAS 経路が実装していない指定 (系列で固定する量, #249 受け入れ条件 3) を**GSAS を叩く前に**拒否する。

    背景ピーク・固定ゼロ点・固定の選択配向・固定の結晶子サイズは TOPAS 経路だけが実装している。
    黙って捨てると、固定したつもりの量が段で動く・背景ピークが無いまま完走する、が Rwp にも
    note にも現れない。該当を 1 度に全部名指す。

    :raises UnsupportedHistogramSpecError: ヒストグラムの指定 (背景ピーク・固定ゼロ点)
    :raises InvalidPhaseSpecError: 相の指定 (固定の選択配向・固定の結晶子サイズ)
    """
    from ..errors import InvalidPhaseSpecError, UnsupportedHistogramSpecError

    hint = "backend='topas' で回すか、指定を外してください"
    layered = [i for i, hist in enumerate(histograms) if hist.cell_layers is not None]
    if layered:
        # 【GSAS-II に相ごとの試料変位が無い】: 層補正の核 (層の位置で相ごとに違う 2θ のずれ) を
        #   表現できない。黙って捨てると相ごとのずれが格子へ流れる (設計 topas-cell-layer-corrections §4.3)。
        raise UnsupportedHistogramSpecError(
            f"GSAS-II 経路は電池セルの層補正 (cell_layers; ヒストグラム {layered}) を実装していません — "
            f"GSAS-II には相ごとの試料変位がありません。{hint}"
        )
    used = [
        f"ヒストグラム {i}: {name}"
        for i, hist in enumerate(histograms)
        for name, given in (("background_peaks", bool(hist.background_peaks)),
                            ("fixed_zero_deg", hist.fixed_zero_deg is not None))
        if given
    ]
    if used:
        raise UnsupportedHistogramSpecError(
            "GSAS-II 経路は系列で固定する量を実装していません (TOPAS 経路だけ) — "
            + " / ".join(used) + f"。{hint}"
        )
    used = [
        f"相 {phase.phase_name!r}: {name}"
        for phase in phases
        for name, value in (("fixed_preferred_orientation", phase.fixed_preferred_orientation),
                            ("fixed_crystallite_size_nm", phase.fixed_crystallite_size_nm))
        if value is not None
    ]
    if used:
        raise InvalidPhaseSpecError(
            "GSAS-II 経路は系列で固定する量を実装していません (TOPAS 経路だけ) — "
            + " / ".join(used) + f"。{hint}"
        )


@with_blas_threads
def run_auto_rietveld(
    histograms: Sequence[HistogramSpec],
    phases: Sequence[PhaseSpec],
    *,
    recipe: Sequence[RefinementStage] | None = None,
    reference_cells: dict[str, tuple[float, ...]] | None = None,
    ledger: Ledger | None = None,
    max_cyc: int = 12,
    worsen_eps: float = 1e-6,
    keep_gpx: str | None = None,
    gpx_dir: str | None = None,
    save_gpx: bool = True,
    gpx_context: "GpxContext | None" = None,
    initial_cell_scale: dict[str, tuple[float, float, float]] | None = None,
    initial_cells: dict[str, tuple[float, ...]] | None = None,
    initial_fractions: Mapping[str, float] | None = None,
    bond_restraints: dict[str, Sequence[Mapping[str, object]]] | None = None,
    auto_freeze_minor_cells: float | None = None,
    initial_occupancies: Mapping[str, Mapping[str, float]] | None = None,
    initial_coord_jitter: Mapping[str, float] | None = None,
    jitter_seed: int = 0,
    chem_comp_restraints: Mapping[str, Sequence[Mapping[str, object]]] | None = None,
    content_constraint: Mapping[str, float] | None = None,
    check_occupancy_uiso: bool = False,
    stability: StabilityOptions | None = None,
    export_cif_dir: str | None = None,
    blas_threads: int | None = None,
) -> AutoRietveldResult:
    """実構造 Rietveld を段階解放で自動実行する (単相/単一ヒストグラムから対応)。

    :param histograms: 観測ヒストグラム仕様
    :param phases: 相仕様 (実 CIF/EXP)
    :param recipe: 段階解放レシピ (None なら build_recipe で生成)
    :param reference_cells: 妥当性判定の参照格子 (None なら初期格子を採用)
    :param ledger: 遷移を追記する Ledger (None なら内部生成)
    :param max_cyc: 各段階の最大精密化サイクル
    :param worsen_eps: Rwp 悪化とみなす閾値
    :param keep_gpx: 最終 .gpx を**このパスへ**保存する明示指定 (最優先)。None なら既定の
        置き場所 (下記) に保存する。⚠ **「None なら破棄」ではなくなった** (2026-08-20 規定変更)。
        **``save_gpx=False`` / ``TSUMUGIN_GPX_DIR=none`` にも勝つ** — opt-out が止めるのは
        既定保存だけで、名指しされた保存は止めない (順位の正本は `gpxstore.plan_output`)
    :param gpx_dir: 既定の置き場所の**根**を上書きする (env ``TSUMUGIN_GPX_DIR`` より強い)。
        None なら ``TSUMUGIN_GPX_DIR`` → 観測データ隣接 ``<data_dir>/tsumugin_gpx/`` の順で決まり、
        その下に ``run-<日時>/`` を作る。ambient 文脈 (`gpxstore.gpx_context`) がある系列解析では
        系列全体で 1 つの run ディレクトリを共有し、フレーム/トライアルごとに 1 ファイル残る
    :param gpx_context: 成果物の**名前と run ディレクトリ**を明示指定する文脈
        (`gpxstore.GpxContext`)。通常は ambient (`gpxstore.gpx_context`) が運ぶので指定不要 —
        **別プロセスへ渡る経路 (マルチスタートの並列実行) は ambient が届かない**ため、
        そこだけ明示的に渡す (frozen dataclass なので pickle 可能)。明示指定が ambient に優先。
    :param save_gpx: **規定は True = 保存する**。False で**既定保存**を完全に無効化する opt-out
        (ディスクを使わせたくないとき。``TSUMUGIN_GPX_DIR=none`` でも同じ)。⚠ 明示
        ``keep_gpx`` は止めない (併用すると ``keep_gpx`` のパスにだけ残る)。
        保存しなかった精密化は検算できない — 無言失敗 (段が no-op) の追跡も、MEM
        (`mem_density`/`mem_rietveld_iterate`) も、精密化済み gpx そのものを要求する
    :param bond_restraints: 相名→結合距離ソフト拘束の列 (GSAS-II Bond restraint)。各拘束は
        ``{"origin": (ラベル…), "target": (ラベル…), "distance": Å, "esd": Å, "factor": 探索係数,
        "weight": wtFactor}`` の dict (origin/target/distance 必須, 他は既定 esd0.02/factor1.5/weight1000)。
        **初期座標が理想幾何のうちに**登録し、精密化中に O–H/D 結合長が理想値から外れる罰を与える
        (無秩序水の軽原子座標の漂流を防ぐ; 配向は自由)。weight は**相単位** (最後の spec 値が相全体に適用)。
        既定 None (拘束なし)。⚠ D/H の等値/占有率和など**対称・等値制約と併用すると GSAS scriptable が
        拘束勾配を制約変数へ伝播せず無効**になる (実測)。硬拘束が要るなら `PhaseSpec.frozen_coord_labels`。
    :param initial_cell_scale: 相名→(fa,fb,fc) の初期格子摂動倍率 (マルチスタート用, None で無摂動)。
        **参照格子は摂動前の初期値を採用**する (妥当性判定を摂動でずらさないため)。
        ``refine_cell=False`` の相には掛けない (精密化しない格子の摂動は最終格子に残るだけ)。
        座標の摂動 ``initial_coord_jitter`` (相名→Å, 種 ``jitter_seed``) も同じ規則で、
        ``frozen_coord_labels`` の原子と対称固定の軸は動かさない (`_apply_coord_jitter`)。
    :param initial_cells: 相名→(a,b,c[,α,β,γ]) の絶対初期格子 (逐次精密化のウォームスタート用,
        None で CIF 既定)。直前フレームの精密化格子を次フレームの初期値に引き継ぐのに用いる。
        ``initial_cell_scale`` と併用時は本絶対セルを先に適用し、その上に摂動倍率を掛ける。
    :param initial_fractions: 相名→相対相分率 (逐次精密化の分率ウォームスタート用, Issue #82,
        None で GSAS 既定 HAP Scale)。直前フレームの精密化相分率を次フレームの HAP Scale 初期値に
        引き継ぐ。相分率和=1 制約 (多相のみ) が精密化開始時に正規化するため絶対値である必要はない。
        未知の相名は無視、全値が非有限/ゼロなら fail-open でシーディングを丸ごとスキップする。
    :param auto_freeze_minor_cells: 分率連動の自動セル凍結閾値 (opt-in, Issue #80: #47/#50 の
        自動化)。⚠ **basis は `phase_fractions` (= HAP Scale の Σ=1 正規化値) であり
        `phase_weight_fractions` (wt%) ではない** — 実測 K₂Mn[Fe(CN)₆] で ``Scale {cubic .75,
        tetra .25}`` = ``wt% {cubic .865, tetra .135}`` なので **0.2 は Scale では tetra を解放し
        wt% では凍結する** (`_should_refine_cell` 参照)。出版値は wt% なので wt% の直感で数字を
        決めると静かに外れる。None (既定) なら従来動作 (非回帰): "cell" 段は ``PhaseSpec.refine_cell`` の
        明示指定のみに従う。float (例 0.2) を与えると、"cell" 段の適用時点で live な
        ``g2phases``/``g2hists`` から ``_phase_fraction_map`` により取得した現在の相分率が
        閾値未満の相は、その段階の Cell 解放をスキップする (計量が近い相同士の相関で少数相
        セルを解放すると発散する実測知見, Issue #80 背景)。**手動が自動に勝つ**:
        ``PhaseSpec.refine_cell=False`` は本閾値の値に関わらず常に凍結を維持する。単相は
        分率 1.0 のため凍結されない。分率が取得できない場合は fail open (凍結しない) — 全相を
        誤って凍結する事故を避ける。自動凍結された相名は各段の ledger エントリ
        (``m7_stage`` の ``auto_frozen_cells``) に記録され、挙動が監査可能になる。
    :param initial_occupancies: 相名→{原子ラベル→占有率} の初期値シーダー (FR-318)。値のみ差し替え、
        精密化フラグは触らない — 占有率グループ非宣言の原子は seed 値のまま**固定**される (fix モード)。
        範囲外 ([0,1] 超) は GSAS import 前に ValueError (物理的に不可能な要求は大声で失敗)。
        非有限/未知ラベルは fail-open で無視。既定 None。
    :param chem_comp_restraints: 相名→組成 (ChemComp) ソフト拘束の列 (FR-318 soft モード)。各 spec は
        ``{"labels": [...], "total": セルあたり原子数目標, "esd": 目標 esd, "factors": 係数,
        "weight": 相単位 wtFactor}``。**total はセルあたり** (式単位量 x は呼び出し側で x×Z に換算)。
        GSAS 本体の ChemComp penalty を Restraints ツリー直接注入で使う。既定 None。
    :param content_constraint: 相名→係数 cᵢ の相間線形 Scale 拘束 ``Σ cᵢ·Scaleᵢ = 0``
        (FR-318 lock_fractions)。総アルカリ量拘束は cᵢ = Zᵢ·(xᵢ − x_total)。⚠ 2 相では相分率が
        完全決定され XRD は分率に寄与しなくなる。実行可能性/縮退ゲートは呼び出し側の責務
        (`operando.coulometry.feasibility`)。既定 None。
    :param stability: 安定性最優先の**診断ゲート + 箱拘束** (stable-auto-rietveld)。収束判定
        (REQ-SAR-101) / no-op 段の検出 (102) / 弱い変数の観測・報告・凍結 (103) / 高相関の記録 (104) と、
        装置・幾何パラメータの箱拘束 (201) / 境界到達の報告 (202) / restraint の有効化 (203) を
        opt-in で有効化する。**既定 None は現行と完全に同一の挙動** (共分散も Controls も
        1 度も触らず、``Refine`` の呼び出しも現行のまま)。詳細は `StabilityOptions`。
        ⚠ **箱拘束は装置・幾何だけ** — 占有率/Uiso/座標には張らない (P-SAR-1)。
    :returns: AutoRietveldResult
    :param export_cif_dir: 精密化**後**の構造を相ごとに CIF で書き出すディレクトリ (fit-then-judge
        P1a; 結晶化学検査の入力)。既存ファイルは上書きせず連番を付ける。書き出しの失敗はフィットを
        落とさず ledger ``m7_cif_export_error`` に残す。書いたパスは結果の ``exported_cifs``。
        ⚠ 拘束で従属させたパラメータ (等値の組の従属側など) の esd は保証しない — 最終段が
        revert されると GSAS の制約写像が巻き戻した試行のまま残り得る (未検証)。構造の検査には
        使えるが、esd を出版に使う前に確かめること。既定 None (書き出さない)。
    :param blas_threads: BLAS のスレッド数をこの数に固定して精密化する (fit-then-judge P1-1B, NFR-102 —
        悪条件の最小二乗は総和順序で結果が揺れる)。⚠ **プロセス全体に効く** (同じプロセスで並行に走る
        精密化も制限を受ける)。実際のスレッド数を ledger ``m7_blas_threads`` に残す。既定 None (触らない)。
    :raises InvalidPhaseSpecError: 相の指定が相に無い原子ラベル・相の中で 2 原子以上を指すラベル・
        異なる 2 原子に満たない組を名指すとき (`model.check_phase_spec_labels`)。GSAS が相を読んで
        ラベルが分かった直後、**精密化の前に**送出する (② は error dict へ縮退する)
    """
    # 真偽値の閾値は 1.0 と比べられ多相の全相を凍結する — GSAS を叩く前に止める。
    check_freeze_threshold(auto_freeze_minor_cells)
    check_gsas_supported(histograms, phases)
    # FR-318: 占有率シーダーの範囲検証は GSAS import 前に行う (物理的に不可能な要求は即時失敗)。
    if initial_occupancies:
        for _ph_name, _vals in initial_occupancies.items():
            for _lab, _v in _vals.items():
                if math.isfinite(float(_v)) and not (0.0 <= float(_v) <= 1.0 + 1e-9):
                    raise ValueError(
                        f"初期占有率が物理範囲 [0,1] を外れています: "
                        f"{_ph_name}/{_lab} = {_v}"
                    )
    if recipe is not None:
        stages = tuple(recipe)
        # 【REQ-SAR-301 を engine 入口でも強制する】: `validate_correlation_groups` は
        #   `recipe._finalize` からしか呼ばれておらず、**builder の不変条件にすぎなかった**。
        #   ``recipe=`` で手組みの段列を渡す経路 (② の `stages` spec / `insitu` の recipe 注入 /
        #   探索候補) は検証を丸ごと素通りしていた。相関群を割った段は **revert としてしか
        #   現れず、原因が群の分割であることは Rwp から読めない** (`CorrelationGroupViolation`
        #   の docstring) ので、GSAS を叩く前に大声で落とす。
        validate_correlation_groups(stages, histograms=histograms)
    else:
        stages = build_recipe(histograms, phases)
    refuse_polar_origin_with_ranked_coords(phases, stages)
    check_phase_scoped_flags(stages, phases)
    check_flag_false_values(stages)
    check_preferred_orientation_values(stages)
    refuse_topas_only_flag_values(stages)
    refused = [
        st.label for st in stages
        if "cell_displacement" in st.flags
        or (isinstance(st.flags.get("freeze_others"), (list, tuple))
            and "cell_displacement" in st.flags["freeze_others"])
    ]
    if refused:
        # 【GSAS は読まないフラグを黙って捨てる】: 電池セルの層の変位は TOPAS 経路だけ (cell_layers)。
        from ..errors import UnsupportedHistogramSpecError

        raise UnsupportedHistogramSpecError(
            f"段 {refused} の cell_displacement (電池セルの入射面の変位; 段フラグ・freeze_others の残す名前) は "
            "GSAS-II 経路に対応物がありません (GSAS は未知の名前を黙って無視します) "
            "(cell_layers は TOPAS 経路だけ)。backend='topas' を使うか、段から外してください"
        )
    # 検証は GSAS の解決より**前**に済ませる — 不正なレシピは GSAS が無い環境でも同じ
    # ``CorrelationGroupViolation`` で落ちるべきであり (入力の誤りは backend の有無と無関係)、
    # そうしないと本検証のテストが GSAS 導入環境でしか回らなくなる。
    g2sc = _g2sc()
    ledger = ledger if ledger is not None else Ledger()
    radiations = [h.radiation for h in histograms]
    if blas_threads is not None:
        # 制限は `with_blas_threads` が関数全体に張っている。ここでは実際の数を記録するだけ
        # (検出できなかった・数が違うときに「固定した」と黙って主張しない)。
        ledger.append("m7_blas_threads", blas_thread_report(blas_threads))

    with tempfile.TemporaryDirectory(prefix="tsumugin-m7-") as tmp:
        tmp_path = Path(tmp)
        gpx_path = tmp_path / "auto.gpx"
        gpx = g2sc.G2Project(newgpx=str(gpx_path))

        # --- ヒストグラム追加 ---
        g2hists = []
        for h in histograms:
            hist = gpx.add_powder_histogram(
                h.data_path, h.instrument_path, fmthint=_data_fmthint(h)
            )
            # 【宣言ジオメトリを正とする】: GSAS は Sample Parameters の Type を instprm から
            #   推定するため、Kα1 単色 instprm の反射光学系が Debye-Scherrer 扱いになり
            #   `Shift` 解放が例外 → cell 段ごと revert → 格子が一切精密化されない、という
            #   無言の失敗が起きる。他の Sample Parameters 書き込み (absorption 等) より先に置く。
            _apply_sample_geometry(hist, h.geometry)
            if h.two_theta_limits is not None:
                lo, hi = h.two_theta_limits
                hist.set_refinements({"Limits": [lo, hi]})
            if h.excluded_regions:
                # GSAS-II の Limits は [(orig_min,orig_max), [used_lo,used_hi], *excluded_pairs] で、
                # set_refinements に 'Exclude' キーは存在しない (実測で例外)。使用域確定後に
                # [lo, hi] を直接 append する (Issue #53)。
                for r in h.excluded_regions:
                    hist.data["Limits"].append([float(r[0]), float(r[1])])
            if h.absorber_layers:
                # 固定吸収体レイヤー (electrolyte/window, Issue #54): 角度依存の透過補正を
                # Yobs/weight へ直接適用する (定数部はスケール因子と縮退するため含めない)。
                d = hist.data["data"][1]  # [x, Yobs, weight, Ycalc, Ybkg, Ydiff]
                x = np.asarray(d[0])
                y = np.asarray(d[1])
                w = np.asarray(d[2])
                y2, w2 = apply_absorption_correction(x, y, w, h.absorber_layers)
                d[1] = y2
                d[2] = w2
            if h.weight != 1.0:
                # ヒストグラム重み係数 (GSAS-II wtFactor)。joint の相対重み調整。
                try:
                    hist.data["data"][0]["wtFactor"] = float(h.weight)
                except (KeyError, IndexError, TypeError):
                    pass
            if h.absorption != 0.0:
                # 試料吸収係数の初期値 (Sample Parameters Absorption)。TOF は λ 依存吸収を与える。
                try:
                    hist.data["Sample Parameters"]["Absorption"][0] = float(h.absorption)
                except (KeyError, IndexError, TypeError):
                    pass
            if h.instrument_profile is not None:
                # 標準試料から実測した装置分解能を seed し、以降の段階解放では固定する (Issue #38)。
                _seed_instrument_profile(hist, h.instrument_profile)
            g2hists.append(hist)

        # --- 相追加 ---
        g2phases = []
        for p in phases:
            # 【特殊位置へ吸着してから読ませる】: GSAS-II はサイト対称・多重度を座標の一致で
            #   決め、4 桁の 1/3 を一般位置 (多重度 3 倍) と読む。Rwp は良いまま完走するので、
            #   読む前に射影し、どの原子をどれだけ動かしたかを残す (`special_positions`)。
            #   記録は「動かした」「射影できなかった」ときだけ — 何も起きなかった相に行を足すと
            #   既定経路の ledger (ハッシュ鎖・診断を出さない契約) が全 CIF で変わる。
            snap = _snap_special_positions(p, tmp_path / "special-positions")
            if snap.status != "unchanged":
                ledger.append("m7_special_position_snap", snap.to_dict())
            ph = gpx.add_phase(
                snap.path,
                phasename=p.phase_name,
                histograms=g2hists,
                fmthint=p.format_hint,
            )
            # 【ラベルは GSAS が読んだ原子行と突き合わせる】: 以降のフラグ・拘束・結果はすべて
            #   ラベルで原子を引き当てる。重複すると先頭以外が黙って凍結される (CIF 以外の形式も
            #   GSAS の行が正なので、ここで見る)。
            _refuse_duplicate_atom_labels(ph, p.phase_name)
            # 【相の指定のラベルは GSAS が読んだ原子と突き合わせる】: 下流 (`_phase_atom_info` /
            #   `_setup_constraints`) は相の指定をラベルで引き当てる。以前は相に無いラベル・1 原子の
            #   組を**黙って飛ばし**、綴り違いの凍結は何も凍結せずに完走していた。TOPAS 経路と同じ
            #   関数で精密化の前に止める (ラベルはこの原子行の並び — 拘束が引き当てるのと同じもの)。
            check_phase_spec_labels(p, _atom_labels(ph))
            g2phases.append(ph)

        # --- 参照格子 (妥当性判定の基準) を先に確保 ---
        # 既定は各相の CIF 初期格子。ただしウォームスタート (initial_cells) を与えた相は、その
        # **前フレームの精密化格子**を参照にする (逐次精密化 M9): 高温系列では格子が熱膨張で CIF
        # 室温値から系統的にずれるため、CIF 基準だと後半フレームが必ず妥当性 fail し、格子ドリフトを
        # 理由に転移フレームの新相を誤棄却する。フレーム間ドリフト基準なら滑らかな系列は各段小さく
        # 妥当、真の急変 (転移) のみ検出できる。新規追加相 (initial_cells になし) は CIF 基準のまま。
        if reference_cells is None:
            reference_cells = {}
            for ph in g2phases:
                cif_cell = tuple(
                    float(ph.get_cell()[k])
                    for k in (
                        "length_a", "length_b", "length_c",
                        "angle_alpha", "angle_beta", "angle_gamma",
                    )
                )
                seed = initial_cells.get(ph.name) if initial_cells else None
                if seed is not None:
                    reference_cells[ph.name] = (
                        float(seed[0]), float(seed[1]), float(seed[2]),
                        float(seed[3]) if len(seed) > 3 else cif_cell[3],
                        float(seed[4]) if len(seed) > 4 else cif_cell[4],
                        float(seed[5]) if len(seed) > 5 else cif_cell[5],
                    )
                else:
                    reference_cells[ph.name] = cif_cell

        # --- 初期格子ウォームスタート (逐次精密化, 任意): 絶対セルを先に適用 ---
        if initial_cells:
            for ph in g2phases:
                cell = initial_cells.get(ph.name)
                if cell is not None:
                    _set_initial_cell(ph, cell)

        # --- 初期格子摂動 (マルチスタート, 任意) ---
        #     格子を精密化しない相 (refine_cell=False) は摂動しない — 戻る道が無いので
        #     摂動値がそのまま最終格子になる (`_apply_initial_cell_scale`)。
        if initial_cell_scale:
            applied, skipped = _apply_initial_cell_scale(g2phases, phases, initial_cell_scale)
            ledger.append(
                "m7_cell_perturbation",
                {"applied": list(applied), "skipped_refine_cell_false": list(skipped)},
            )

        # --- 初期相分率ウォームスタート (逐次精密化, 任意, Issue #82) ---
        if initial_fractions:
            _apply_initial_fractions(g2phases, g2hists, initial_fractions)

        # --- 初期占有率シーダー (FR-318: fix モード/占有率 warm-start, 任意) ---
        if initial_occupancies:
            _apply_initial_occupancies(g2phases, initial_occupancies)

        # --- 初期座標ジッタ (マルチスタートの構造軸, 任意) ---
        #     対称性が自由な軸だけを動かし、凍結原子 (frozen_coord_labels) は動かさない。
        #     動かせた軸数は ledger に残す — 0 なら「この軸では試験していない」であって
        #     「摂動しても動かなかった」ではない。
        n_jittered = 0
        jitter_moved: list[str] = []
        jitter_shift: dict[str, float] = {}
        if initial_coord_jitter:
            # 【極性原点を決める原子は動かさない (fit-then-judge P1-1B)】: その原子の極性方向の座標は
            #   後で hold されるので、動かすと開始点ごとに原点がずれ、構造全体が極性方向へ並進した解に
            #   なる (agreement が偽の「初期値依存」を報告する)。原点の選び方は座標に依らないので
            #   ここで先に決めて共用する。
            skip, origin_axes = _coord_jitter_skips(g2phases, phases)
            n_jittered = _apply_coord_jitter(
                g2phases, initial_coord_jitter, jitter_seed, frozen=skip,
                frozen_axes=origin_axes, moved=jitter_moved, shifts=jitter_shift,
                colocated=_colocated_groups(phases),
            )
            entry = {
                "seed": int(jitter_seed),
                "amplitude_ang": {k: float(v) for k, v in initial_coord_jitter.items()},
                "n_axes_moved": n_jittered,
            }
            if origin_axes:
                entry["polar_origin_axes_not_jittered"] = {
                    phase: {lab: sorted("xyz"[a] for a in axes) for lab, axes in sorted(atoms.items())}
                    for phase, atoms in sorted(origin_axes.items())
                }
            ledger.append("m7_coord_jitter", entry)

        # --- 初期 Uiso 妥当性 + 占有率/Uiso 結合の事前警告 (FR-318 / REQ-318-005) ---
        # **FR-318 の入力 (シーダー/組成拘束/分率拘束/明示フラグ) があるときのみ**検査する。
        # レビュー M4: 「占有率段があるか」で発火させると、既存の混合占有ワークフロー
        # (T2 garnet / NaCuHCF は occupancy 段 + uiso 段が正規レシピ) に新警告が出て非回帰契約が
        # 破れる。``check_occupancy_uiso`` は FR-318 の diagnose + 占有率解放 (x₀ 導出) フロー用 —
        # plan kwargs が空でも組成を占有率から導出する以上この検査が要る (最終レビュー F3;
        # `make_gsas_runner` が charge_constraint 有効時に立てる)。
        pre_warnings: tuple[str, ...] = ()
        _touches_occupancy = bool(
            initial_occupancies or chem_comp_restraints or content_constraint
            or check_occupancy_uiso
        )
        if _touches_occupancy:
            uiso_init = _atom_result_maps(g2phases).uiso
            pre_warnings = check_initial_uiso(uiso_init) + warn_occupancy_uiso_coupling(stages)

        # --- 制約登録 (混合占有: 占有率和=1 + Uiso 等価; 多相: 相分率和=1) ---
        _setup_constraints(gpx, g2phases, g2hists, phases)
        # 極性方向の原点固定 (fit-then-judge P1a; `PhaseSpec.fix_polar_origin` の相だけ)。
        for entry in _apply_polar_origin(gpx, g2phases, phases):
            ledger.append("m7_polar_origin", entry)
        # 相間の総量線形拘束 (FR-318 lock_fractions; feasibility ゲートは呼び出し側)。
        _apply_content_constraint(gpx, g2phases, g2hists, content_constraint)
        # 結合距離ソフト拘束 (初期座標が理想幾何のうちに登録; O–H/D の漂流防止)。
        _apply_bond_restraints(gpx, g2phases, bond_restraints)
        # 組成 (ChemComp) ソフト拘束 (FR-318 soft モード; Restraints ツリー直接注入)。
        _apply_chem_comp_restraints(gpx, g2phases, chem_comp_restraints)
        # 装置パラメータの物理拘束 (profile_bounds; 分解能抽出の U,W,X,Y≥0 等) を登録する (Issue #38)。
        _apply_profile_bounds(gpx, histograms)
        # 【WS-2 箱拘束 (REQ-SAR-201)】: 装置・幾何パラメータのみ。**構造パラメータには張らない**
        #   (P-SAR-1: 占有率/Uiso/座標の逸脱はモデル誤りの診断信号であり、握り潰してはならない)。
        #   既定 (stability=None) では `has_box_bounds` が False なので Controls を 1 度も触らない。
        stab = stability if stability is not None else StabilityOptions()
        box_bounds: tuple[BoxBound, ...] = ()
        if stab.has_box_bounds:
            box_bounds = _apply_box_bounds(
                gpx, _plan_box_bounds(g2phases, g2hists, histograms, stab)
            )
            ledger.append(
                "m7_box_bounds",
                {"n_bounds": len(box_bounds), "bounds": [b.to_dict() for b in box_bounds]},
            )
        # 【WS-2 restraint 有効化 (REQ-SAR-203)】: 既定 OFF。有効時のみ dlg スタブを作り、
        #   `_refine_once` 経由で `GSASIIstrMain.Refine(dlg=…)` へ挿し込む (restraint_dlg 参照)。
        refine_dlg = RefineProgressStub() if stab.enable_restraints else None
        if refine_dlg is not None:
            # 「有効にしたのに拘束を 1 つも渡していない」を**見える形にする** — 何も登録が
            # 無ければ効くものが無いのに Rwp だけ penalty 込みの値に変わるので、
            # 「有効にしたつもり」の静かな失敗になりやすい (P-SAR-2)。
            ledger.append(
                "m7_restraints_enabled",
                {
                    "bond_phases": sorted(bond_restraints or {}),
                    "chem_comp_phases": sorted(chem_comp_restraints or {}),
                    "note": (
                        "restraint を χ² に入れた (Rwp は penalty 込みの値になる)"
                        if (bond_restraints or chem_comp_restraints)
                        else "⚠ 有効化したが bond/ChemComp 拘束が 1 つも渡されていない"
                    ),
                },
            )
        phase_infos = [_phase_atom_info(ph, p) for ph, p in zip(g2phases, phases)]
        # 装置プロファイル固定 (instrument_profile 指定) の per-hist フラグ (Issue #38)。
        fixed_profile = _fixed_profile_flags(histograms)

        gpx.data["Controls"]["data"]["max cyc"] = max_cyc

        stage_results: list[StageResult] = []
        # 「直前の受理状態」の指標を明示追跡する (復帰時に nvar/gof を正しく巻き戻すため, H1)。
        # 【prev_rwp は常に**データ項**】: 拘束無効時は GSAS の Rwp とビット同一なので非回帰。
        prev_rwp = float("inf")
        prev_gof = float("inf")
        prev_nvar = 0
        prev_penalized: float | None = None
        # 【受理状態の RestraintSum】: `prev_penalized` と**同じ状態**を指す penalty 量。
        #   revert したら penalty も一緒に巻き戻さないと、「rwp/rwp_penalized は採用状態・
        #   restraint_sum は捨てた試行」という**別々の状態を混ぜた報告**になる (下の revert 分岐)。
        prev_penalty = 0.0
        # 拘束を χ² に入れたときだけ penalty を分離する (`_data_rwp` の split 引数)。
        split_penalty = bool(stab.enable_restraints)
        last_penalty = 0.0
        atom_flag_maps: list[dict[str, str]] = [{} for _ in g2phases]
        # 【WS-1 診断ゲート】: 既定 (stability=None) は全項目 False なので、以降の追加処理は
        #   1 行も走らない (共分散すら読まない) = 現行と完全に同一の挙動。`stab` は箱拘束の
        #   登録 (上) で既に解決済み。
        # 【凍結の追跡】: 救済 (`rescue_freeze_on_failure`) と毎段プルーニング
        #   (`prune_weak_vars_each_stage`) で `parmFrozen` に入れた変数。段が revert されたら
        #   凍結もスナップショットごと巻き戻るので、この集合からも外す (追跡だけ残ると
        #   「凍結したつもりの変数」が以降の候補から永久に消える)。
        frozen_vars: set[str] = set()
        # 箱の境界で変数が凍結されたまま受理された段の番号 (`reverted_after_clamp`)。
        clamped_stages: list[int] = []
        # 境界値・置き直した値で止まった変数 (結果の `clamped_parameters`)。最後に gpx の凍結集合と
        #   突き合わせるので、revert で巻き戻った分はそこで落ちる。
        clamped_vars: set[str] = set()
        pinned_sizes: set[str] = set()
        held_occupancy_esd: dict[str, float] = {}
        # 相 id → 格子が箱の端で止まった段の直前の格子 (`_restart_stopped_cells` の開始点)。
        cells_before_stop: dict[int, list[float]] = {}

        # 格子の発散で失敗した段のやり直し (#190): いま格子を止めている相・試した組・最初の失敗。
        cell_hold: frozenset[int] = frozenset()
        holds_tried: list[frozenset[int]] = []
        first_failure: tuple[str | None, str | None] | None = None
        # 相 id → 格子を止めたまま受理された段 (後の段が格子ごと受理されたら外す)。
        cells_held: dict[int, str] = {}

        pending = list(stages)
        restart_cells = True
        while pending:
            stage = pending.pop(0)
            # 格子のやり直しで revert された段の 2 回目だけ False (下で積み直す)。
            may_restart, restart_cells = restart_cells, True
            snap = tmp_path / "snap.gpx"
            gpx.save()
            shutil.copyfile(gpx_path, snap)
            prev_atom_flag_maps = [dict(m) for m in atom_flag_maps]
            auto_frozen: list[str] = []
            # no-op 判定 (REQ-SAR-102) は「直前の受理状態」と比べるので、prev_* が更新される前に退避。
            before = (prev_rwp, prev_gof, prev_nvar)
            diagnostics: RefinementDiagnostics | None = None
            extra_cycles_used = 0
            rescue_rounds = 0
            rescue_frozen: tuple[str, ...] = ()
            convergence_ok: bool | None = None
            bound_hits: tuple[BoundHit, ...] = ()
            # GSAS が Rvals の後で丸めた変数 (`_refine_once` が段の全精密化ぶんを溜める)。
            clamps = _ClampLog()
            stage_start_cells = {
                ph.id: [float(x) for x in ph.data["General"]["Cell"][1:8]] for ph in g2phases
            }
            cells_restarted: list[str] = []
            freed_cells: set[str] = set()
            # engine の置き直しで止まっている Size を解く (受理されたら下で集合から外すので、その後に
            #   剪定・救済で凍結された Size は解かない)。
            released = set(pinned_sizes) if stage.flags.get("size_strain") else set()
            if released:
                _release_frozen(gpx, released)
            # penalty 込みの生 Rwp (拘束を χ² に入れたときだけ非 None)。
            rwp_penalized: float | None = None
            # 箱の境界到達 (REQ-SAR-202) の差分基準。dropOOBvars はこの段の**すべての**精密化
            # 呼び出し (初回・収束サイクル・救済サイクル) で走るので、窓は段全体に及ぶ。
            # 同じ parmFrozen へ書く esd プルーニング/救済との取り違えは、窓を狭めるのではなく
            # **凍らせた名前を基準側へ足す** ことで切り分ける (`_bound_hit_baseline`)。
            frozen_before = _frozen_variables(gpx) if box_bounds else set()
            # rwp を inf にした直接の原因 (`stagepolicy.REVERT_CAUSES`)。revert 理由の記録専用で
            # 判定には使わない (fit-then-judge P1a タスク 1)。
            inf_cause: str | None = None
            # 段の例外の要約 (note に載せる — ledger にしか無いと ② の出力から理由が読めない)。
            error_note: str | None = None
            free_cells: list[int] = []
            # 格子の発散で失敗したか (None = 違う)。中身は発散したと分かっている相 id。
            cell_failure: list[int] | None = None
            try:
                auto_frozen = _apply_stage(
                    gpx, g2hists, g2phases, phase_infos, atom_flag_maps, radiations, stage,
                    fixed_profile, auto_freeze_minor_cells,
                )
                free_cells = [ph.id for ph in g2phases if ph.data["General"]["Cell"][0]]
                for ph in g2phases:
                    if ph.id in cell_hold:
                        ph.set_refinements({"Cell": False})
                if may_restart:
                    freed_cells, cells_restarted = _restart_stopped_cells(
                        gpx, g2phases, stage, clamped_vars, cells_before_stop
                    )
                released |= freed_cells
                frozen_before -= freed_cells  # もう一度端に当たったら境界到達として数え直す
                # 【無言失敗の検出】: `G2Project.refine` は `GSASIIstrMain.Refine` の
                #   (OK, Rvals) を捨てるため、精密化が失敗しても例外にならない。その場合
                #   Covariance が前段のまま残り `_rvals` が**前段とビット同一**の値を返すので、
                #   「悪化していない」と判断され revert されず、立てたフラグが残って
                #   **以降の全段が失敗し続ける** (実測 CaTeO3 frame180 二相: S2 以降 7 段 no-op)。
                #   戻り値を捕まえて例外化し、既存の inf→revert→ledger 経路に載せる。
                _refine_once(gpx, refine_dlg, clamps, strict=False)
                rwp, gof, nvar = _rvals(gpx)
                rwp, rwp_penalized, last_penalty = _data_rwp(gpx, rwp, split=split_penalty)
                converged = _converged(gpx)
                if stab.needs_diagnostics:
                    diagnostics = read_diagnostics(gpx, corr_threshold=stab.corr_threshold)

                def _cycle():
                    """同じ段のまま 1 サイクル回し直す (収束サイクルと救済で共有)。"""
                    _refine_once(gpx, refine_dlg, clamps, strict=False)
                    return (
                        read_diagnostics(gpx, corr_threshold=stab.corr_threshold),
                        (_rvals(gpx), _converged(gpx)),
                    )

                def _absorb(payload: object | None) -> None:
                    """サイクルの付随値を段の指標へ取り込む (penalty 分離を必ずやり直す)。"""
                    nonlocal rwp, gof, nvar, converged, rwp_penalized, last_penalty
                    if payload is None:
                        return
                    (rwp, gof, nvar), converged = payload  # type: ignore[misc]
                    # 追加サイクルも同じ ``dlg`` で回るので penalty の分離を**必ず**やり直す
                    #   (経路ごとに塞がないと「追加サイクルだけ penalty 込みで判定」になる)。
                    rwp, rwp_penalized, last_penalty = _data_rwp(gpx, rwp, split=split_penalty)

                if stab.require_convergence and diagnostics is not None:
                    # 【収束判定 (REQ-SAR-101)】: GSAS の「改善した」は max|shift|/esd が
                    #   258 でも成立する (実測ログ)。Rwp の改善だけを受理条件にすると
                    #   **収束していない段**が通過し、以降の段がその上に積み上がる。
                    #   未収束なら同じ段のまま追加サイクルを回し、駄目なら下の revert 経路へ。
                    diagnostics, payload, extra_cycles_used = _run_convergence_cycles(
                        diagnostics,
                        _cycle,
                        max_shift_esd=stab.max_shift_esd,
                        extra_cycles=stab.extra_cycles,
                    )
                    _absorb(payload)
                    convergence_ok = diagnostics.is_converged(
                        max_shift_esd=stab.max_shift_esd
                    )
                if stab.rescue_freeze_on_failure and diagnostics is not None:
                    # 【救済プルーニング (REQ-SAR-103)】: **同じ母数で回し切ってもなお**
                    #   収束しない、あるいは特異行列 (SVD0>0) が出た段だけ、最弱の変数を
                    #   落として回し直す。順序が重要 — 先に追加サイクル (母数はそのまま、
                    #   反復を増やす) を尽くし、それでも駄目なときに初めて母数を削る。
                    #   逆にすると「収束が遅いだけのパラメータ」を決定不能と誤断して捨てる。
                    diagnostics, payload, rescue_rounds, rescue_frozen = _run_rescue_freezes(
                        diagnostics,
                        lambda names: _freeze_variables(gpx, names),
                        _cycle,
                        max_shift_esd=stab.max_shift_esd,
                        exempt=stab.esd_ratio_exempt_tokens,
                        already_frozen=frozen_vars,
                        max_freeze=stab.rescue_max_freeze,
                        max_rounds=stab.rescue_max_rounds,
                    )
                    _absorb(payload)
                    if rescue_frozen:
                        frozen_vars.update(rescue_frozen)
                        if stab.require_convergence:
                            # 救済後の収束状態で受理/revert を判定し直す (救済前の判定を
                            # 引きずると「救済で収束した段」を未収束として捨ててしまう)。
                            convergence_ok = diagnostics.is_converged(
                                max_shift_esd=stab.max_shift_esd
                            )
                if box_bounds:
                    # 【境界到達の検出 (REQ-SAR-202)】: 箱の外へ出た変数は GSAS が境界値へ
                    #   丸めて凍結する = 結果にも Rwp にも現れない。**握り潰さず所見にする**
                    #   (箱が間違っているかモデルが間違っているかは人間が判断すべき事実)。
                    #   値は丸められる**前**の精密化値なので、どちら側へ出たかを断定できる。
                    #   基準側には**救済で自分が凍らせた変数**も入れる (`_bound_hit_baseline`) —
                    #   救済はこの窓の内側で同じ parmFrozen へ書くため、入れないと
                    #   「自分で凍らせた箱付き変数」を境界到達と誤報する。
                    bound_hits = detect_bound_hits(
                        box_bounds,
                        # 箱の外へも出た Size は境界到達でもあるので、置き直した分から除く。
                        _bound_hit_baseline(
                            frozen_before,
                            (*rescue_frozen, *(set(clamps.size_pinned) - set(clamps.bound_raw))),
                        ),
                        _frozen_variables(gpx),
                        # 回し直した後の共分散に境界の変数は無い → 控えた丸める前の値で補う。
                        {**read_variable_values(gpx), **clamps.bound_raw},
                    )
                # 格子崩壊 (0 近傍/非有限) またはプロファイル非物理化 (幅関数がレンジ内で負・散乱/立上り
                # 係数が非物理) は発散とみなし inf 化 → 既存 revert 経路 (物理妥当性ガード)。
                # プロファイルガードは解放済パラメータのみ hard 判定するため T1〜T4 は非回帰。
                # 短絡評価の順序 (格子 → プロファイル) は従来の ``or`` と同じに保つ。
                if not _cells_physical(g2phases):
                    inf_cause = "gate:cell"
                    cell_failure = [ph.id for ph in g2phases if not _cells_physical([ph])]
                elif not _profiles_physical(g2hists, radiations, histograms).passed:
                    inf_cause = "gate:profile"
                elif clamps.unresolved:
                    inf_cause = "gate:size_clamp"
                if inf_cause is not None:
                    rwp, gof, converged, rwp_penalized = (
                        float("inf"), float("inf"), False, None
                    )
            except Exception as exc:  # 精密化失敗 → inf 変換 (REQ-403)
                inf_cause = "error"
                error_note = f"error={type(exc).__name__}: {str(exc)[:160]}"
                if isinstance(exc, RefinementFailedError):
                    diverged, which = cell_failure_phase(str(exc))
                    if diverged:
                        cell_failure = [] if which is None else [which]
                rwp, gof, nvar, converged = float("inf"), float("inf"), 0, False
                rwp_penalized = None
                # 失敗した精密化の penalty は**測れていない**。前段の値を残すと「この段の試行で
                # 観測した penalty」に化けるので、採用状態の値へ戻す (rwp=inf が失敗を示す)。
                last_penalty = prev_penalty
                diagnostics, convergence_ok = None, None
                ledger.append(
                    "m7_stage_error",
                    {"stage": stage.label, "error": repr(exc)[:200]},
                )

            # 【試行の観測 (REQ-SAR-203/205)】: revert は「この段の精密化そのもの」を無かった
            #   ことにするので、**段が実際に何をしたか**は revert の前に控えておくしかない。
            #   拘束の検証では特にこれが要る — 誤ったターゲットの拘束は「データが支持する位置
            #   から遠ざける」ので、拘束が正しく χ² に入っているほど**データ項は悪化し段は
            #   revert される**。最終状態だけを見ると「拘束が効いていない」と区別が付かない
            #   (実測: penalty 3.69e9 → 0.08 まで最小化された段が、正しく revert された)。
            #   **判定には一切使わない — 観測専用** (提案 ≠ 適用と同じ規律)。
            trial_rwp, trial_penalized, trial_penalty = rwp, rwp_penalized, last_penalty
            reverted = False
            # 追加サイクルを使い切っても未収束の段は**受理しない** (REQ-SAR-101)。Rwp が
            # 改善していても、収束していない解の上に次段を積むと段列全体が信用できなくなる。
            unconverged = convergence_ok is False
            if unconverged:
                ledger.append(
                    "m7_stage_unconverged",
                    {
                        "stage": stage.label,
                        "max_shift_esd": (
                            finite_or_none(diagnostics.max_shift_esd) if diagnostics else None
                        ),
                        "limit": stab.max_shift_esd,
                        "extra_cycles": extra_cycles_used,
                        "svd_singularities": (
                            diagnostics.svd_singularities if diagnostics else 0
                        ),
                    },
                )
            # 悪化 (または inf) なら直前スナップショット (この段階適用前の状態) へ revert して継続
            # (REQ-105/FR-202)。snap は各段階の冒頭で必ず取得済みなので、初段失敗でも
            # 「精密化前の健全なプロジェクト」へ戻せる (H2: prev_rwp==inf でも復帰する)。
            # 【比較は必ず**データ項 Rwp**】: 拘束を χ² に入れると GSAS の Rwp は penalty 込みに
            #   なる。拘束は「引く力」であって適合の悪化ではないので、penalty の増減で段を
            #   revert するのは誤りである (実測: bond weight 1e5 で Rwp 3558 → 全段 revert)。
            #   `rwp` は `_data_rwp` が分離済みで、拘束無効時は GSAS 値とビット同一。
            decision = decide_stage(
                StageMetrics(before[0], before[1], before[2]),
                StageMetrics(rwp, gof, nvar),
                worsen_eps=worsen_eps,
                unconverged=unconverged,
                detect_noop=stab.detect_noop_stages,
            )
            if decision.reverted:
                shutil.copyfile(snap, gpx_path)
                gpx = g2sc.G2Project(gpxfile=str(gpx_path))
                g2hists = gpx.histograms()
                g2phases = gpx.phases()
                phase_infos = [
                    _phase_atom_info(ph, p) for ph, p in zip(g2phases, phases)
                ]
                gpx.data["Controls"]["data"]["max cyc"] = max_cyc
                reverted = True
                atom_flag_maps = prev_atom_flag_maps
                # 【救済凍結も巻き戻る】: 凍結先の ``Controls['parmFrozen']`` は gpx ツリーの
                #   一部なのでスナップショット復元で消える。追跡集合だけ残すと、以降その変数が
                #   「凍結済み」として候補から永久に外れる (実際には解放されたまま)。
                if rescue_frozen:
                    frozen_vars.difference_update(rescue_frozen)
                # 復帰後の指標は「直前の受理状態」を反映する (H1: nvar も巻き戻す)。
                rwp, gof, nvar = prev_rwp, prev_gof, prev_nvar
                # penalty も rwp_penalized と**同じ状態**へ巻き戻す (片方だけ試行値を残すと
                # 報告が 2 つの状態を混ぜる)。試行の値は trial_* に控えてある。
                rwp_penalized, last_penalty = prev_penalized, prev_penalty
                if cells_restarted:
                    _record_cell_restart(
                        ledger, stage.label, True, cells_restarted, freed_cells,
                        {
                            "trial_rwp": finite_or_none(trial_rwp),
                            "previous_rwp": finite_or_none(prev_rwp),
                            "revert_reason": inf_cause or decision.reason,
                            "bound_hits": [h.to_dict() for h in bound_hits],
                            "rescue_frozen": list(rescue_frozen),
                        },
                    )
                    _record_clamps(ledger, stage.label, True, clamps)
                    pending.insert(0, stage)
                    restart_cells = False
                    continue
                # 【格子の発散で失敗した段 (#190)】: 発散した相の格子だけを止めて同じ段をやり直す。段を
                #   丸ごと捨てると、その段が解放した他の相の格子・プロファイル・座標まで失う
                #   (実測 CaTeO3 frame030 + 量がほぼ 0 の delta: 最終 Rwp 33.2% → 12.2%)。
                hold = (
                    _cell_hold_after_failure(
                        g2phases, g2hists, stage, free_cells, holds_tried, cell_failure or ()
                    )
                    if cell_failure is not None or cell_hold
                    else None
                )
                if hold is not None:
                    if first_failure is None:
                        first_failure = (inf_cause, error_note)
                    ledger.append(
                        "m7_stage_cell_hold",
                        {
                            "stage": stage.label,
                            "phases": [ph.name for ph in g2phases if ph.id in hold],
                            "revert_reason": inf_cause or decision.reason,
                            "error": error_note,
                            "trial_rwp": finite_or_none(trial_rwp),
                            "note": "格子の発散で失敗した段を、これらの相の格子を止めてやり直す",
                        },
                    )
                    _record_clamps(ledger, stage.label, True, clamps)
                    cell_hold = hold
                    holds_tried.append(hold)
                    pending.insert(0, stage)
                    restart_cells = may_restart
                    continue
                if first_failure is not None:
                    # どの組でも通らなかった: 最後の試行ではなく、最初の失敗を段の理由として残す。
                    inf_cause, error_note = first_failure
            else:
                prev_rwp, prev_gof, prev_nvar = rwp, gof, nvar
                prev_penalized, prev_penalty = rwp_penalized, last_penalty

            # 【no-op 段の検出 (REQ-SAR-102)】: revert されていないのに n_params が増えず
            #   rwp/gof がビット同一 = その段は何も精密化していない。**revert はしない**
            #   (検出のみ) — 段が効かない理由 (実元素数を超えた固定ランク段 / 全ヒストグラムが
            #   除外されるプロファイル段 / GSAS の無言失敗) は Rwp からは区別できないので、
            #   区別できる事実として台帳に残す。
            is_noop = decision.is_noop
            # 全相で Uiso を凍結した段は**原理的に** no-op になる (#211)。「無言失敗を疑う」
            # 規律を壊さないよう、意図的な凍結であることを台帳にも残して区別可能にする。
            uiso_frozen_all = _uiso_all_frozen(phase_infos, stage.flags)
            if is_noop:
                ledger.append(
                    "m7_stage_noop",
                    {
                        "stage": stage.label,
                        "rwp": rwp,
                        "gof": gof,
                        "n_params": nvar,
                        "prev_n_params": before[2],
                        "uiso_frozen_all": uiso_frozen_all,
                    },
                )

            # 【救済プルーニングの記録 (REQ-SAR-103)】: 何を落として回し直したかを残す。
            #   GSAS 自身の `dropTerms` は黙って落とすので、ここで見えるようにしないと
            #   「なぜこの段だけ母数が少ないのか」が後から追えない。
            if rescue_frozen:
                ledger.append(
                    "m7_stage_rescue",
                    {
                        "stage": stage.label,
                        "reason": "未収束 または SVD0>0 (悪条件) の救済 (REQ-SAR-103)",
                        "rounds": rescue_rounds,
                        "reverted": reverted,
                        "svd_singularities": (
                            diagnostics.svd_singularities if diagnostics else 0
                        ),
                        "variables": list(rescue_frozen),
                        "note": (
                            "段が revert されたので凍結も巻き戻った"
                            if reverted
                            else "凍結は以降の段でも維持される"
                        ),
                    },
                )

            # 【弱い変数の観測 (REQ-SAR-103)】: 各段では **記録するだけで凍結しない**。
            #   途中段階の大きな esd は「決定不能」の証拠ではなく「まだ決まっていない」だけで
            #   あり (座標がずれた段階の Uiso など)、ここで凍らせると後段で本来決まるように
            #   なっても二度と解放されない。**凍結は判断、記録は観測** (提案 ≠ 適用)。
            #   revert された段でも記録する — その段が壊れた理由の一次証拠だから。
            if stab.record_weak_vars and diagnostics is not None and diagnostics.weak_vars:
                judged, exempt_vars = split_weak_variables(
                    diagnostics.weak_vars, stab.esd_ratio_exempt_tokens
                )
                if judged:
                    ledger.append(
                        "m7_stage_weak_vars",
                        {
                            "stage": stage.label,
                            "reverted": reverted,
                            "n_weak": len(judged),
                            "n_exempt": len(exempt_vars),
                            # 変数数は母数に比例する — 台帳には比の悪い上位のみ載せる。
                            "variables": [
                                w.to_dict() for w in judged[: stab.max_recorded_pairs]
                            ],
                            "note": "観測のみ — 凍結していない (REQ-SAR-103)",
                        },
                    )

            # 【毎段プルーニング (opt-in の逃げ道)】: 受理された段の完了時に esd >= |値| の
            #   変数を凍結し、次段以降の varyList から外す。**既定 OFF** — 上記のとおり
            #   不可逆なラチェットになるため、条件数が本当に進行を妨げるデータ限定の手段。
            newly_frozen: list[str] = []
            if stab.prune_weak_vars_each_stage and not reverted and diagnostics is not None:
                candidates = _prune_candidates(
                    diagnostics.weak_vars, frozen_vars, stab.esd_ratio_exempt_tokens
                )
                newly_frozen = _freeze_variables(gpx, [w.name for w in candidates])
                frozen_vars.update(newly_frozen)
                if newly_frozen:
                    frozen_set = set(newly_frozen)
                    ledger.append(
                        "m7_stage_prune",
                        {
                            "stage": stage.label,
                            "reason": "esd >= |value| (毎段プルーニング, opt-in)",
                            "variables": [
                                w.to_dict() for w in candidates if w.name in frozen_set
                            ],
                        },
                    )

            # 【高相関の記録 (REQ-SAR-104)】: |r| >= 閾値 のペアを台帳に残す。**この段階では
            #   検出と記録のみ**で自動凍結はしない (同時解放を避けるのはレシピ側の判断: Phase 2)。
            #   revert された段でも記録する — 「なぜその段が壊れたか」の最有力の手がかりだから。
            if stab.record_correlations and diagnostics is not None and diagnostics.correlated_pairs:
                ledger.append(
                    "m7_stage_correlation",
                    {
                        "stage": stage.label,
                        "threshold": stab.corr_threshold,
                        "reverted": reverted,
                        "n_pairs": len(diagnostics.correlated_pairs),
                        # ペア数は O(n²) — 台帳には上位のみ載せ、総数は n_pairs で示す。
                        "pairs": [
                            p.to_dict()
                            for p in diagnostics.correlated_pairs[: stab.max_recorded_pairs]
                        ],
                    },
                )

            # 【箱の境界到達 (REQ-SAR-202)】: revert された段でも記録する — 「なぜその段が
            #   壊れたか」の一次証拠であり、revert で凍結ごと巻き戻っても事実は残すべきだから
            #   (高相関の記録と同じ規律)。
            if bound_hits:
                ledger.append(
                    "m7_stage_bound_hit",
                    {
                        "stage": stage.label,
                        "reverted": reverted,
                        "n_hits": len(bound_hits),
                        "hits": [h.to_dict() for h in bound_hits],
                    },
                )

            _record_clamps(ledger, stage.label, reverted, clamps)

            # 自動セル凍結 (Issue #80) が発生した相を note に付記し挙動を可視化する
            # (非破壊: stage.note 自体は変更せず、StageResult 側でのみ拡張する)。
            note = stage.note
            note_extras: list[str] = []
            if auto_frozen:
                note_extras.append(f"auto_frozen_cells={','.join(auto_frozen)}")
            if extra_cycles_used:
                note_extras.append(f"extra_cycles={extra_cycles_used}")
            if unconverged:
                note_extras.append("unconverged")
            if is_noop:
                note_extras.append("noop")
            if error_note:
                note_extras.append(error_note)
            # 【意図的な凍結を無言失敗と区別する (#211)】: 全相凍結の uiso 段は原理的に
            #   ビット同一 no-op になる。事実を残さないと真の無言失敗と見分けが付かない。
            if uiso_frozen_all:
                note_extras.append("uiso_frozen_all")
            if rescue_frozen:
                note_extras.append(f"rescue_frozen={len(rescue_frozen)}")
            if newly_frozen:
                note_extras.append(f"pruned={len(newly_frozen)}")
            if bound_hits:
                note_extras.append(f"bound_hits={len(bound_hits)}")
            note_extras.extend(clamps.notes())
            if cells_restarted:
                note_extras.append(f"cell_restarted={len(cells_restarted)}")
                _record_cell_restart(ledger, stage.label, False, cells_restarted, freed_cells)
            if not may_restart:
                note_extras.append("cell_restart_reverted")
            held_names: tuple[str, ...] = ()
            if first_failure is not None:
                if reverted:
                    note_extras.append("cell_hold_reverted")
                else:
                    held_names = tuple(ph.name for ph in g2phases if ph.id in cell_hold)
                    note_extras.append(f"cell_held={','.join(held_names)}")
            if not reverted:
                for pid in free_cells:
                    if pid in cell_hold:
                        cells_held[pid] = stage.label
                    else:
                        cells_held.pop(pid, None)
            cell_hold, holds_tried, first_failure = frozenset(), [], None
            if not reverted:
                # 解いた Size・格子は精密化された。もう一度止まったものは下で足し直す。
                pinned_sizes -= released
                clamped_vars -= released
            if clamps.variables and not reverted:
                clamped_stages.append(len(stage_results))
                for name in clamps.variables - clamped_vars:
                    if m := _CELL_TERM.match(name):
                        # やり直してまた止まった相は、最初に止まる前の値を開始点に使い続ける。
                        cells_before_stop.setdefault(int(m[1]), stage_start_cells[int(m[1])])
                clamped_vars |= clamps.variables
                pinned_sizes |= set(clamps.size_pinned)
                held_occupancy_esd.update(clamps.held_occupancy_esd)
            if freed_cells and not reverted:
                # 端を離れた相は控えを捨てる (次に止まったら、その段の直前から始める)。
                still = {int(m[1]) for v in clamped_vars if (m := _CELL_TERM.match(v))}
                cells_before_stop = {k: v for k, v in cells_before_stop.items() if k in still}
            for extra in note_extras:
                note = f"{note}; {extra}" if note else extra

            stage_results.append(
                StageResult(
                    label=stage.label,
                    rwp=rwp,
                    gof=gof,
                    n_params=nvar,
                    converged=converged,
                    reverted=reverted,
                    note=note,
                    rwp_penalized=rwp_penalized,
                    revert_reason=revert_reason(decision, cause=inf_cause),
                    # 検査していない (detect_noop_stages 無効) のに False と答えない
                    is_noop=decision.is_noop if stab.detect_noop_stages else None,
                    cells_held=held_names,
                )
            )
            # 【penalty 分離の記録】: 拘束を χ² に入れた段だけ、分離の**材料ごと**残す。
            #   既定経路では 1 エントリも増えない (ledger のハッシュ鎖は非回帰) — 判定は
            #   `split_penalty` が偽なら trial_penalized も rwp_penalized も None だから。
            #   「Rwp が下がったのは拘束を緩めたからでは?」を後から検算できるようにする。
            #   **無印は同じ状態を指す**: 採用状態 (revert 後)。``trial_*`` はこの段の試行
            #   そのもの。混ぜると「拘束が効いたのに revert された」段の読み方が壊れる。
            if rwp_penalized is not None or trial_penalized is not None:
                ledger.append(
                    "m7_stage_restraint_split",
                    {
                        "stage": stage.label,
                        "rwp_data": rwp,
                        "rwp_penalized": rwp_penalized,
                        "restraint_sum": last_penalty,
                        # 【試行の観測】: revert されても「この段の精密化が拘束をどう扱ったか」は
                        #   残す。penalty が試行中に大きく下がっていれば、段が採用されたか否かと
                        #   **無関係に** penalty が目的関数へ入っている証拠になる (REQ-SAR-203)。
                        #   ⚠ **② 非露出を明示的に宣言する** (CLAUDE.md の露出規則): これは
                        #   捨てた試行の値であり「出版される fit を説明する数字」ではないので、
                        #   ② の戻り値 (採用状態の `rwp_penalized`/`final_restraint_penalty`) と
                        #   混ぜない。用途は本カナリアと事後監査で、読み手は ledger を直接見る。
                        "trial_rwp_data": finite_or_none(trial_rwp),
                        "trial_rwp_penalized": trial_penalized,
                        "trial_restraint_sum": trial_penalty,
                        "reverted": reverted,
                        "note": "段の受理/revert は rwp_data で判定した (REQ-SAR-203)",
                    },
                )
            stage_entry: dict[str, object] = {
                "stage": stage.label,
                "rwp": rwp,
                "gof": gof,
                "n_params": nvar,
                # 【n_obs】: 段ごとの BIC (= χ² + n_params·ln(n_obs)) を**このエントリだけから**
                #   導出できるようにする (GUI の LEDGER 表示)。レンジ制限適用後の実点数。
                "n_obs": _nobs(gpx),
                "reverted": reverted,
                "auto_frozen_cells": list(auto_frozen),
            }
            if stab.needs_diagnostics and diagnostics is not None:
                # 【観測とゲートの分離 (REQ-SAR-101/103)】: これまで ``max_shift_esd`` は
                #   `m7_stage_unconverged` にしか載らず、そのエントリは
                #   ``require_convergence=True`` の時しか出なかった = **収束状態を観測するには
                #   精密化を変えるしかない**状態だった。レシピ候補を比較する計測では、観測列
                #   (フィットを変えない) とゲート列 (受理条件を変える) を分けられないと
                #   「どの案が収束していたか」を公平に測れない。
                #   ⚠ **条件付きで足す**こと — 無条件にキーを増やすと既定経路の ledger
                #   ハッシュ鎖が変わり、ビット同一性の非回帰契約 (NFR-102) を壊す。
                stage_entry["max_shift_esd"] = finite_or_none(diagnostics.max_shift_esd)
                stage_entry["svd_singularities"] = diagnostics.svd_singularities
                stage_entry["converged_flag"] = diagnostics.converged
                stage_entry["n_weak"] = len(diagnostics.weak_vars)
            ledger.append("m7_stage", stage_entry)

        # --- 境界で凍結した段の後が全滅していないか (#265) ---
        clamp_warnings: tuple[str, ...] = ()
        lost = reverted_after_clamp([r.reverted for r in stage_results], clamped_stages)
        if lost is not None:
            at, tail = lost
            labels = [r.label for r in stage_results[at + 1:]]
            clamp_warnings = (
                f"段 {stage_results[at].label!r} で変数が上下限に達して凍結された後、残りの {tail} 段が"
                f"すべて revert された: {', '.join(labels)} — これらの段のパラメータは出発値のまま [参考]",
            )
            ledger.append(
                "m7_reverted_after_clamp",
                {"stage": stage_results[at].label, "reverted_stages": labels},
            )

        held_cell_warnings = tuple(
            f"相 {ph.name!r} の格子は段 {cells_held[ph.id]!r} で発散したため、その段の直前の値で固定した"
            "まま (以後の段でも精密化されていない)。この相の格子を結果として報告しない [参考]"
            for ph in g2phases
            if ph.id in cells_held
        )

        # --- 決まらなかったパラメータの報告 (+ opt-in の最終研磨) ---
        # 【なぜ最終なのか】: ここで残っている ``esd >= |値|`` は「まだ決まっていない」ではなく
        #   **「このデータ・このモデルでは決まらない」**という所見である。段の途中の同じ値は
        #   単に収束の途上なので、両者は同じ数式でも意味が違う。所見はモデルの誤りを示唆する
        #   情報 (P-SAR-1) なので、凍結して隠さず結果へ載せる。
        undetermined: tuple[WeakVariable, ...] = ()
        undetermined_exempt: tuple[WeakVariable, ...] = ()
        final_polish: FinalPolish | None = None
        if stab.needs_final_diagnostics:
            final_diag = read_diagnostics(gpx, corr_threshold=stab.corr_threshold)
            undetermined, undetermined_exempt = split_weak_variables(
                final_diag.weak_vars, stab.esd_ratio_exempt_tokens
            )
            ledger.append(
                "m7_undetermined",
                {
                    "n_undetermined": len(undetermined),
                    "n_exempt": len(undetermined_exempt),
                    "variables": [w.to_dict() for w in undetermined],
                    # 判定対象外にした変数も件数と名前は残す (何を見なかったかを隠さない)。
                    "exempt_variables": [w.to_dict() for w in undetermined_exempt],
                    "exempt_tokens": list(stab.esd_ratio_exempt_tokens),
                    "note": (
                        "esd >= |値| = このデータでは決まらなかったパラメータ (所見; "
                        "凍結していない)"
                    ),
                },
            )
        if stab.polish_frozen_undetermined:
            gpx, final_polish, undetermined, undetermined_exempt = _run_final_polish(
                gpx,
                g2sc,
                gpx_path=gpx_path,
                snap_path=tmp_path / "polish.gpx",
                undetermined=undetermined,
                exempt=undetermined_exempt,
                already_frozen=frozen_vars,
                stab=stab,
                stage_results=stage_results,
                dlg=refine_dlg,
                split_penalty=split_penalty,
                max_cyc=max_cyc,
                radiations=radiations,
                histograms=histograms,
                ledger=ledger,
                clamped=clamped_vars,
                held_occupancy_esd=held_occupancy_esd,
            )
            # 研磨は revert しても新しい `G2Project` を返す (スナップショット再読込) ので、
            # live オブジェクトは**常に**取り直す (片方だけ古いと最終抽出が食い違う)。
            g2hists, g2phases = gpx.histograms(), gpx.phases()
            frozen_vars.update(final_polish.frozen if final_polish.applied else ())

        # --- 妥当性判定 ---
        refined_cells, uiso, occ = _extract_state(g2phases)
        # 多相なら先頭ヒストグラムの相分率 (HAP Scale) を抽出し 和=1 制約の充足を検査する (M6)。
        # 制約は各ヒストグラムで同一 (和=1) のため代表として先頭を採る。単相は None (検査省略)。
        phase_fractions = _extract_phase_fractions(g2phases, g2hists) if len(g2phases) > 1 else None
        validity = check_validity(
            refined_cells=refined_cells,
            reference_cells=reference_cells,
            uiso=uiso,
            occupancies=occ,
            phase_fractions=phase_fractions,
            converged=stage_results[-1].converged if stage_results else False,
        )

        # --- プロファイル内省 + 物理性 (最終状態) ---
        # hist_profile を充填 (TASK-0001 で追加済・未配線だった内省フィールドを生かす → diagnose_residual
        # が実プロファイル値を使える)。物理性の checks/warnings (soft 上限含む) を validity にマージする。
        prof_full = _extract_profile(g2hists)
        prof_ranges = _profile_ranges(g2hists, radiations, prof_full, histograms)
        prof_report = (
            check_profile_physicality(
                profiles=prof_full, radiations=radiations, ranges=prof_ranges
            )
            if any(prof_full)
            else ValidityReport(passed=True)
        )
        # 負の等方 Mustrain は GSAS が丸めない (記録 Rwp と保存状態は一致) ので revert でなく所見。
        mustrain_warnings = tuple(
            f"{name}={value:.4g} <0: 試料 Lorentzian 幅が負 (装置プロファイルが広すぎるか "
            "Size と縮退) [参考]"
            for name, value in negative_iso_mustrain(_iso_hap_values(gpx))
        )
        rwp_included, included_warnings = _included_rwp(
            g2hists, stage_results[-1].rwp if stage_results else float("inf")
        )
        validity = ValidityReport(
            passed=validity.passed and prof_report.passed,
            checks=validity.checks + prof_report.checks,
            warnings=validity.warnings + prof_report.warnings + mustrain_warnings
            + clamp_warnings + failed_stage_warnings(stage_results) + held_cell_warnings
            + _contact_warnings(g2phases) + included_warnings
            + pre_warnings,
        )
        hist_profile = tuple({k: v for k, (v, _) in d.items()} for d in prof_full)
        # 解放フラグは捨てない (esd の有無とは別の問いに答える — model.py の宣言を参照)。
        hist_profile_refined = tuple({k: bool(r) for k, (_, r) in d.items()} for d in prof_full)
        hist_profile_esd = _profile_esd_map(g2hists)

        # 【final_rwp は常にデータ項】: 拘束の有無で出版値の意味が変わらないようにする
        #   (penalty 込みの値は `final_rwp_penalized` に分けて載せる)。拘束無効時は
        #   `StageResult.rwp` が GSAS 生値そのものなので現行とビット同一。
        final_rwp = stage_results[-1].rwp if stage_results else float("inf")
        final_gof = stage_results[-1].gof if stage_results else float("inf")
        final_rwp_penalized = stage_results[-1].rwp_penalized if stage_results else None
        # 【penalty は最終 gpx から読む】: `final_rwp` / `final_rwp_penalized` は**採用状態**
        #   (revert 後・研磨後) の値なので、penalty も同じ状態から採らなければ 3 つの数字が
        #   別々の状態を指す。最終 gpx の ``Rvals`` は定義上その採用状態そのもの (revert は
        #   スナップショットのファイル復元、研磨は上書き) なので、変数の受け渡しで揃えるより
        #   **構造的に**一致する。⚠ 拘束無効時は `Rvals` を 1 度も読まない (既定経路の非回帰)。
        final_restraint_penalty = _restraint_sum(gpx) if split_penalty else 0.0
        final_nobs = _nobs(gpx) if stage_results else 0
        phase_fractions = _phase_fraction_map(g2phases, g2hists)
        # 出版用の不確かさ: 格子 esd と GSAS 自身が算出した重量分率 (±esd)。共分散が無ければ空へ縮退。
        # 改めて解放した Size は落とし、拘束で一緒に止まった占有率は足す。
        clamped_vars &= _frozen_variables(gpx)
        phase_n_clamped = _phase_n_clamped_map(gpx, g2phases, clamped_vars)
        clamped_vars |= set(held_occupancy_esd)
        cell_esd = _cell_esd_map(g2phases)
        cell_esd, clamped_terms = _mark_clamped_lengths(g2phases, cell_esd, clamped_vars)
        clamped_vars |= clamped_terms
        wt_fracs, wt_frac_esd = _weight_fraction_maps(g2phases, g2hists)
        # 原子パラメータ (FR-318 T7/T11: ラベルキー占有率/Uiso/多重度 + 占有率 esd の 2 状態)。
        atom_maps = _with_held_occupancy_esd(
            _atom_result_maps(g2phases), g2phases, held_occupancy_esd
        )
        micro = _microstructure_maps(g2phases, g2hists)
        phase_n_params = _phase_n_params_map(gpx, g2phases) if stage_results else {}
        resid_tt, resid_int, resid_sig = _extract_residual(g2hists, histograms)

        # 【規定: 全解析で gpx を保存する】: keep_gpx / save_gpx / 既定保存 (ambient 文脈の
        #   run ディレクトリ、無ければデータ隣接) の順位は `plan_output` が正本 — ここに写さない
        #   (写しが実装と食い違い、keep_gpx が黙って捨てられていた: 2026-10-09)。
        gpx_ctx = gpx_context if gpx_context is not None else active_context()
        plan = plan_output(
            [h.data_path for h in histograms],
            keep=keep_gpx,
            gpx_dir=gpx_dir,
            save=save_gpx,
            context=gpx_ctx,
        )
        out_gpx = _save_gpx_artifact(
            gpx,
            str(gpx_path),
            plan,
            histograms=histograms,
            phases=phases,
            rwp=final_rwp,
            gof=final_gof,
            ledger=ledger,
            context=gpx_ctx,
        )

    return AutoRietveldResult(
        stage_results=tuple(stage_results),
        final_rwp=final_rwp,
        final_gof=final_gof,
        refined_cells=refined_cells,
        validity=validity,
        gpx_path=out_gpx,
        n_obs=final_nobs,
        phase_fractions=phase_fractions,
        residual_two_theta=resid_tt,
        residual_intensity=resid_int,
        residual_sigma=resid_sig,
        hist_profile=hist_profile,
        cell_esd=cell_esd,
        phase_weight_fractions=wt_fracs,
        phase_weight_fraction_esd=wt_frac_esd,
        atom_uiso=atom_maps.uiso,
        atom_occupancy=atom_maps.occupancy,
        atom_multiplicity=atom_maps.multiplicity,
        atom_occupancy_esd=atom_maps.occupancy_esd,
        final_rwp_penalized=final_rwp_penalized,
        final_restraint_penalty=final_restraint_penalty,
        undetermined_parameters=undetermined,
        undetermined_exempt=undetermined_exempt,
        # 出版値がどの母数集合の上に載っているか (救済 + 毎段プルーニング + 研磨の総和)。
        frozen_parameters=tuple(sorted(frozen_vars)),
        clamped_parameters=tuple(sorted(clamped_vars)),
        phase_n_params=phase_n_params,
        phase_n_clamped=phase_n_clamped,
        held_cells=tuple(ph.name for ph in g2phases if ph.id in cells_held),
        rwp_included=rwp_included,
        final_polish=final_polish,
        atom_coords=atom_maps.coords,
        atom_coord_esd=atom_maps.coord_esd,
        atom_coord_free_index=atom_maps.coord_free_index,
        atom_uiso_esd=atom_maps.uiso_esd,
        hist_profile_refined=hist_profile_refined,
        hist_profile_esd=hist_profile_esd,
        hap_size=micro[0],
        hap_mustrain=micro[1],
        hap_size_esd=micro[2],
        hap_mustrain_esd=micro[3],
        phase_integrated_intensity=_phase_integrated_intensity(g2phases, g2hists),
        coordinate_freedom_mismatches=_coordinate_freedom_mismatches(g2phases),
        exported_cifs=(
            _export_refined_cifs(g2phases, export_cif_dir, ledger) if export_cif_dir else {}
        ),
        # 退避して**保存できた**ときだけ (= 台帳の `m7_gpx_fallback` と同じ条件)。台帳は呼び出し側に
        #   返らないことがある (② 単発) ので、理由は結果にも載せる (設計 §5)。
        artifact_fallback_reason=plan.fallback_reason if out_gpx else "",
        coord_jitter_axes_moved=int(n_jittered),
        coord_jitter_moved=tuple(jitter_moved),
        coord_jitter_shift=dict(jitter_shift),
        final_covariance=_final_covariance(gpx),
        claim_variables=_claim_variables(g2phases, g2hists),
        reflection_two_theta=_reflection_two_theta(g2hists, histograms),
    )


def _refined_coord_free_labels(ph) -> set[str]:
    """座標の精密化フラグ (``X``) が**立っていない**原子のラベル (= 摂動しない原子)。"""
    general = ph.data["General"]
    _cx, ct, _cs, _cia = general["AtomPtrs"]
    out: set[str] = set()
    for row in ph.data["Atoms"]:
        flags = str(row[ct + 1]) if len(row) > ct + 1 else ""
        if "X" not in flags:
            out.add(str(row[ct - 1]))
    return out


def _coord_constrained_axes(gpx, ph) -> dict[str, set[int]]:
    """座標のシフト (``dAx/dAy/dAz``) が**拘束に入っている**原子 → その軸 (= プローブで摂動しない)。

    - hold (極性原点など): その軸だけ (値が初期値に固定されるので、振ると原点ごと並進した解になる)
    - それ以外 (等値・一次結合): その原子の 3 軸すべて (別々に振ると拘束が結ぶ関係を壊す)

    拘束の変数は `G2VarObj` で、原子はランダム ID (`ranId`) で指す (名前ではない — 読み込み前の str は
    ``?::dAz:?``)。**読めなければ例外** — 黙って「拘束なし」とすると hold した原子を振り、偽の
    「初期値依存」を作る (呼び手のプローブは失敗として扱い、証人を付けない)。
    """
    phase_rid = ph.data["ranId"]
    cia = int(ph.data["General"]["AtomPtrs"][3])
    ct = int(ph.data["General"]["AtomPtrs"][1])
    by_rid = {row[cia + 8]: str(row[ct - 1]) for row in ph.data["Atoms"]}
    constraints = gpx.data["Constraints"]["data"].get("Phase", [])
    out: dict[str, set[int]] = {}
    for item in constraints:
        kind = item[-1] if item and isinstance(item[-1], str) else ""
        for term in item:
            if not isinstance(term, (list, tuple)) or len(term) < 2:
                continue
            var = term[1]
            name = str(getattr(var, "name", ""))
            if (
                getattr(var, "phase", None) == phase_rid
                and name in ("dAx", "dAy", "dAz")
                and getattr(var, "atom", None) in by_rid
            ):
                axes = out.setdefault(by_rid[var.atom], set())
                axes.update({"xyz".index(name[-1])} if kind == "h" else {0, 1, 2})
    return out


@with_blas_threads
def posthoc_shift_esd(
    gpx_path: str, *, cycles: int = 1, blas_threads: int | None = None, save: bool = True
) -> float | None:
    """保存した最終 gpx の**写し**で ``cycles`` サイクルだけ精密化し直し、最終サイクルの ``max |shift|/esd`` を返す
    (fit-then-judge P0 §1.2 の事後の収束検査)。

    フラグは変えない。経路ごとの収束判定と違い、**全アームの最終状態に同じ物差しを当てる**ためのもの (テンプレートだけが
    自前の収束確認を持つ非対称を消す)。保存した成果物は書き換えない。共分散が無ければ None。精密化の失敗は
    `RefinementFailedError` として送出する (呼び手が「未収束 = 失敗」に畳む)。

    :param save: **規定どおり成果物を残す** (2026-08-20「全解析で保存する」)。元の gpx の隣に ``<元の名前>.posthoc.gpx``
        (既にあれば連番) を書き、索引にも載せる。精密化が失敗したときも残す (検査に落ちた理由を検算できるように)。
        保存の失敗で検査を落とさない
    """
    if cycles < 1:
        raise ValueError(f"cycles は 1 以上です: {cycles!r}")
    g2sc = _g2sc()
    with tempfile.TemporaryDirectory(prefix="tsumugin-posthoc-") as tmp:
        copy = Path(tmp) / "posthoc.gpx"
        shutil.copyfile(gpx_path, copy)
        gpx = g2sc.G2Project(gpxfile=str(copy))
        gpx.data["Controls"]["data"]["max cyc"] = int(cycles)
        value = None
        try:
            # 回し直さない: 箱の外へ出た変数を凍結すると、発散している変数のシフトが検査から消える
            _refine_with_retry(gpx)
            value = read_diagnostics(gpx).max_shift_esd
        finally:
            if save:
                _keep_posthoc_artifact(gpx, copy, Path(gpx_path), value)
    return None if value is None else float(value)


def _keep_posthoc_artifact(gpx, copy: Path, src: Path, max_shift_esd: "float | None") -> None:
    """事後検査の写しを元の gpx の隣へ残し、索引に載せる。失敗しても検査は落とさない。"""
    try:
        gpx.save()
        target = _unique_path(src.parent, f"{src.stem}.posthoc", ".gpx")
        shutil.copyfile(copy, target)
        source_rows = [
            row for row in read_manifest(str(src.parent))
            if Path(str(row.get("path", ""))).name == src.name
        ]
        data_paths = tuple(source_rows[-1].get("data_paths", ())) if source_rows else ()
        phases = tuple(str(x) for x in source_rows[-1].get("phases", ())) if source_rows else ()
        rwp, gof = None, None
        if max_shift_esd is not None:
            # 精密化が失敗した写しの Covariance は元の fit のまま — その R 値を事後検査の値として載せない
            try:
                rwp, gof, _nvar = _rvals(gpx)
            except Exception:  # noqa: BLE001
                rwp, gof = None, None
        _record_artifact(
            str(src.parent),
            ManifestEntry(
                path=str(target), role="posthoc", label="posthoc", index=None,
                data_paths=tuple(str(d) for d in data_paths), phases=phases, rwp=rwp, gof=gof,
                extra={"source_gpx": str(src), "max_shift_esd": max_shift_esd},
            ),
        )
    except Exception as exc:  # noqa: BLE001 — 保存の失敗で事後検査を落とさない (検査の値は呼び手へ返る)
        # 黙って保存を諦めない (規定 2026-08-20) — 値は返すが、残せなかったことは警告で知らせる
        warnings.warn(f"事後検査の成果物を保存できない: {type(exc).__name__}: {exc}"[:300], RuntimeWarning, stacklevel=2)


@with_blas_threads
def probe_from_gpx(
    gpx_path: str,
    *,
    cell_frac: float,
    coord_jitter_ang: float,
    sign: int,
    seed: int = 0,
    max_cyc: int = 12,
    blas_threads: int | None = None,
    save: bool = True,
    clamped: "Sequence[str]" = (),
) -> AutoRietveldResult:
    """保存した精密化済み gpx から開始し、解放されているパラメータだけを摂動して精密化し直す
    (fit-then-judge P1-1B, proposal §4.5 の初期値プローブ)。

    `run_auto_rietveld` は毎回 CIF から組み立てるので「最終状態の近く」から始められない。本関数は gpx を
    一時ディレクトリへ**複製して**開き (保存した成果物は書き換えない)、**その時点で精密化フラグが立っている**
    格子 (varyList に A 項がある相) の a,b,c を ``1 + sign·cell_frac`` 倍、座標フラグ ``X`` が立っている原子の
    対称性が自由な軸 (拘束に入った座標は除く — `_coord_constrained_axes`) を**大きさ ``coord_jitter_ang`` Å・
    向きは乱数 (sign で反転)** で動かし、フラグを変えずに精密化する (一様乱数だと一致の許容幅より小さい変位が
    混ざり「戻った」が空虚になる)。結束した座標は組ごと動かし、最も大きく動く軸がちょうど ``coord_jitter_ang`` Å。
    動かした座標は結果の ``coord_jitter_moved``、軸ごとの実際の変位は ``coord_jitter_shift``。
    凍結した値を振らない (振ると摂動値がそのまま最終値になり、偽の「割れ」になる — PR #226 と同じ理由)。
    格子の一部の軸だけが凍結している相は、残りの軸だけを振る。

    結果は値の比較 (`agreement.parameter_agreements`) に要るフィールドだけを持つ `AutoRietveldResult`
    (段は 1 つ ``probe``)。精密化の失敗は `RefinementFailedError` として送出する (呼び手が「回らなかった
    = 証人なし」に畳む — 「戻った」とは数えない)。

    :param sign: 格子の摂動の向き (+1 / -1)。±δ の 2 開始点で使う
    :param save: **規定どおり成果物を残す** (2026-08-20「全解析で保存する」)。元の gpx と同じディレクトリに
        ``<元の名前>.probe-plus.gpx`` / ``.probe-minus.gpx`` (既にあれば連番) を書き、結果の ``gpx_path`` に載せる。
        書けなくてもプローブは落とさない (``gpx_path`` が空)
    :param clamped: 元の fit の ``clamped_parameters``。上下限の凍結は gpx に残るのでプローブでも動かない。
        gpx からは剪定の凍結と区別できないため呼び手が渡し、結果の ``clamped_parameters`` と esd に引き継ぐ
    """
    if sign not in (1, -1):
        raise ValueError(f"sign は +1 か -1 です: {sign!r}")
    if not (math.isfinite(cell_frac) and cell_frac >= 0.0):
        raise ValueError(f"cell_frac は 0 以上の有限値です: {cell_frac!r}")
    g2sc = _g2sc()
    with tempfile.TemporaryDirectory(prefix="tsumugin-probe-") as tmp:
        copy = Path(tmp) / "probe.gpx"
        shutil.copyfile(gpx_path, copy)
        gpx = g2sc.G2Project(gpxfile=str(copy))
        g2phases, g2hists = gpx.phases(), gpx.histograms()
        moved_cells: list[str] = []
        if cell_frac > 0.0:
            stopped = _frozen_variables(gpx) | set(clamped)
            for ph in g2phases:
                if _cell_was_refined(ph):
                    held = _held_lengths(ph, stopped)
                    f = 1.0 + sign * cell_frac
                    _perturb_initial_cell(ph, tuple(1.0 if i in held else f for i in range(3)))
                    moved_cells.append(ph.name)
        n_axes = 0
        moved: list[str] = []
        shifts: dict[str, float] = {}
        if coord_jitter_ang > 0.0:
            n_axes = _apply_coord_jitter(
                g2phases, {ph.name: coord_jitter_ang for ph in g2phases}, seed,
                frozen={ph.name: tuple(sorted(_refined_coord_free_labels(ph))) for ph in g2phases},
                frozen_axes={ph.name: _coord_constrained_axes(gpx, ph) for ph in g2phases},
                fixed_magnitude=True, sign=sign, moved=moved, shifts=shifts,
            )
        gpx.data["Controls"]["data"]["max cyc"] = max_cyc
        clamps = _ClampLog()
        _refine_once(gpx, None, clamps)
        rwp, gof, nvar = _rvals(gpx)
        g2phases, g2hists = gpx.phases(), gpx.histograms()
        refined_cells, _uiso, _occ = _extract_state(g2phases)
        atom_maps = _with_held_occupancy_esd(
            _atom_result_maps(g2phases), g2phases, clamps.held_occupancy_esd
        )
        micro = _microstructure_maps(g2phases, g2hists)
        wt_fracs, wt_frac_esd = _weight_fraction_maps(g2phases, g2hists)
        prof_full = _extract_profile(g2hists)
        varied = {str(v) for v in gpx.data["Covariance"]["data"].get("varyList") or ()}
        clamped_vars = clamps.variables | set(clamps.held_occupancy_esd) | (set(clamped) - varied)
        probe_cell_esd, clamped_terms = _mark_clamped_lengths(
            g2phases, _cell_esd_map(g2phases), clamped_vars
        )
        result = AutoRietveldResult(
            stage_results=(
                StageResult(
                    "probe", rwp, gof, nvar, _converged(gpx),
                    note=f"sign={sign} cell_frac={cell_frac} coord_jitter_ang={coord_jitter_ang}"
                    f" cells={moved_cells} axes={n_axes}"
                    + "".join(f"; {extra}" for extra in clamps.notes()),
                ),
            ),
            final_rwp=rwp,
            final_gof=gof,
            refined_cells=refined_cells,
            validity=ValidityReport(passed=True),
            n_obs=_nobs(gpx),
            cell_esd=probe_cell_esd,
            clamped_parameters=tuple(sorted(clamped_vars | clamped_terms)),
            phase_weight_fractions=wt_fracs,
            phase_weight_fraction_esd=wt_frac_esd,
            atom_uiso=atom_maps.uiso,
            atom_occupancy=atom_maps.occupancy,
            atom_multiplicity=atom_maps.multiplicity,
            atom_occupancy_esd=atom_maps.occupancy_esd,
            atom_coords=atom_maps.coords,
            atom_coord_esd=atom_maps.coord_esd,
            atom_coord_free_index=atom_maps.coord_free_index,
            atom_uiso_esd=atom_maps.uiso_esd,
            hist_profile=tuple({k: v for k, (v, _) in d.items()} for d in prof_full),
            hist_profile_refined=tuple({k: bool(r) for k, (_, r) in d.items()} for d in prof_full),
            hist_profile_esd=_profile_esd_map(g2hists),
            hap_size=micro[0],
            hap_mustrain=micro[1],
            hap_size_esd=micro[2],
            hap_mustrain_esd=micro[3],
            coord_jitter_axes_moved=int(n_axes),
            coord_jitter_moved=tuple(moved),
            coord_jitter_shift=dict(shifts),
            final_covariance=_final_covariance(gpx),
        )
        if save:
            # 【プローブの fit も残す (規定 2026-08-20)】: 割れた・戻らなかった判定の根拠の fit を検算できる
            #   ようにする。元の gpx の隣に、上書きせず書く。
            try:
                gpx.save()
                src = Path(gpx_path)
                target = _unique_path(
                    src.parent, f"{src.stem}.probe-{'plus' if sign > 0 else 'minus'}", ".gpx"
                )
                shutil.copyfile(copy, target)
                result = _dc_replace(result, gpx_path=str(target))
                # 索引 (manifest.jsonl) にも載せる — 「全部保存する」は「後から探せる」まで (gpxstore)
                # データは元の fit の索引の行から引く (どのデータの精密化かを 1 行で残す — gpxstore)
                source_rows = [
                    row for row in read_manifest(str(src.parent))
                    if Path(str(row.get("path", ""))).name == src.name
                ]
                data_paths = tuple(source_rows[-1].get("data_paths", ())) if source_rows else ()
                _record_artifact(
                    str(src.parent),
                    ManifestEntry(
                        path=str(target), role="probe", label="plus" if sign > 0 else "minus",
                        index=None, data_paths=tuple(str(d) for d in data_paths),
                        phases=tuple(result.refined_cells), rwp=rwp, gof=gof,
                        extra={"source_gpx": str(src)},
                    ),
                )
            except Exception as exc:  # noqa: BLE001 — 保存の失敗でプローブを落とさない
                # 黙って保存を諦めない: 成果物の理由の欄 (`artifact_fallback_reason`) に残す (gpx_path は空)
                result = _dc_replace(
                    result, gpx_path="",
                    artifact_fallback_reason=f"プローブの成果物を保存できない: {type(exc).__name__}: {exc}"[:300],
                )
    return result


def _final_covariance(gpx) -> "CovarianceRecord | None":
    """最終段の共分散の記録 (fit-then-judge P1-1A。観測のみ — 失敗はフィットを落とさず None)。"""
    try:
        return read_covariance_record(gpx)
    except Exception:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
        return None


def _claim_variables(g2phases, g2hists) -> "dict[str, tuple[str, ...]] | None":
    """値のキー → 依存する GSAS 変数名 (fit-then-judge P1-1A。観測のみ)。"""
    from .claim_variables import HistogramVariables, PhaseVariables, claim_variable_names

    try:
        phases = [
            PhaseVariables(
                name=ph.name, pid=int(ph.id),
                labels=tuple(atom_labels(ph.data["Atoms"], ph.data["General"]["AtomPtrs"])),
                cell=_phase_cell(ph),
            )
            for ph in g2phases
        ]
        hists = []
        for i, h in enumerate(g2hists):
            inst = h.data["Instrument Parameters"][0]
            keys = tuple(k for k in _PROFILE_INTROSPECT_KEYS if k in inst)
            hists.append(HistogramVariables(index=i, hid=int(h.id), profile_keys=keys))
        return claim_variable_names(phases, hists)
    except Exception:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
        return None


def _phase_cell(ph) -> "tuple[float, float, float, float, float, float] | None":
    """相の今の格子 (a,b,c,α,β,γ)。読めなければ None (格子の各軸は全項に依存させる側へ)。"""
    try:
        cell = ph.get_cell()
        return tuple(float(cell[k]) for k in (  # type: ignore[return-value]
            "length_a", "length_b", "length_c", "angle_alpha", "angle_beta", "angle_gamma",
        ))
    except Exception:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
        return None


def _reflection_two_theta(g2hists, histograms) -> "tuple[float, ...] | None":
    """先頭ヒストグラムの全相の計算反射の 2θ (精密化範囲内・昇順。fit-then-judge P1-1A)。

    Kα1+Kα2 の装置 (``Lam1``/``Lam2``) では Kα2 の位置も含める。
    GSAS の粉末の反射リストは列 5 が位置 (2θ、超空間群は 1 つずれる)。反射リストが 1 本も
    取れないときは None (= 計測していない)。範囲は `HistogramSpec.two_theta_limits` (無ければ全域)。
    """
    if not g2hists:
        return None
    try:
        refl = g2hists[0].reflections() or {}
    except Exception:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
        return None
    lim = histograms[0].two_theta_limits if histograms else None
    raw: list[float] = []
    seen = False
    for entry in refl.values():
        try:
            reflist = entry.get("RefList")
            if reflist is None or len(reflist) == 0:
                continue
            col = 6 if entry.get("Super", False) else 5
            seen = True
            raw.extend(float(row[col]) for row in reflist)
        except Exception:  # noqa: BLE001 — 想定外の形はその相だけ飛ばす
            continue
    if not seen:
        return None
    # 【Kα2 も計算反射】: GSAS の反射リストは Kα1 の位置だけを持つ。Kα1+Kα2 の装置では高角で Kα2 が
    #   Kα1 から数 FWHM 離れ、その合わなさが「反射から離れた残差」= 欠落相に見える。
    try:
        inst = g2hists[0].data["Instrument Parameters"][0]
        if "Lam1" in inst and "Lam2" in inst:
            from .claim_variables import kalpha2_positions

            raw.extend(kalpha2_positions(raw, float(inst["Lam1"][1]), float(inst["Lam2"][1])))
    except Exception:  # noqa: BLE001 — 観測の失敗でフィットを落とさない (Kα2 なしで続ける)
        pass
    positions = [
        p for p in raw
        if math.isfinite(p) and (lim is None or lim[0] <= p <= lim[1])
    ]
    return tuple(sorted(positions))


def _coordinate_freedom_mismatches(
    g2phases, getcsxinel=None, sytsym=None
) -> dict[str, tuple[tuple[str, str, str], ...]]:
    """原子行の site symmetry と、座標から再計算した site symmetry の自由度の食い違い (P1a)。

    比べるのは `GetCSxinel` の**独立変数の番号の並びと係数** (自由な軸・結合・符号・倍率) —
    記号の字面が違っても両方が同じなら食い違いではない。原子行を解釈できない原子 (engine が黙って凍結する
    当の病理) は食い違いとして出す。再計算に失敗した原子は ``"?"`` で出す (捏造しない)。

    :param getcsxinel: / :param sytsym: テスト注入用 (None なら GSAS-II)。
    """
    if getcsxinel is None or sytsym is None:
        from GSASII import GSASIIspc as G2spc

        getcsxinel = getcsxinel or G2spc.GetCSxinel
        sytsym = sytsym or G2spc.SytSym

    def pattern(sym: str) -> "tuple[tuple[int, ...], tuple[float, ...]] | None":
        # 独立変数の番号だけでなく係数 (符号・倍率) も比べる — "X X Z" と "X -X Z"、
        # "X 2X 0" と "2X X 0" は番号の並びが同じでも別の拘束。
        try:
            xid, xcoef = getcsxinel(sym)[:2]
            return tuple(int(v) for v in xid), tuple(round(float(c), 9) for c in xcoef)
        except Exception:  # noqa: BLE001 — 解釈できない = 食い違いとして出す
            return None

    out: dict[str, tuple[tuple[str, str, str], ...]] = {}
    for ph in g2phases:
        general = ph.data["General"]
        cx, ct, cs, cia = general["AtomPtrs"]
        found: list[tuple[str, str, str]] = []
        for row in ph.data["Atoms"]:
            label = str(row[ct - 1])
            row_sym = str(row[cs]).strip()
            try:
                recomputed = str(sytsym(row[cx : cx + 3], general["SGData"])[0]).strip()
            except Exception:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
                found.append((label, row_sym, "?"))
                continue
            row_pattern = pattern(row_sym)
            if row_pattern is None or row_pattern != pattern(recomputed):
                found.append((label, row_sym, recomputed))
        if found:
            out[ph.name] = tuple(found)
    return out


def _export_refined_cifs(g2phases, directory: str, ledger) -> dict[str, str]:
    """相ごとに精密化後の CIF を書き出す (fit-then-judge P1a)。失敗は ledger に残して続ける。"""
    out_dir = Path(directory)
    exported: dict[str, str] = {}
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001 — ディレクトリが作れなくてもフィットは落とさない
        ledger.append("m7_cif_export_error", {"phase": None, "error": repr(exc)[:200]})
        return exported
    for ph in g2phases:
        tmp: Path | None = None
        try:
            path = _unique_path(out_dir, ph.name, ".cif")
            # 一時ファイルに書いてから改名する (書きかけの CIF を正規の名前で残さない)
            tmp = path.with_name(path.name + ".partial")
            ph.export_CIF(str(tmp))
            tmp.replace(path)
            exported[ph.name] = str(path)
        except Exception as exc:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
            ledger.append("m7_cif_export_error", {"phase": ph.name, "error": repr(exc)[:200]})
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
    return exported


def _integrated_intensity(reflist, super_: bool = False) -> float:
    """反射リスト 1 本の Σ Fc²·Icorr (列 9/11、超空間群は 1 つずれる)。空なら 0.0。"""
    import numpy as np

    arr = np.asarray(reflist, dtype=float)
    if arr.size == 0:
        return 0.0
    im = 1 if super_ else 0
    return float(np.sum(arr[:, 9 + im] * arr[:, 11 + im]))


def _phase_integrated_intensity(g2phases, g2hists) -> dict[str, tuple[float | None, ...]]:
    """相名 → ヒストグラム索引順の積分計算強度 Σ Fc²·Icorr (fit-then-judge P1a)。

    最終状態の反射リスト (`G2PwdrData.reflections()`) から読む。その相がヒストグラムに
    無い・反射リストが無い/空・想定外の形のときは None (0.0 を捏造しない)。観測のみ。
    """
    out: dict[str, list[float | None]] = {ph.name: [] for ph in g2phases}
    for hist in g2hists:
        try:
            refl = hist.reflections() or {}
        except Exception:  # noqa: BLE001 — 観測の失敗でフィットを落とさない
            refl = {}
        for ph in g2phases:
            try:
                entry = refl.get(ph.name)
                reflist = entry.get("RefList") if entry else None
                # 空の反射リストは「未計算」(GSAS は計算前に [] を置く) — 0.0 を捏造しない。
                if reflist is None or len(reflist) == 0:
                    out[ph.name].append(None)
                    continue
                value = _integrated_intensity(reflist, bool(entry.get("Super", False)))
            except Exception:  # noqa: BLE001 — 想定外の形でも既定経路の最後で落とさない
                out[ph.name].append(None)
                continue
            out[ph.name].append(value if math.isfinite(value) else None)
    return {name: tuple(vals) for name, vals in out.items()}


def _extract_residual(
    g2hists, histograms
) -> tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]]:
    """先頭ヒストグラムの (2θ, Yobs−Ycalc, σ) を精密化レンジ内で返す (残差 S/N 判定用)。

    GSAS の getdata('Residual')=obs−calc、getdata('yweight')=1/σ² (計数統計の重み)。σ=1/√weight。
    レンジ外は calc=0 で残差=obs の偽ピークになるため two_theta_limits でマスクする。取得不能
    (getdata 失敗) は空タプルに縮退。numpy 不使用。
    """
    if not g2hists:
        return (), (), ()
    try:
        h0 = g2hists[0]
        xs = list(h0.getdata("x"))
        resid = list(h0.getdata("Residual"))
        weights = list(h0.getdata("yweight"))
    except Exception:
        return (), (), ()
    lim = histograms[0].two_theta_limits if histograms else None
    out_x: list[float] = []
    out_r: list[float] = []
    out_s: list[float] = []
    for xi, ri, wi in zip(xs, resid, weights):
        fx = float(xi)
        if lim is not None and not (lim[0] <= fx <= lim[1]):
            continue
        out_x.append(fx)
        out_r.append(float(ri))
        fw = float(wi)
        out_s.append((1.0 / math.sqrt(fw)) if fw > 0 else float("inf"))
    return tuple(out_x), tuple(out_r), tuple(out_s)


#: ジオメトリ別の GSAS Sample Parameters ``Type`` と、その分岐で使われるパラメータ既定値。
#: 値は GSAS-II 自身の初期化 (`GSASIIfiles.py` の ``Sample.update({...})``) と同一にする。
_SAMPLE_GEOMETRY: dict[Geometry, tuple[str, tuple[str, ...]]] = {
    Geometry.BRAGG_BRENTANO: (
        "Bragg-Brentano",
        ("Shift", "Transparency", "SurfRoughA", "SurfRoughB"),
    ),
    Geometry.DEBYE_SCHERRER: ("Debye-Scherrer", ("Absorption", "DisplaceX", "DisplaceY")),
}


def _apply_sample_geometry(hist, geometry: Geometry) -> None:
    """``HistogramSpec.geometry`` を GSAS の Sample Parameters ``Type`` に反映する。

    **宣言したジオメトリを正とする**。GSAS-II は ``Type`` を装置パラメータファイルから推定し
    (`GSASIIfiles.py`: ``Lam1`` があれば Bragg-Brentano、無ければ Debye-Scherrer)、Kα1 単色の
    instprm を使う実験室 X 線は反射光学系でも ``Debye-Scherrer`` になる。その状態で
    ``recipe._GEOMETRY_DISPLACEMENT`` の ``Shift`` を解放しようとすると
    ``ValueError('Unknown refinement parameter, Shift')`` で ``cell+displacement`` 段ごと
    revert され、**格子が一度も精密化されない**まま完走する (CaTeO3 M9 実データで発生)。

    ``Type`` はキー集合の問題ではない — `GSASIIstrIO` は ``Type`` で**変数にできる試料
    パラメータ**を選び、`GSASIIstrMath` は ``Type`` で**ピーク位置の補正式**を選ぶ
    (Bragg: ``Shift``/``Transparency`` · Debye: ``DisplaceX``/``DisplaceY``)。よって不足キーを
    足すだけでは変数にすらならず、無言で何も精密化しない状態が残る。

    既存の値は上書きしない (欠けているキーを補うだけ — GSAS 自身の ``Sample.update`` と同じ
    加算的な流儀)。他方のジオメトリのキーも消さない: どちらを使うかは ``Type`` だけが決める。
    """
    spec = _SAMPLE_GEOMETRY.get(geometry)
    if spec is None:
        return
    sample_type, keys = spec
    try:
        sample = hist.data["Sample Parameters"]
    except (KeyError, TypeError, AttributeError):
        return  # 想定外の形は fail open (精密化全体を落とさない)
    sample["Type"] = sample_type
    for key in keys:
        if key not in sample:
            sample[key] = [0.0, False]


def _data_fmthint(h: HistogramSpec) -> str:
    """HistogramSpec.data_format を GSAS-II importer ヒントへ写像する。"""
    return {
        "GSAS": "GSAS",
        "FXYE": "GSAS",  # .fxye も GSAS powder importer が読む
        "XYE": "xye",
        "XRDML": "Panalytical",  # Panalytical xrdml (xml) importer (実験室 X 線 in situ)
    }.get(h.data_format, "GSAS")
