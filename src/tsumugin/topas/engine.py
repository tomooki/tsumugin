"""TOPAS 段階解放エンジン (M12 T8)。

`autorietveld.engine.run_auto_rietveld` と**同一の入出力契約**を持つ兵行実装。既存の消費側
(`insitu` / `refine_loop` / `mcp` / `search` / `multistart` / `backend_adapter`) はすべて
``runner: Callable[..., AutoRietveldResult]`` を注入する設計なので、同じ形の関数を用意すれば
そのまま差し替えられる。

**段の間の値の持ち越し** (#218): 受理した段の ``.out`` (精密化値を埋め込んだ INP) から値を
読み戻し (`topas.carry`)、次段はその値から始める。GSAS 経路で gpx が値を持ち越すのと同じ
意味にするためで、以前は毎段 CIF の出発値から描き直していた (段階解放が「累積フラグで
出発値から解き直す」になっていた)。

**revert の実現**: GSAS 経路は ``.gpx`` をファイルコピーして復元するが、TOPAS では
**文書がそのまま状態** (解放フラグ + 持ち越した精密化値) なので、悪化した段は「その段を
適用する前の `TopasDocument` に戻す」だけでよい — これで**直前に受理した段の値**へ戻る
(追記型・上書きなし = P2 と整合)。

**失敗の扱い**: ``TopasRunError`` は例外のまま上げず ``rwp=inf`` に縮退させ、既存の
「悪化した段は revert」経路に載せる (不変条件「バックエンドの失敗は例外でなく chi2=inf に変換」)。
"""

from __future__ import annotations

import math
import os
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Iterator, Mapping, Sequence

import numpy as np

from ..autorietveld.atomrows import coord_esd_state
from ..autorietveld.model import (
    AutoRietveldResult,
    CoordEsd,
    CoordTriple,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    SPHERICAL_HARMONIC_ORIGINS,
    RefinementStage,
    StageResult,
    ValidityReport,
)
from ..autorietveld.stagepolicy import (
    StageMetrics,
    check_freeze_threshold,
    decide_stage,
    failed_stage_warnings,
    revert_reason,
    should_refine_cell,
)
from ..errors import TopasInputError, TopasRunError, TsumuginError
from ..gpxstore import (
    ArtifactPlan,
    GpxContext,
    ManifestEntry,
    active_context,
    plan_output,
    would_save,
)
from ..gpxstore import record_artifact as _record_artifact
from ..store import Ledger
from .carry import carry_refined_values
from .cell_layers import (
    apply_cell_layers,
    cell_displacement_reference_warnings,
    cell_displacements_from_records,
    check_cell_layer_specs,
    check_cell_layer_stages,
)
from .driver import run_tc
from .finalize import (
    FALSE_MINIMUM_LABEL,
    OCCUPANCY_ADP_CORRELATION,
    RETEST_PREFIX,
    cell_drift_warnings,
    occupancy_adp_correlations,
    reset_peak_shape,
    retest_stages,
    size_strain_warnings,
)
from .fitrange import restricted_limits
from .flags import (
    _CELL_DISPLACEMENT,
    apply_stage,
    check_stage_flags,
    drop_redundant_heavy_coords,
    free_cell_axes,
)
from .inp import (
    DEFAULT_SCALE,
    Param,
    PhaseHistogramTerms,
    TopasDocument,
    TopasPhase,
    _slug,
    phase_param_prefix,
    scale_param_name,
)
from .instrument import (
    check_histogram_specs_supported,
    histogram_to_topas,
    read_instrument,
    tchz_gaussian_width_sq_min,
    tchz_values,
    tchz_width_sq_tolerance,
)
from .parse import (
    TopasRecords,
    correlations_from_out,
    limit_hits_from_out,
    parse_out_metrics,
    parse_records,
    phase_refined_counts_from_out,
    refined_values_from_out,
)
from .result_export import (
    collect_pattern_outputs,
    discard_pattern_outputs,
    export_refined_cifs,
    is_fixed_zero_line,
    is_own_output,
    profile_maps,
    source_symops,
    width_size_bounds_nm,
    with_pattern_outputs,
)
from .structure import (
    BEQ_PER_UISO,
    check_phase_spec_supported,
    structure_to_topas_phase,
)
from .witness import WitnessInputs, witness_inputs_from_files

__all__ = ["run_topas_rietveld"]

_BACKEND = "topas"


def _phase_symops_for_po_check(space_group: str, symops: "tuple[str, ...]") -> "tuple[str, ...]":
    """選択配向の系統 (y/k) の判定に使う対称操作 (#287)。

    **tc.exe と同じ供給元を優先する**: tc.exe は INP の ``space_group`` (記号) から ``Sg/<sg>.sg`` を
    引いて項の系統を決める — CIF の操作と記号が食い違う CIF では、CIF 側で判定すると tc.exe と
    逆の答えになりうる。キャッシュに無ければ相の対称操作 (CIF 由来、または補完済み) で判定する
    (矛盾の無い CIF ならどちらでも同じ答え — Laue 群は設定・原点選択で変わらない)。

    **意図した代償**: ``Sg/`` は実行のたびに育つキャッシュなので、記号と操作が立方晶か否かで
    食い違う (=壊れた) CIF に限り、答えがキャッシュの有無で変わりうる (NFR-102)。そうした CIF は
    キャッシュがあれば tc.exe と同じ答えで止め、無ければ CIF の操作で判定する — どちらでも
    「tc.exe が原因不明で落ちる」よりは前進なので、tc.exe との一致を優先した (#287 成立条件 2)。
    """
    from . import symmetry

    return symmetry.read_sg_symops(space_group) or symops


def _check_po_harmonic_family(spec: PhaseSpec, space_group: str, symops: "tuple[str, ...]") -> None:
    """固定の選択配向の項の系統 (y/k) が相の Laue 群と合うか、**tc.exe を起動する前に**確かめる (#287)。

    TOPAS は ``PO_Spherical_Harmonics`` の項を Laue 群で書き分ける (実 tc.exe の ``.out``, 実測):
    立方晶 (m-3, m-3m) は立方調和 ``k00``/``k41``/…、それ以外は球面調和 ``y00``/``y20``/…。
    合わない系統を固定値で張ると tc.exe が ``Abnormal program termination`` で落ち、原因の
    分からない `TopasRunError` になる。

    - 係数が空の固定 (立方晶の 2 次) は行を張らない (`seed_fixed_values`) ので対象外
    - 対称操作が取れず判定できない相は素通し (判定できないものを拒否しない)

    :raises InvalidPhaseSpecError: 系統が相の Laue 群と合わないとき
    """
    from ..errors import InvalidPhaseSpecError
    from ..site_symmetry import is_cubic_symmetry

    fixed = spec.fixed_preferred_orientation
    if fixed is None or not fixed.coefficients:
        return  # 固定が無い相では Sg/ も読まない (フレームごと・相ごとに呼ばれる)
    cubic = is_cubic_symmetry(_phase_symops_for_po_check(space_group, symops))
    if cubic is None:
        return
    expected = "k" if cubic else "y"
    names = sorted(fixed.coefficients)
    if {name[0] for name in names} == {expected}:
        return
    laue = "立方晶 (m-3 / m-3m) — 立方調和 k41, k61 …" if cubic else "立方晶以外 — 球面調和 y20, y22p …"
    raise InvalidPhaseSpecError(
        f"相 {spec.phase_name!r} の固定の選択配向 (fixed_preferred_orientation) の項 {names} は、"
        f"相の Laue 群 [{laue}] の系統 ({expected} 系) と合いません (TOPAS はこのまま渡すと "
        f"tc.exe が異常終了します)。代表フレームが別の相・多形 (空間群の違う相) でないか、相の空間群を"
        f"差し替えた後に古い固定値を使っていないかを確かめてください。係数は同じ相の精密化結果の "
        f"preferred_orientation をそのまま渡します。"
    )


def _build_document(
    histograms: Sequence[HistogramSpec],
    phases: Sequence[PhaseSpec],
    workdir: Path,
    *,
    background_coeffs: int,
    max_cyc: int,
    seed_profile: bool = True,
) -> TopasDocument:
    """入力仕様から初期 (何も解放していない) 文書を組む。"""
    from ..autorietveld.cif_normalize import read_structure_cif

    from ..site_symmetry import orbit_size

    topas_phases = []
    for spec in phases:
        structure = read_structure_cif(spec.structure_path)
        # 【対称操作の確保】: CIF が対称操作を持たないと座標を一切解放できない
        #   (判定できないものは触らない方針)。TOPAS は空間群を sgcom6 で展開して
        #   Sg/<sg>.sg に一般位置を書くので、そこから補完する (権威的な供給元)。
        #   書き出す CIF (#294) と同じ供給元 (`result_export.source_symops`)。
        sg, symops = source_symops(structure)
        _check_po_harmonic_family(spec, sg, symops)
        phase = structure_to_topas_phase(
            structure, spec.phase_name, spec=spec, symops=symops, space_group=sg
        )
        # 【多重度は対称操作の軌道から】 (FR-318 の x = Σ occ·mult/Z): TOPAS は原子行に多重度を
        #   持たない。座標は特殊位置へ吸着済みの値 (`_site`) で数える。
        topas_phases.append(phase.with_updates(site_multiplicity={
            site.label: float(orbit_size(symops, (site.x.value, site.y.value, site.z.value)))
            for site in phase.sites
        }))
    from .instrument import tchz_line

    topas_hists = []
    for i, hist in enumerate(histograms):
        converted = histogram_to_topas(
            hist,
            workdir=workdir,
            index=i,
            background_coeffs=background_coeffs,
            seed_profile=seed_profile,
        )
        if hist.radiation.is_tof:
            # TOF も**相ごと**にピーク形状を持つ (幅が d 依存なので相の微細構造で変わる)。
            from .instrument import read_instrument, tof_peak_type

            spec = read_instrument(hist.instrument_path)
            difc = spec.difc or 0.0
            # 【α/β は装置ファイルから写す】: 捨てると汎用初期値のピーク形状になり、
            #   **ピークはどこかに立つので tc.exe は正常終了し Rwp だけが悪い** (#179)。
            coeffs = spec.profile or {}
            converted = converted.with_updates(
                phase_terms={
                    phase.phase_name: PhaseHistogramTerms(
                        peak_type=tof_peak_type(
                            i,
                            difc=difc,
                            phase_key=_slug(phase.phase_name),
                            alpha=coeffs.get("alpha"),
                            beta0=coeffs.get("beta-0"),
                            beta1=coeffs.get("beta-1"),
                            beta_q=coeffs.get("beta-q"),
                        )
                    )
                    for phase in topas_phases
                }
            )
        else:
            # ピーク形状は**相ごと**に str ブロックへ置く (xdd 直下では TOPAS が解決できない)。
            # 名前も相ごとに分ける — TOPAS のパラメータ名は大域なので、多相で同名を複数の
            # str ブロックへ宣言すると衝突する (全相が 1 つの形状を共有してしまう)。
            converted = converted.with_updates(
                phase_terms={
                    phase.phase_name: PhaseHistogramTerms(
                        peak_type=tchz_line(
                            i,
                            converted.profile_seed,
                            phase_key=_slug(phase.phase_name),
                        )
                    )
                    for phase in topas_phases
                }
            )
        topas_hists.append(converted)
    # 【系列で固定する相の量】 (#249): 選択配向・結晶子サイズを精密化の前に固定値で張る。
    from .flags import seed_fixed_values

    topas_hists = seed_fixed_values(topas_hists, topas_phases)
    return TopasDocument(
        histograms=tuple(topas_hists),
        phases=tuple(topas_phases),
        max_iterations=max(int(max_cyc), 1) * 100,
        results_path="results.txt",
    )


def _wavelengths(histograms: Sequence[HistogramSpec]) -> "list[float | None]":
    """ヒストグラムごとの波長 [Å] (層の µ を構造から解くのに使う)。TOF・層を持たないものは None。"""
    from .instrument import read_instrument

    out: "list[float | None]" = []
    for spec in histograms:
        if spec.cell_layers is None or spec.radiation.is_tof:
            out.append(None)
            continue
        out.append(read_instrument(spec.instrument_path).lam1)
    return out


def _per_histogram_rwp(results_text: str) -> "dict[int, float]":
    """ヒストグラム索引 → その ``xdd`` だけの r_wp (診断用)。

    総合値だけでは**どちらのヒストグラムが悪いのか分からない**。joint では放射源ごとに
    当てはまりが大きく違うのが普通なので、内訳を残す。
    """
    records = parse_records(results_text)
    return {
        int(key[1:]): value
        for key, (value, _) in records.keyed.get("hist_rwp", {}).items()
        if key.startswith("h") and key[1:].isdigit()
    }


def _histogram_rwp_tuple(results_text: str, count: int) -> "tuple[float, ...]":
    """索引順の内訳。**1 本でも欠けたら空タプル**を返す (歯抜けを 0 と読ませない)。"""
    found = _per_histogram_rwp(results_text)
    if len(found) != count or any(i not in found for i in range(count)):
        return ()
    return tuple(found[i] for i in range(count))


def _metrics(run_out: str, results_text: str) -> "tuple[float, float, int]":
    """(rwp, gof, n_params) を取り出す。

    **総合指標は ``.out`` の先頭行から採る**。``results.txt`` の ``Out(Get(r_wp))`` は
    それが書かれた ``xdd`` ブロックの値でしかないため、joint では**第 1 ヒストグラムの
    r_wp を総合値と名乗る**ことになる (実 PbSO4 joint で 8.635 対 10.772)。そのまま使うと
    第 2 ヒストグラムが悪化していても段が受理される。単一ヒストグラムでは両者が一致する。

    ``.out`` が壊れているときだけ ``results.txt`` へ落ちる (段の判定は続けられる方がよい)。

    **`r_wp` を使う** — `r_wp_dash` は背景差引きで GSAS の rwp と同スケールでない (実測)。
    """
    records = parse_records(results_text)
    metrics = dict(parse_out_metrics(run_out))
    rwp = metrics.get("r_wp", records.scalars.get("r_wp", float("inf")))
    gof = metrics.get("gof", records.scalars.get("gof", float("inf")))
    # 解放パラメータ数は .out で値にバッククォートの印が付いたものの個数で数える (``value`_esd``、
    #   do_errors 無しなら ``value```)。同じ印を持つ MVW の報告値と末尾の相関行列は
    #   `refined_values_from_out` が除く。
    n_params = len(refined_values_from_out(run_out))
    return float(rwp), float(gof), int(n_params)


def _save_project_artifact(
    work: Path,
    plan: ArtifactPlan,
    *,
    histograms: Sequence[HistogramSpec],
    phases: Sequence[PhaseSpec],
    rwp: float,
    gof: float,
    ledger: "Ledger | None",
    context: "GpxContext | None",
) -> str:
    """作業ディレクトリの中身を計画した保存先へ複製し、索引と ledger に残す。

    GSAS の `_save_gpx_artifact` と同じ規律: 明示指定 (``keep_project``) の失敗は例外のまま、
    既定保存の失敗は ledger に残して "" (精密化結果は捨てない)。
    """
    if not plan.path:
        if plan.fallback_reason and ledger is not None:
            ledger.append("m12_project_error", {"path": "", "error": plan.fallback_reason[:200]})
        return ""
    explicit = not plan.run_dir
    destination = Path(plan.path)
    try:
        destination.mkdir(parents=True, exist_ok=True)
        for item in work.iterdir():
            if item.is_file():
                shutil.copyfile(item, destination / item.name)
    except Exception as exc:  # noqa: BLE001 — 既定保存の失敗で精密化結果を捨てない (GSAS と同規律)
        if explicit:
            raise
        if ledger is not None:
            ledger.append(
                "m12_project_error",
                {"path": str(destination), "error": f"{type(exc).__name__}: {exc}"[:200]},
            )
        return ""
    if plan.fallback_reason and ledger is not None:
        ledger.append(
            "m12_project_fallback", {"run_dir": plan.run_dir, "reason": plan.fallback_reason}
        )
    if plan.run_dir:
        _record_artifact(
            plan.run_dir,
            ManifestEntry(
                path=str(destination),
                role=context.role if context is not None else "single",
                label=context.label if context is not None else "",
                index=context.index if context is not None else None,
                data_paths=tuple(h.data_path for h in histograms),
                phases=tuple(p.phase_name for p in phases),
                rwp=rwp,
                gof=gof,
                backend=_BACKEND,
            ),
        )
    if ledger is not None:
        ledger.append(
            "m12_project_saved", {"path": str(destination), "run_dir": plan.run_dir}
        )
    return str(destination)


def run_topas_rietveld(
    histograms: Sequence[HistogramSpec],
    phases: Sequence[PhaseSpec],
    *,
    recipe: "Sequence[RefinementStage] | None" = None,
    reference_cells: "dict[str, tuple[float, ...]] | None" = None,
    ledger: "Ledger | None" = None,
    max_cyc: int = 12,
    worsen_eps: float = 1e-6,
    background_coeffs: int = 6,
    seed_profile: bool = True,
    keep_project: "str | None" = None,
    gpx_dir: "str | None" = None,
    save_gpx: bool = True,
    timeout: float = 1800.0,
    stability: object | None = None,
    initial_cells: "Mapping[str, Sequence[float]] | None" = None,
    initial_fractions: "Mapping[str, float] | None" = None,
    auto_freeze_minor_cells: "float | None" = None,
    initial_occupancies: "Mapping[str, Mapping[str, float]] | None" = None,
    content_constraint: "Mapping[str, float] | None" = None,
    chem_comp_restraints: "Mapping[str, object] | None" = None,
    check_occupancy_uiso: bool = False,
    export_cif_dir: "str | None" = None,
    final_checks: "bool | None" = None,
) -> AutoRietveldResult:
    """実構造の自動 Rietveld を **TOPAS** で実行する。

    `run_auto_rietveld` と同じ入出力契約 (段階解放 + 悪化段の revert + ledger)。

    逐次 (M9)・アンカー (M10) の runner が渡す初期値 3 つは GSAS 経路と同じ意味で効く (#249):

    :param initial_cells: 相名→(a,b,c[,α,β,γ]) の出発格子 (直前フレームの精密化格子)。
        **独立な軸だけ**に書く — 対称で従属する軸 (``b =Get(a);``) や特殊値に固定した角は
        触らない (値を書くと結束が切れる)。種を渡した相は、``reference_cells`` が None なら
        **種を格子妥当性の参照**にする (GSAS と同じ: CIF と比べると熱膨張する系列の後半が
        必ず不合格になる)。
    :param initial_fractions: 相名→相対相分率 (直前フレームの ``phase_fractions``)。TOPAS の
        相分率は相ごとの ``scale`` そのもので和の拘束が無いので、相対値をそのまま書かず、
        **種を渡した相の出発 scale の合計を比で配り直す** (桁を保つ)。種の無い相は既定の
        出発値のまま。非有限・負・未知の相名は無視し、使える値の和が 0 以下なら何もしない
        (GSAS の fail-open と同じ: 全相 0 で始めると精密化が動けない)。
    :param auto_freeze_minor_cells: 分率連動の自動格子凍結の閾値 (Issue #80)。格子段の時点の
        ``scale`` (持ち越した精密化値、無ければ出発値) を和 = 1 に正規化した分率が閾値未満の相は、
        その段で格子を解放しない。**basis は Scale であって wt% ではない** (GSAS と同じ)。
        ``refine_cell=False`` (手動) が常に勝ち、単相は 1.0 なので凍結しない。分率が取れなければ
        凍結しない (fail open)。凍結した相は段の note (``auto_frozen_cells=…``) と ledger に残す。
        ``content_constraint`` で scale を式にした相があると分率を測れないので凍結しない (fail open)。

    FR-318 (電気化学制約, `insitu.charge.plan_frame_constraint` が組む) も GSAS と同じ意味で効く:

    :param initial_occupancies: 相名→{原子ラベル→占有率} の初期値 (fix モード)。値だけ差し替え、
        占有率段の対象でない原子は種の値のまま固定 (GSAS と同じ)。[0,1] の外は精密化の前に
        `TopasInputError`。非有限・未知ラベルは無視 (GSAS と同じ fail-open)。**混合占有・等値・和の
        組の原子は拒否する** (組の拘束と食い違う値を黙って書かない)
    :param content_constraint: 相名→係数 cᵢ の相間拘束 ``Σ cᵢ·(単位胞の数)ᵢ = 0`` (lock_fractions;
        総アルカリ量は cᵢ = Zᵢ·(xᵢ − x_total))。**係数は GSAS と同じ**だが、GSAS の HAP Scale が単位胞の
        数そのものに比例するのに対し TOPAS の単位胞の数は ``scale × 胞体積`` に比例するので、TOPAS は
        ``Σ cᵢ·scaleᵢ·Vᵢ = 0`` を張る (Vᵢ は MVW の名前付き ``cell_volume`` = 格子が動いても追従)。最後の
        相の scale を式にする (どの段も解放しない)。張れる相が 2 未満・係数が全て ~0 なら張らない
    :param chem_comp_restraints: soft モードの組成拘束。**TOPAS 未実装** — 渡すと `TopasInputError`
        (計画側 `plan_frame_constraint` は soft を診断へ縮退させるので、通常は渡らない)
    :param check_occupancy_uiso: 占有率から組成を導出する解析の事前警告 (初期 Uiso・占有率と Uiso の
        同時解放, REQ-318-005) を出す。``initial_occupancies`` / ``content_constraint`` があれば常に出す

    :param seed_profile: CW の装置ファイルの Caglioti 係数 (U,V,W,X,Y) を TCHZ の初期値へ
        換算して渡す。**既定 True** (#221): TOPAS は装置ファイルのプロファイルを読まないので、
        渡さないと汎用初期値から始まる。GSAS は装置ファイルの値から始めるので、ON は両エンジンの
        出発点を揃えることでもある。#218 後の実測 9 構成で種付けが validity を変えた例は無く、
        Rwp の悪化は最大 +0.017 ポイント (T3-joint)、放射光では桁で効く (T4 32.74 → 20.13%)。
        False で汎用初期値から始める (TOF は Caglioti でないので対象外)。
    :param keep_project: 作業ディレクトリ (INP/.out/results.txt) を**このパスへ**残す明示指定
        (最優先)。⚠ **「None なら破棄」ではなくなった** (2026-08-20 規定「全解析で成果物を
        保存する」) — None なら既定の置き場所へ残す。**``save_gpx=False`` /
        ``TSUMUGIN_GPX_DIR=none`` にも勝つ** — opt-out が止めるのは既定保存だけで、名指し
        された保存は止めない (順位の正本は `gpxstore.plan_output`)
    :param gpx_dir: 既定の置き場所の**根**を上書きする (env ``TSUMUGIN_GPX_DIR`` より強い)。
        GSAS 経路と**同じ引数名**にしてある — 消費側 (② `auto_rietveld(backend=)`) が
        バックエンドで呼び分けずに済むため。TOPAS は .gpx ではなくプロジェクト
        **ディレクトリ**が残る (`project_path`)
    :param save_gpx: **規定は True = 保存する**。False で**既定保存**を完全に無効化する opt-out
        (``TSUMUGIN_GPX_DIR=none`` でも同じ)。⚠ 明示 ``keep_project`` は止めない (併用すると
        ``keep_project`` のパスにだけ残る)
    :param stability: 安定性診断ゲート (`StabilityOptions`)。**TOPAS 経路は未実装**なので、
        非 None を渡されたら黙って捨てず ``ValidityReport.warnings`` と ledger に残す。
        黙って無視すると「ゲートを頼んだのに何も見ていない」が Rwp にも note にも現れない
        (本モジュールが `flags.UnsupportedStageFlagError` で避けているのと同じ病理)。
    :param export_cif_dir: 精密化**後**の構造を相ごとに CIF で書き出すディレクトリ (GSAS 経路と
        同じ引数名・同じ規律: 既存ファイルは上書きせず連番、失敗はフィットを落とさず ledger
        ``m12_cif_export_error``)。None なら**成果物 (`project_path`) の中へ**書く (#294) —
        成果物を保存しない解析では書かない (消える一時ディレクトリを指すパスを返さない)。
        書いたパスは結果の ``exported_cifs``。計算パターン (Ycalc と相ごとの寄与) も成果物の中へ
        書き、パスを ``fit_pattern_paths`` に載せる (`topas.result_export`)。
    :param final_checks: 段列の後に、戻した段の再試験と偽極小の検査 (`topas.finalize`) を回すか。
        **None = 既定のレシピのときだけ回す** — ``recipe`` を渡した解析は書かれた段だけを回す
        (系列の代表フレームの手順を全フレームへ写すときに段が増えない)。True で必ず回す。
        結果は ``stage_results`` の ``F1``/``F2`` の行と ``final_checks``
    :returns: `AutoRietveldResult` (``backend="topas"``, ``gpx_path=""``)
    """
    # 【相の指定は構造を読む前に検める】: TOPAS が実装していない指定 (`PHASE_SPEC_FIELDS` の
    #   ``refused``) は精密化の前に `InvalidPhaseSpecError` で止める (② は error dict へ縮退)。
    #   段のループの中で投げると「段の失敗 = rwp=inf → revert」に吸われて完走してしまう。
    for spec in phases:
        check_phase_spec_supported(spec)
    check_freeze_threshold(auto_freeze_minor_cells)
    if chem_comp_restraints:
        raise TopasInputError(
            "chem_comp_restraints (FR-318 の soft 組成拘束) は TOPAS バックエンド未実装です。"
            "拘束を外して回すと報告側は拘束を掛けたことにしてしまうので止めます"
        )
    _check_occupancy_range(initial_occupancies)
    # 【ヒストグラムの指定も精密化の前に検める】: TOPAS が読まない指定 (`HISTOGRAM_SPEC_FIELDS` の
    #   ``refused`` — 吸収層・吸収の初期値・装置パラメータの拘束・2 番目以降の
    #   バンク) は黙って捨てずに止める。捨てると誤りが Rwp にも note にも現れない (#249)。
    check_histogram_specs_supported(histograms)
    # 【電池セルの層】 (`HistogramSpec.cell_layers`): 相の割り当て・光学系・放射源もデータを読む前に。
    check_cell_layer_specs(histograms, [spec.phase_name for spec in phases])
    unsupported_warnings: list[str] = []
    if stability is not None:
        unsupported_warnings.append(
            "stability ゲート (WS-1/WS-2) は TOPAS バックエンド未実装のため適用していません。"
        )
        if ledger is not None:
            ledger.append(
                "m12_topas_unsupported",
                {"option": "stability", "backend": _BACKEND},
            )
    from .recipe import build_topas_recipe

    # 【既定は TOPAS 向け順序】: 共有の `build_recipe` は GSAS 向けに調整されており、
    #   TOPAS では格子より先にプロファイルを合わせないと収束しない (recipe.py の説明を参照)。
    stages = tuple(recipe) if recipe is not None else build_topas_recipe(
        histograms, phases, background_coeffs=background_coeffs
    )
    # 【段フラグの名前と値も精密化の前に検める】 (#222): 段の中で投げると相の指定と同じく
    #   「その段だけ revert」に吸われ、残りの段が回って完走してしまう。
    for stage in stages:
        check_stage_flags(stage, len(histograms))
    check_cell_layer_stages(histograms, stages)
    unsupported_warnings.extend(cell_displacement_reference_warnings(histograms, phases, stages))

    with tempfile.TemporaryDirectory(prefix="tsumugin-topas-") as tmp:
        work = Path(tmp)
        try:
            doc = _build_document(
                histograms,
                phases,
                work,
                background_coeffs=background_coeffs,
                max_cyc=max_cyc,
                seed_profile=seed_profile,
            )
        except TsumuginError:
            raise  # 相仕様の拒否・対称操作の補完失敗などは既にドメインエラー
        except ValueError as exc:
            # 【入力の誤りを ② のドメインエラーにする】: 波長の無い装置ファイル・空間群の無い
            #   CIF などは組み立て側が ValueError で知らせる。② はドメインエラーだけを
            #   error dict へ縮退する (論理バグを握り潰さない) ので、包まないと例外が ② の
            #   境界を越える。段のループの外 (精密化の前) なので段の revert には吸われない。
            raise TopasInputError(f"TOPAS の入力から INP を組めません: {exc}") from exc
        unsupported_warnings.extend(note for h in doc.histograms for note in h.seed_notes)
        # 【層の補正は相の構造が読めてから】: µ を相の胞内容・格子・波長から解く (設計 §4.4)。
        doc, cell_report = apply_cell_layers(doc, histograms, _wavelengths(histograms), work)
        unsupported_warnings.extend(cell_report.warnings)

        # 【逐次経路の出発値】 (#249): 参照格子は種を書く**前**の格子から組む (角の既定値に
        #   CIF の値を使うため)。明示 ``reference_cells`` があればそちらが勝つ (GSAS と同じ)。
        if initial_cells:
            seeded_reference: dict[str, tuple[float, ...]] = {}
            seeded_phases = []
            for phase in doc.phases:
                seed = initial_cells.get(phase.phase_name)
                if seed is None:
                    seeded_phases.append(phase)
                    continue
                seeded_reference[phase.phase_name] = _reference_from_seed(phase, seed)
                seeded_phases.append(_seed_cell(phase, seed))
            doc = doc.with_updates(phases=tuple(seeded_phases))
            if reference_cells is None:
                reference_cells = seeded_reference  # type: ignore[assignment]
        if initial_fractions:
            doc = _seed_fractions(doc, initial_fractions)
        if initial_occupancies:
            doc = _seed_occupancies(doc, initial_occupancies)
        if content_constraint:
            doc = doc.with_updates(content_constraint=_content_constraint_terms(doc, content_constraint))
        # 【占有率から組成を導出する解析の事前警告】 (FR-318 / REQ-318-005): GSAS と同じ検査。
        if initial_occupancies or content_constraint or check_occupancy_uiso:
            from ..autorietveld.validity import check_initial_uiso, warn_occupancy_uiso_coupling

            uiso_init = {
                phase.phase_name: {
                    site.label: site.beq.value / BEQ_PER_UISO for site in phase.sites
                }
                for phase in doc.phases
            }
            unsupported_warnings.extend(
                (*check_initial_uiso(uiso_init), *warn_occupancy_uiso_coupling(stages))
            )

        # 【解放できない結束軸を黙らない】 (#250): 主軸 1 本に書けない結束 (像が 2 次元以上) は
        #   座標段でも動かない。GSAS は GetCSxinel で動かすので、エンジン間で精密化される変数が
        #   食い違う — 以前の (x,x,x) と同じ欠陥を、せめて結果と ledger に見えるようにする。
        #   座標を解放する段が無い・利用者が凍結した原子は、どちらのエンジンでも動かないので
        #   言わない (意図した凍結を「エンジンの限界」と読ませない)。
        releases_coords = any(
            stage.flags.get("coords") not in (None, False) for stage in stages
        )
        unreleased = [
            f"{phase.phase_name}/{site.label} ({','.join(site.unreleased_coord_axes)})"
            for phase in doc.phases
            for site in phase.sites
            if releases_coords
            and site.unreleased_coord_axes
            and site.label not in phase.frozen_coord_labels
        ]
        if unreleased:
            unsupported_warnings.append(
                "サイト対称で結束した座標軸のうち、主軸 1 本の式で書けず解放できなかったものが"
                "あります (座標段でも動かず、GSAS とは精密化される変数が違います): "
                + "; ".join(unreleased)
            )
            if ledger is not None:
                ledger.append(
                    "m12_topas_unreleased_coords", {"atoms": unreleased, "backend": _BACKEND}
                )

        # 【重い原子を先に解く段】: 分けられない構造では何も足さないので、相が読めたここで落とす。
        kept = drop_redundant_heavy_coords(stages, doc.phases)
        if len(kept) != len(stages) and ledger is not None:
            ledger.append(
                "m12_topas_stage_dropped",
                {
                    "stages": [s.label for s in stages if s not in kept],
                    "reason": "重い原子とそれ以外に座標を分けられない構造",
                    "backend": _BACKEND,
                },
            )
        stages = kept

        stage_results: list[StageResult] = []
        inf_cause: str | None = None  # rwp を inf にした原因 (revert 理由の記録用)
        # 【直前の**受理済み**状態】: 段方針 (`autorietveld.stagepolicy`) は gof/母数も見る —
        #   「rwp・gof・n_params がビット同一で revert も立たない」段 = 無言 no-op の検出に要る。
        prev_rwp, prev_gof, prev_nvar = float("inf"), float("inf"), 0

        # 【計算パターンを書かせるか】 (#294): 保存しない解析では段の出力行を描かない (系列 × 段 ×
        #   相の捨てるだけの I/O)。判定は `plan_output` と同じ優先順位の `would_save` (ディレクトリを
        #   作らない) — `plan_output` そのものは段の後 (run ディレクトリを精密化の間ずっと確保した
        #   ままにしない; 同名の並行 fit と取り合う)。
        want_patterns = would_save(
            keep=keep_project, gpx_dir=gpx_dir, save=save_gpx, context=active_context()
        )

        best_results = ""
        best_out = ""  # 最後に受理した run の .out (プロファイルの esd の出どころ, #294)
        best_stage: "int | None" = None  # 最後に受理した (tc.exe が走った) 段 — Ycalc の出どころ
        run_final = recipe is None if final_checks is None else final_checks
        starting_cells = {phase.phase_name: _starting_cell(phase) for phase in doc.phases}
        reset_names: tuple[str, ...] = ()
        # 【フィット範囲】 (``restrict_d_min``): 段ごとに決め直す (累積しない)。範囲が変わった段の
        #   Rwp は前の段と比べられないので、比較の基準を捨てて受理する。
        full_range = tuple(h.two_theta_limits for h in doc.histograms)
        wavelengths = [
            None if h.radiation.is_tof else read_instrument(h.instrument_path).lam1
            for h in histograms
        ]
        fitted_range: "dict[int, tuple[float, float]]" = {}

        def planned() -> "Iterator[tuple[RefinementStage, TopasDocument | None]]":
            """回す段と、その段を始める文書 (None = 直前に受理した文書)。

            最終検査の段は**それまでの結果を見て**決まるので、列を先に作らず 1 段ずつ出す。
            """
            nonlocal reset_names
            for stage in stages:
                yield stage, None
            # 全域で受理された段が無いなら始めない: 検査は全域で走るので、範囲が変わっただけで
            #   比較なしに採用されてしまう (狭い範囲の Rwp とは比べられない)。
            if not run_final or not math.isfinite(prev_rwp) or fitted_range:
                return
            fine = frozenset(
                i for i, h in enumerate(histograms) if h.radiation is Radiation.XRAY_SYNCHROTRON
            )
            start, reset_names = reset_peak_shape(doc, fine_histograms=fine)
            if reset_names:
                yield RefinementStage(
                    label=FALSE_MINIMUM_LABEL,
                    note="ピーク形状を狭い値へ戻して解き直し、Rwp が下がれば採用する",
                ), start
            for stage in retest_stages(stages, tuple(stage_results)):
                yield stage, None

        for index, (stage, start_doc) in enumerate(planned()):
            before = doc
            note = ""
            unplaced: tuple[str, ...] = ()
            carry_warnings: tuple[str, ...] = ()
            # 【分率は段を当てる前の文書で測る】: 直前に受理した段の scale (持ち越し値) が
            #   GSAS の「cell 段適用時点の live な HAP Scale」に当たる。
            auto_frozen = _auto_frozen_cells(doc, stage, auto_freeze_minor_cells)
            stage_range = (
                restricted_limits(
                    doc, histograms, wavelengths, tuple(starting_cells.values()),
                    float(stage.flags["restrict_d_min"]),  # type: ignore[arg-type]
                )
                if "restrict_d_min" in stage.flags else {}
            )
            range_changed = stage_range != fitted_range
            try:
                doc = apply_stage(start_doc or doc, stage, skip_cell_phases=frozenset(auto_frozen))
                doc = doc.with_updates(
                    histograms=tuple(
                        h.with_updates(two_theta_limits=stage_range.get(i, full_range[i]))
                        for i, h in enumerate(doc.histograms)
                    )
                )
                # 【持ち越し値の行き先】: 名前の付け方が段の間でずれると値が黙って捨てられ、
                #   出発値から解き直す (#218) が再発する。検出できる事実として ledger に残す。
                # 【計算パターンの出力行は描画用の文書にだけ足す】 (#294): 持ち越しの対象の
                #   文書 (`doc`) には入れない — 段を重ねるたびに行が増えないように。
                rendered = with_pattern_outputs(doc, index) if want_patterns else doc
                inp_text, unplaced = rendered.render_with_report()
                # 出力行は TOPAS 7 の基本キーワード (xdd_out / phase_out_X)。実 tc.exe で全ベンチ構成
                #   (ラボ X 線・CW 中性子・X 線+中性子 joint・TOF 多バンク・電池セル層) が受理する
                #   ことを確かめてある。失敗した段を出力行なしで回し直すことはしない — 異常終了の
                #   理由は tc.exe の出力から特定できず、段そのものの失敗 (最大 timeout 秒) を倍にする。
                run = run_tc(inp_text, workdir=work, basename=f"stage{index}", timeout=timeout)
                rwp, gof, n_params = _metrics(run.out_text, run.results_text)
                hits = limit_hits_from_out(run.out_text)
                if hits:
                    note = f"境界張り付き: {','.join(sorted(set(hits)))}"
            except (TopasRunError, Exception) as exc:  # noqa: BLE001
                # 【不変条件】: バックエンドの失敗は例外でなく rwp=inf に変換しガードレールへ。
                rwp, gof, n_params = float("inf"), float("inf"), 0
                inf_cause = "error"
                note = f"{type(exc).__name__}: {exc}"[:200]
                run = None  # type: ignore[assignment]

            if range_changed and math.isfinite(rwp):
                prev_rwp, prev_gof, prev_nvar = float("inf"), float("inf"), 0
                fitted_range = stage_range
                if index:
                    moved = "フィット範囲を変更 (Rwp は前の段と比べられない)"
                    note = f"{note}; {moved}" if note else moved
            decision = decide_stage(
                StageMetrics(prev_rwp, prev_gof, prev_nvar),
                StageMetrics(rwp, gof, n_params),
                # 偽極小の検査は「下がったら採る」— 許容幅の内側の悪化を採ると解をただ入れ替える。
                worsen_eps=0.0 if stage.label == FALSE_MINIMUM_LABEL else worsen_eps,
            )
            stage_cause, inf_cause = inf_cause, None
            worsened = decision.reverted
            if worsened:
                # revert = 段を適用する前の文書 (= 直前に受理した段の値) に戻すだけ。
                doc = before
            else:
                prev_rwp, prev_gof, prev_nvar = rwp, gof, n_params
                if run is not None:
                    best_results = run.results_text
                    best_out = run.out_text
                    best_stage = index  # この段の Ycalc を最後にまとめる (段番号付きの名前)
                    # 【次段はこの段の精密化値から】 (#218)。
                    doc, carry_warnings = carry_refined_values(doc, run.out_text)
                    if carry_warnings:
                        joined = "; ".join(carry_warnings)
                        note = f"{note}; {joined}" if note else joined
            if decision.is_noop:
                # 【無言 no-op】: 段を適用したのに rwp/gof/母数がビット同一 = 何も精密化して
                #   いない。**revert はしない** (検出のみ) — 効かない理由 (解放先が無い /
                #   バックエンドの無言失敗) は Rwp からは区別できないので、区別できる事実
                #   として note と ledger に残す。T4 実測で S3/S5 がこの状態だった。
                note = f"{note}; 無言 no-op (指標がビット同一)" if note else (
                    "無言 no-op (指標がビット同一)"
                )
            # 【意図的な凍結を無言失敗と区別する (#211)】: 全相で Uiso を凍結した uiso 段は
            #   原理的に何も解放しない。GSAS 経路と同じ印 ``uiso_frozen_all`` を note と ledger に
            #   残す (③ の手順書は「凍結できたかはこの印で確かめる」と指示している)。
            uiso_frozen_all = _uiso_all_frozen(doc, stage)
            if uiso_frozen_all:
                note = f"{note}; uiso_frozen_all" if note else "uiso_frozen_all"
            if auto_frozen:
                # GSAS 経路と同じ印 (② の note 語彙にも載っている)。
                frozen_note = f"auto_frozen_cells={','.join(auto_frozen)}"
                note = f"{note}; {frozen_note}" if note else frozen_note

            stage_results.append(
                StageResult(
                    label=stage.label,
                    rwp=rwp,
                    gof=gof,
                    n_params=n_params,
                    converged=math.isfinite(rwp),
                    reverted=worsened,
                    note=note,
                    # 既に計算している判定を捨てない (fit-then-judge P1a): TOPAS は no-op 検出を
                    #   常に行うので is_noop は検査済みの値。revert 理由は失敗なら "error"。
                    revert_reason=revert_reason(decision, cause=stage_cause),
                    is_noop=decision.is_noop,
                )
            )
            if ledger is not None:
                ledger.append(
                    "m12_topas_stage",
                    {
                        "stage": stage.label,
                        "rwp": rwp if math.isfinite(rwp) else None,
                        "gof": gof if math.isfinite(gof) else None,
                        "n_params": n_params,
                        "reverted": worsened,
                        # 結果 (`StageResult.revert_reason`) と同じ語彙 (受理は None・失敗は "error")
                        "revert_reason": revert_reason(decision, cause=stage_cause),
                        "noop": decision.is_noop,
                        "uiso_frozen_all": uiso_frozen_all,
                        "auto_frozen_cells": list(auto_frozen),
                        "note": note,
                        "backend": _BACKEND,
                        "carried": len(doc.carried_values),
                        "carry_unplaced": list(unplaced),
                        "carry_warnings": list(carry_warnings),
                        # 電池セルの入射面の変位 s₀ (段の後の値; 前の段の記録と並べると前後値になる)
                        "cell_displacement_mm": {
                            name: value for name, value in doc.carried_values.items()
                            if _CELL_DISPLACEMENT.fullmatch(name)
                        },
                    },
                )

        if fitted_range:
            # 【全域で一度も受理されなかった】: 狭い範囲の Rwp を全データの値として返さない。
            prev_rwp, prev_gof = float("inf"), float("inf")

        final_report: dict[str, object] = {}
        final_warnings: list[str] = []
        if run_final:
            final_report = _final_check_report(stage_results, reset_names, best_out)
            final_report["pawley"] = _pawley_comparison(
                doc, work, histograms, prev_rwp, timeout=timeout
            )
            final_warnings.extend(
                f"占有率 {c['occupancy']} と ADP {c['adp']} の相関が {c['correlation_percent']}% です — "
                "占有率を結論に使う前に、ADP を妥当な値で固定した解析と比べてください"
                for c in final_report["occupancy_adp_correlations"]  # type: ignore[union-attr]
            )
            if ledger is not None:
                ledger.append("m12_topas_final_checks", {**final_report, "backend": _BACKEND})

        records = parse_records(best_results)
        weight_fractions = {
            name: value / 100.0 for name, (value, _) in records.keyed.get("wt_frac", {}).items()
        }
        weight_fraction_esd = {
            name: (esd / 100.0 if esd is not None else None)
            for name, (_, esd) in records.keyed.get("wt_frac", {}).items()
        }
        # 【Scale 正規化の相分率】: `phase_fractions` は **Scale を和=1 に正規化した値**で、
        #   `phase_weight_fractions` (wt%) とは**相互変換できない別量** (model.py の注記:
        #   単位胞質量が相間で違うと乖離し、単一の換算係数は存在しない)。空のままにすると
        #   `search._fraction_disagreements` や insitu の受理判定が `.get(name, 0.0)` で 0 と
        #   読み、**相分率の不一致検査が静かに空振りする**。
        scale_values = {n: v for n, (v, _) in records.keyed.get("scale_val", {}).items()}
        scale_total = sum(scale_values.values())
        phase_fractions = (
            {n: v / scale_total for n, v in scale_values.items()} if scale_total > 0 else {}
        )
        # 【受理した run が無ければ出発値】: ``best_results`` が空 = 全段が revert/失敗。
        atom_coords, atom_coord_esd, coord_gaps = _atom_coord_maps(
            records if best_results else None, doc
        )
        coord_warnings: tuple[str, ...] = ()
        if coord_gaps:
            # 【原子を黙って消さない】: 座標は三つ組でしか使えないので欠けた原子は載せないが、
            #   消えたことは validity と ledger に残す。
            coord_warnings = (
                "座標の値が揃わない原子を atom_coords から除外しました: " + "; ".join(coord_gaps),
            )
            if ledger is not None:
                ledger.append(
                    "m12_topas_coord_gaps", {"atoms": list(coord_gaps), "backend": _BACKEND}
                )
        atom_occupancy, atom_occupancy_esd = _atom_scalar_maps(records, "occ")
        # 【解放していない占有率も載せる】 (FR-318): GSAS と同じく全原子の値を返し、esd は None
        #   (= この精密化では決まっていない)。精密化した値 (``occ``) が勝つ。
        fixed_occupancy, _ = _atom_scalar_maps(records, "occ_unrefined")
        for phase_name, values in fixed_occupancy.items():
            for label, value in values.items():
                if label not in atom_occupancy.get(phase_name, {}):
                    atom_occupancy.setdefault(phase_name, {})[label] = value
                    atom_occupancy_esd.setdefault(phase_name, {})[label] = None
        atom_beq, atom_beq_esd = _atom_scalar_maps(records, "beq")
        # 【解放していない beq も載せる】: 占有率と同じ (GSAS は全原子の Uiso を返し esd は None)。
        fixed_beq, _ = _atom_scalar_maps(records, "beq_unrefined")
        for phase_name, values in fixed_beq.items():
            for label, value in values.items():
                if label not in atom_beq.get(phase_name, {}):
                    atom_beq.setdefault(phase_name, {})[label] = value
                    atom_beq_esd.setdefault(phase_name, {})[label] = None
        # TOPAS は B、結果契約は Uiso。**Uiso = B / 8π²** で戻す (取り違えると 79 倍ずれる)。
        atom_uiso = {
            ph: {lbl: v / BEQ_PER_UISO for lbl, v in vals.items()}
            for ph, vals in atom_beq.items()
        }
        atom_uiso_esd = {
            ph: {lbl: (v / BEQ_PER_UISO if v is not None else None) for lbl, v in vals.items()}
            for ph, vals in atom_beq_esd.items()
        }
        final_rwp = prev_rwp if math.isfinite(prev_rwp) else float("inf")
        final_gof = next(
            (s.gof for s in reversed(stage_results) if not s.reverted), float("inf")
        ) if math.isfinite(final_rwp) else float("inf")
        # 【相集合の完全性の証人の入力】 (2026-12-02): 以前は残差・反射・幅のどれも埋めず、
        #   ``phase_set_completeness`` が常に unevaluated = 出版値が常に空だった。
        #   成果物の保存より前に回す (再評価の INP/出力もプロジェクトに残す)。
        witness = _witness_evaluation(doc, work, histograms, final_rwp, timeout=timeout)
        if witness.warning:
            unsupported_warnings.append(f"相集合の完全性の証人: {witness.warning}")
        if ledger is not None and (witness.warning or witness.two_theta):
            ledger.append(
                "m12_topas_witness",
                {
                    "n_points": len(witness.two_theta),
                    "n_reflections": None if witness.reflections is None else len(witness.reflections),
                    "has_fwhm": bool(witness.fwhm),
                    "warning": witness.warning,
                    "backend": _BACKEND,
                },
            )

        refined_cells = refined_cells_from_records(records, doc, reference_cells)
        final_warnings.extend(size_strain_warnings(doc))
        final_warnings.extend(cell_drift_warnings(starting_cells, refined_cells))
        # 【計算パターン】 (#294): 最後に受理した段の出力を作業ディレクトリでまとめ、成果物の
        #   複製に乗せる (保存しない解析では段の出力行自体を描いていない)。
        fit_patterns: tuple[str, ...] = ()
        if want_patterns and best_stage is not None:
            fit_patterns = (
                _pattern_io(collect_pattern_outputs, work, doc, best_stage, ledger=ledger) or ()
            )
        if want_patterns:
            discard_pattern_outputs(work)  # まとめなかった (受理した段が無い) ときの生の出力も残さない
        # 【規定: 全解析で成果物を保存する】: GSAS の .gpx に対応するのがこの作業ディレクトリ
        #   (INP/.out/results.txt)。keep_project / save_gpx / 既定保存の順位は `plan_output` が
        #   正本 — ここに写さない (写しが実装と食い違っていた: 2026-10-09)。
        plan = plan_output(
            [h.data_path for h in histograms],
            keep=keep_project,
            gpx_dir=gpx_dir,
            save=save_gpx,
            ext="",
            context=active_context(),
        )
        out_project = _save_project_artifact(
            work,
            plan,
            histograms=histograms,
            phases=phases,
            rwp=final_rwp,
            gof=final_gof,
            ledger=ledger,
            context=active_context(),
        )
        # 作業ディレクトリ (消える) を指すパスは返さない: 保存した先の同名ファイルへ付け替える。
        #   歯抜けを返さない (ヒストグラム順の索引がずれる): 1 本でも保存できなければ空。
        saved_patterns = [_in_project(path, out_project) for path in fit_patterns]
        fit_pattern_paths = tuple(saved_patterns) if all(saved_patterns) else ()
        # 【精密化後の構造を CIF で】 (#294): 結果に載せた値を、明示の置き場所 (export_cif_dir)
        #   か保存した成果物の中へ直接書く。どちらも無い解析では組まない (系列 × フレームの
        #   捨てるだけの I/O をしない)。
        cif_dir = export_cif_dir or out_project
        exported_cifs = (
            export_refined_cifs(
                cif_dir,
                phases,
                doc,
                # 格子はこの fit の記録から組めた相だけ (`refined_cells` は記録が無い・発散した相を
                #   参照格子/出発値で埋める — それを「精密化後」の CIF に書かない)
                refined_cells=_cells_from_this_fit(records, doc, refined_cells),
                atom_coords=atom_coords,
                atom_occupancy=atom_occupancy,
                atom_uiso=atom_uiso,
                ledger=ledger,
                stem_prefix="" if export_cif_dir else "refined_",
                overwrite=not export_cif_dir,
            )
            if cif_dir
            else {}
        )
        if out_project:
            # 同じプロジェクトを回し直したとき、前の run の CIF / Ycalc を新しい INP/.out の横に残さない。
            _drop_stale_exports(
                out_project,
                keep={*fit_pattern_paths, *(() if export_cif_dir else exported_cifs.values())},
            )

        cell_strain, cell_strain_esd = _cell_strain_from_records(records)
        preferred_orientation, crystallite_size_nm = _series_fixed_values(doc)
        hist_profile, hist_profile_refined, hist_profile_esd, phase_profile = profile_maps(
            doc, best_out
        )
        has_layers = any(spec.cell_layers is not None for spec in histograms)
        cell_displacement, cell_displacement_esd = cell_displacements_from_records(
            records.keyed, len(histograms), histograms
        )

        return AutoRietveldResult(
            stage_results=tuple(stage_results),
            final_rwp=final_rwp,
            final_gof=final_gof,
            refined_cells=refined_cells,
            validity=_validity(
                refined_cells=refined_cells,
                reference_cells=reference_cells,
                atom_uiso=atom_uiso,
                atom_occupancy=atom_occupancy,
                weight_fractions=weight_fractions,
                converged=math.isfinite(final_rwp),
                extra_warnings=(
                    *unsupported_warnings, *final_warnings, *coord_warnings, *failed_stage_warnings(stage_results),
                    *_contact_warnings(
                        phases, refined_cells=refined_cells, atom_coords=atom_coords,
                        atom_occupancy=atom_occupancy,
                    ),
                ),
                extra_checks=_gaussian_width_checks(doc),
            ),
            n_obs=_count_observations(histograms, work),
            residual_two_theta=witness.two_theta,
            residual_intensity=witness.residual,
            residual_sigma=witness.sigma,
            residual_fwhm=witness.fwhm,
            reflection_two_theta=witness.reflections,
            phase_fractions=phase_fractions,
            phase_weight_fractions=weight_fractions,
            phase_weight_fraction_esd=weight_fraction_esd,
            cell_esd=_cell_esd_map(records, doc),
            atom_coords=atom_coords,
            atom_coord_esd=atom_coord_esd,
            atom_occupancy=atom_occupancy,
            atom_occupancy_esd=atom_occupancy_esd,
            atom_uiso=atom_uiso,
            atom_uiso_esd=atom_uiso_esd,
            cell_strain=cell_strain,
            cell_strain_esd=cell_strain_esd,
            hist_profile=hist_profile,
            atom_multiplicity={
                phase.phase_name: dict(phase.site_multiplicity) for phase in doc.phases
            },
            preferred_orientation=preferred_orientation,
            crystallite_size_nm=crystallite_size_nm,
            backend=_BACKEND,
            project_path=out_project,
            histogram_rwp=_histogram_rwp_tuple(best_results, len(histograms)),
            # GSAS 経路と同じ条件 (退避して保存できたときだけ)。台帳は任意 (None なら
            #   `m12_project_fallback` も残らない) なので、理由は結果に載せる (設計 §5)。
            artifact_fallback_reason=plan.fallback_reason if out_project else "",
            # 層を持つヒストグラムが無ければ空 (既定と同じ — 層の無い解析の結果を変えない)。
            hist_cell_displacement_mm=cell_displacement if has_layers else (),
            hist_cell_displacement_esd=cell_displacement_esd if has_layers else (),
            hist_cell_layer_mu=cell_report.layer_mu if has_layers else (),
            hist_profile_refined=hist_profile_refined,
            hist_profile_esd=hist_profile_esd,
            phase_profile=phase_profile,
            width_size_bound_nm=width_size_bounds_nm(
                phase_profile, [h.two_theta_span for h in doc.histograms], wavelengths
            ),
            exported_cifs=exported_cifs,
            fit_pattern_paths=fit_pattern_paths,
            phase_n_params=phase_refined_counts_from_out(
                best_out or "", {p.phase_name: phase_param_prefix(p.phase_name) for p in doc.phases}
            ),
            final_checks=final_report,
        )


def _pawley_comparison(
    doc: TopasDocument,
    work: Path,
    histograms: Sequence[HistogramSpec],
    final_rwp: float,
    *,
    timeout: float,
) -> "dict[str, object]":
    """構造の代わりに反射ごとの自由な強度で合わせ、**到達可能な Rwp** を測る (R31・R51)。

    格子・ゼロ点・ピーク形状は採用した解の値で固定し、背景と強度だけを解く。したがって差
    (``gap``) は強度モデル = 構造・ADP・選択配向などの足りない分で、残り (``rwp``) は形状・背景・
    雑音の分。**採用する解は変えない** (観測だけ)。失敗しても解析は落とさず理由を残す。
    """
    if not math.isfinite(final_rwp):
        return {"performed": False, "reason": "受理した段が無い"}
    if any(spec.cell_layers is not None for spec in histograms):
        return {
            "performed": False,
            "reason": "電池セルの層の位置補正は構造の相にしか書けず、同じ位置で比べられない",
        }
    try:
        frozen = apply_stage(doc, RefinementStage("pawley", {"freeze_others": True}))
        # ``freeze_others`` は joint の格子のずれ ε を残す — ここでは格子を動かさない。
        fixed = tuple(
            hist.with_updates(
                phase_terms={
                    name: terms.with_updates(
                        cell_strain={
                            axis: replace(eps, refine=False)
                            for axis, eps in terms.cell_strain.items()
                        }
                    ) if terms.cell_strain else terms
                    for name, terms in hist.phase_terms.items()
                }
            )
            for hist in frozen.histograms
        )
        run = run_tc(
            frozen.with_updates(
                histograms=fixed, pawley=True, do_errors=False, results_path=_PAWLEY_RESULTS
            ).render(),
            workdir=work, basename="pawley", results_name=_PAWLEY_RESULTS, timeout=timeout,
        )
        rwp, _, _ = _metrics(run.out_text, run.results_text)
    except Exception as exc:  # noqa: BLE001 — 観測の失敗でフィットを落とさない (理由は結果へ)
        return {"performed": False, "reason": f"{type(exc).__name__}: {exc}"[:240]}
    if not math.isfinite(rwp):
        return {"performed": False, "reason": "Pawley フィットが有限の Rwp を返さなかった"}
    return {
        "performed": True,
        "rwp": rwp,
        "gap": final_rwp - rwp,
        "histogram_rwp": list(_histogram_rwp_tuple(run.results_text, len(histograms))),
    }


def _final_check_report(
    stage_results: "Sequence[StageResult]", reset_names: "Sequence[str]", out_text: str
) -> "dict[str, object]":
    """最終検査の結果を JSON に乗る形でまとめる (`AutoRietveldResult.final_checks`)。"""
    def value(rwp: float) -> "float | None":
        return rwp if math.isfinite(rwp) else None

    check = next((s for s in stage_results if s.label == FALSE_MINIMUM_LABEL), None)
    if check is None:
        false_minimum: dict[str, object] = {
            "performed": False,
            "reason": "解放中の TCHZ・サイズ/歪みの項が無い (または全域で受理した段が無い)",
        }
    else:
        before = [s.rwp for s in stage_results[: stage_results.index(check)] if not s.reverted]
        false_minimum = {
            "performed": True, "adopted": not check.reverted, "rwp_before": value(before[-1]),
            "rwp_after": value(check.rwp), "reset": list(reset_names),
        }
    return {
        "retested": [
            {
                "stage": s.label.removeprefix(RETEST_PREFIX), "adopted": not s.reverted,
                "rwp": value(s.rwp),
            }
            for s in stage_results if s.label.startswith(RETEST_PREFIX)
        ],
        "false_minimum": false_minimum,
        "occupancy_adp_correlations": [
            {"occupancy": occ, "adp": adp, "correlation_percent": percent}
            for occ, adp, percent in occupancy_adp_correlations(
                correlations_from_out(out_text, threshold=OCCUPANCY_ADP_CORRELATION)
            )
        ],
    }


def _cells_from_this_fit(
    records: TopasRecords,
    doc: TopasDocument,
    refined_cells: "Mapping[str, Sequence[float]]",
) -> "dict[str, Sequence[float]]":
    """``refined_cells`` のうち、独立な軸が全てこの fit の ``cell`` レコード (有限値) から来た相だけ。

    `refined_cells_from_records` は記録の無い相・発散して記録が落ちた軸を参照格子や出発値で埋める
    (validity が「取れなかった」と「動かなかった」を区別するため)。精密化後の構造として CIF に
    書くのは、TOPAS がこの fit で値を返した格子だけにする。
    """
    cells = records.keyed.get("cell", {})
    out: dict[str, Sequence[float]] = {}
    for phase in doc.phases:
        name = phase.phase_name
        independent = [axis for axis, param in phase.cell.items() if not param.is_reference]
        if name in refined_cells and independent and all(
            f"{name}/{axis}" in cells for axis in independent
        ):
            out[name] = refined_cells[name]
    return out


def _in_project(path: str, project: str) -> str:
    """作業ディレクトリのファイルを、成果物として保存した先の同名ファイルへ付け替える。

    保存していない (``project`` が "") / 複製に失敗したファイルは "" — 消える一時ディレクトリを
    指すパスを結果に残さない。
    """
    if not project:
        return ""
    saved = Path(project) / Path(path).name
    return str(saved) if saved.is_file() else ""


def _pattern_io(step, *args, ledger: "Ledger | None"):  # noqa: ANN001, ANN202
    """計算パターンのファイル操作を 1 つ行う。**失敗してもフィットを落とさない** (#294)。

    ウイルス対策・索引付けがファイルを掴んでいる・ディスクが一杯、読めない行、で例外が出ても、
    tc.exe が収束した精密化を捨てない (CIF の書き出しと同じ規律)。失敗は ledger
    ``m12_fit_pattern_error`` に残し、``None`` を返す (呼び出し側は計算パターンを空にする)。
    途中のファイルの後始末は `result_export.collect_pattern_outputs` 自身が行う。
    """
    try:
        return step(*args)
    except Exception as exc:  # noqa: BLE001 — 観測 (ファイル操作・読み取り) の失敗でフィットを落とさない
        if ledger is not None:
            ledger.append(
                "m12_fit_pattern_error",
                {"step": step.__name__, "error": f"{type(exc).__name__}: {exc}"[:200]},
            )
        return None


def _drop_stale_exports(project: str, *, keep: "set[str]") -> None:
    """成果物の中の、この run が書いていない計算パターンと CIF を消す (``export_cif_dir`` へ書いた
    run でも、成果物の中の前の run の CIF は消す)。**この書き手の印のあるファイルだけ**
    (`result_export.is_own_output`) — 利用者が置いた同名のファイルは消さない。

    同じ ``keep_project`` を回し直すと INP/.out は上書きされるが、ヒストグラムの数が減った・
    今回は書けなかった ``fit_h<i>.txt`` や、相が変わった ``refined_<相>.cif`` は前の run のまま
    残り、新しい INP/.out の横で別の fit を名乗る。消せないものは放っておく (フィットを落とさない)。
    """
    # 大文字小文字だけ違う名前は同じファイル (Windows) — この run の CIF を消さない
    kept = {os.path.normcase(str(Path(path))) for path in keep}
    for pattern in ("fit_h*.txt", "refined_*.cif"):
        for path in Path(project).glob(pattern):
            if os.path.normcase(str(path)) in kept or not is_own_output(path):
                continue
            try:
                path.unlink()
            except OSError:
                pass


_PO_EXPANDED_LINE = re.compile(
    r"PO_Spherical_Harmonics\(\s*\w+\s*,\s*(\d+)\s+load\s+sh_Cij_prm\s*\{(.*?)\}\s*\)"
)


#: 証人用の再評価が書く結果ファイル (段の ``results.txt`` を上書きしない)。
_WITNESS_RESULTS = "witness_results.txt"
#: 到達可能な Rwp を測る Pawley フィットの結果ファイル (`_pawley_comparison`)。
_PAWLEY_RESULTS = "pawley_results.txt"


def _witness_evaluation(
    doc: TopasDocument,
    work: Path,
    histograms: Sequence[HistogramSpec],
    final_rwp: float,
    *,
    timeout: float,
) -> WitnessInputs:
    """採用状態を ``iters 0`` で評価し直し、相集合の完全性の証人の入力を作る (`topas.witness`)。

    **段の INP には何も足さない** — ``phase_out`` は以降の ``Out`` の書き先を奪う (実測) ので、
    段の Rwp・母数は構成的に変わらない。証人は単一ヒストグラムの 2θ (CW) だけを見る
    (`claims.requests._phase_set_witness` は joint を ``multiple_histograms`` で未評価にする)
    ので、joint・TOF・全段失敗では回さない (空の入力 = 従来どおり未評価)。
    """
    if len(histograms) != 1 or not doc.histograms or doc.histograms[0].is_tof:
        return WitnessInputs()
    if not math.isfinite(final_rwp):
        return WitnessInputs()
    instrument = read_instrument(histograms[0].instrument_path)
    if instrument.lam1 is None:
        return WitnessInputs()
    evaluation = doc.with_updates(
        max_iterations=0, do_errors=False, results_path=_WITNESS_RESULTS, witness_dump=True
    )
    text = evaluation.render()
    # 【位置の補正はゼロ点だけを足せる】: ``Xo`` は素の Bragg 角なので反射位置にゼロ点を足す。
    #   それ以外の ``th2_offset`` (電池セル層の入射面変位など 2θ 依存の補正) は反射ごとの位置を
    #   ここで再現できない — 除外域がずれて合っているピークを欠落相と読むより、未評価にする。
    blocks = text.split("\nxdd ")
    first_xdd = blocks[1] if len(blocks) > 1 else ""
    other = [
        line.strip() for line in first_xdd.splitlines()
        if "th2_offset" in line
        and not re.fullmatch(r"th2_offset = ze0;", line.strip())
        and not is_fixed_zero_line(line)
    ]
    if other:
        return WitnessInputs(
            warning="ゼロ点以外の 2θ 位置補正 (th2_offset) があり反射位置を再現できないため評価しません: "
            + "; ".join(other)[:160]
        )
    zero = float(profile_maps(doc, "")[0][0].get("Zero", 0.0))
    try:
        run_tc(
            text, workdir=work, basename="witness",
            results_name=_WITNESS_RESULTS, timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 — 観測の失敗でフィットを落とさない (理由は警告へ)
        return WitnessInputs(warning=f"証人用の再評価に失敗しました: {type(exc).__name__}: {exc}"[:240])
    hist = doc.histograms[0]
    return witness_inputs_from_files(
        work,
        doc,
        reported_rwp=final_rwp,
        two_theta_limits=hist.two_theta_limits,
        excluded_regions=hist.excluded_regions,
        lam1=float(instrument.lam1),
        lam2=instrument.lam2,
        zero_shift=zero,
    )


def _series_fixed_values(doc: TopasDocument) -> "tuple[dict, dict]":
    """系列で固定する量の値 (#249): ``(preferred_orientation, crystallite_size_nm)``。

    代表フレームの結果をそのまま系列の固定値へ渡せるよう、入力 (`PhaseSpec.fixed_preferred_orientation`
    / `fixed_crystallite_size_nm`) と同じ単位・形で返す。値は**採用した文書** (持ち越し済み) から
    読む — 解放されたものは精密化値、固定したものは固定値。ゼロ点 (`HistogramSpec.fixed_zero_deg`)
    は `result_export.profile_maps` が ``hist_profile[i]["Zero"]`` に載せる (TCHZ・軸発散と同じ読み手)。

    - 選択配向: 係数展開形の行 (`topas.carry` が精密化値で書き換えたもの)。短い形 (係数が一度も
      持ち越されていない) は載せない — 値が無いものを 0 と報告しない
    - 結晶子サイズ [nm]: ``CS_L`` の値 (持ち越し値が優先)
    """
    carried = doc.carried_values
    orientation: dict[str, dict[str, dict[str, object]]] = {}
    size: dict[str, dict[str, float]] = {}
    for index, hist in enumerate(doc.histograms):
        for phase_name, terms in hist.phase_terms.items():
            if terms.size_lorentzian is not None:
                param = terms.size_lorentzian
                value = carried.get(param.name, param.value) if param.name else param.value
                size.setdefault(phase_name, {})[f"h{index}"] = float(value)
            for line in terms.extras:
                if not (match := _PO_EXPANDED_LINE.search(line)):
                    continue
                tokens = match.group(2).split()
                coefficients = {
                    tokens[k]: float(tokens[k + 2])
                    for k in range(0, len(tokens) - 2, 3)
                    if tokens[k] not in SPHERICAL_HARMONIC_ORIGINS
                }
                orientation.setdefault(phase_name, {})[f"h{index}"] = {
                    "order": int(match.group(1)), "coefficients": coefficients,
                }
    # 【係数の無い固定も固定値として報告する】: 係数が空 (立方晶の 2 次 = 0 次だけ) の固定は
    #   `seed_fixed_values` が行を張らない (補正は恒等的に 1) ので、行からは読めない。
    for phase in doc.phases:
        if phase.fixed_preferred_orientation is not None and not phase.fixed_preferred_orientation[1]:
            per_hist = orientation.setdefault(phase.phase_name, {})
            for index in range(len(doc.histograms)):
                per_hist.setdefault(f"h{index}", {
                    "order": phase.fixed_preferred_orientation[0], "coefficients": {},
                })
    return orientation, size


def _uiso_all_frozen(doc: TopasDocument, stage: RefinementStage) -> bool:
    """その段が「**全相で Uiso を凍結した結果**、何も解放しない uiso 段」か (#211)。

    GSAS 経路の `_uiso_all_frozen` と同じ判定 (段に ``uiso`` の**キーがあるか**で見る —
    値の真偽で見ると ``{"uiso": 0}`` のような値付きの段で GSAS と印が食い違う)。相が 1 つも
    無いときは False (**空を「正常」と答えない**)。
    """
    if "uiso" not in stage.flags or not doc.phases:
        return False
    return all(
        phase.beq_release_labels is not None and not phase.beq_release_labels
        for phase in doc.phases
    )


_CELL_ORDER = ("a", "b", "c", "al", "be", "ga")
_DEFAULT_ANGLES = {"al": 90.0, "be": 90.0, "ga": 90.0}


# ------------------------------------------------ 逐次経路の出発値 (#249)


def _reference_source(param: Param) -> "str | None":
    """従属軸 (``=Get(a);``) が参照する独立軸の名前。参照でない・読めない式なら None。

    式の形は `structure._cell_block` が決める。読む側をここ 1 か所にしておく (読み手が
    ばらばらだと、式の形が変わったとき一部だけが黙って 0/None に落ちる)。
    """
    if not param.is_reference or not param.expression:
        return None
    match = re.fullmatch(r"Get\((\w+)\)", param.expression.strip())
    return match.group(1) if match else None


def _starting_cell(phase: TopasPhase) -> "tuple[float, float, float, float, float, float]":
    """相の出発格子を (a,b,c,α,β,γ) で返す (従属軸 ``=Get(a);`` は独立軸の値で解く)。"""
    values: dict[str, float] = {}
    for axis in _CELL_ORDER:  # 参照先 (a/al) は参照元 (b,c/be,ga) より前に来る
        param = phase.cell.get(axis)
        if param is None:
            values[axis] = _DEFAULT_ANGLES.get(axis, 0.0)
        elif param.is_reference:
            source = _reference_source(param)
            values[axis] = values.get(source, 0.0) if source else 0.0
        else:
            values[axis] = float(param.value)
    return tuple(values[axis] for axis in _CELL_ORDER)  # type: ignore[return-value]


def _reference_from_seed(
    phase: TopasPhase, seed: Sequence[float]
) -> "tuple[float, float, float, float, float, float]":
    """種を渡した相の格子妥当性の参照 (GSAS `run_auto_rietveld` と同じ: 角が無ければ CIF の角)。"""
    cell = list(_starting_cell(phase))
    for index, value in enumerate(tuple(seed)[: len(_CELL_ORDER)]):
        cell[index] = float(value)
    return tuple(cell)  # type: ignore[return-value]


def _seed_cell(phase: TopasPhase, seed: Sequence[float]) -> TopasPhase:
    """出発格子を種 (``initial_cells``) の値にする。

    **独立な軸だけ**に書く (`flags.free_cell_axes`)。従属軸 (``b =Get(a);``) に値を書くと
    結束が切れ、特殊値に固定した角 (単斜の α/γ・六方の γ) に書くと種の丸め (89.9999…) で
    特殊値から外れる。
    """
    free = free_cell_axes(phase)
    cell = dict(phase.cell)
    for axis, value in zip(_CELL_ORDER, seed):
        if axis in free:
            cell[axis] = replace(cell[axis], value=float(value))
    return phase.with_updates(cell=cell)


def _seed_fractions(doc: TopasDocument, fractions: "Mapping[str, float]") -> TopasDocument:
    """相分率の種 (``initial_fractions``) を、種を渡した相の出発 ``scale`` に比で配る。

    TOPAS の相分率は相ごとの ``scale`` そのもので和の拘束が無い。GSAS の HAP Scale のように
    相対値をそのまま書くと出発 scale の桁が崩れるので、**種を渡した相の出発 scale の合計**を
    保ったまま比で配り直す (ヒストグラムごと)。数でない・非有限・負・未知の相名は使わず、使える
    値の和が 0 以下なら文書をそのまま返す (fail-open)。

    分率がちょうど 0 の相は scale 0 から始まる (GSAS も HAP Scale に 0 を書く)。前フレームで
    消えた相を消えたまま始めるのは種の意味どおりで、床を設けると「種を渡したのに別の値で
    始まる」になる。
    """
    names = {phase.phase_name for phase in doc.phases}
    usable: dict[str, float] = {}
    for name, value in fractions.items():
        if name not in names:
            continue
        try:
            val = float(value)
        except (TypeError, ValueError):
            continue  # JSON 往復の null・文字列 — 種にできない値として扱う
        if math.isfinite(val) and val >= 0.0:
            usable[name] = val
    total = sum(usable.values())
    if total <= 0.0:
        return doc
    histograms = []
    for hist in doc.histograms:
        terms = dict(hist.phase_terms)
        starts = {
            name: (terms.get(name) or PhaseHistogramTerms()).scale or Param(DEFAULT_SCALE)
            for name in usable
        }
        budget = sum(start.value for start in starts.values())
        for name, start in starts.items():
            terms[name] = (terms.get(name) or PhaseHistogramTerms()).with_updates(
                scale=replace(start, value=budget * usable[name] / total)
            )
        histograms.append(hist.with_updates(phase_terms=terms))
    return doc.with_updates(histograms=tuple(histograms))


def _check_occupancy_range(occupancies: "Mapping[str, Mapping[str, float]] | None") -> None:
    """占有率の種の範囲 (GSAS と同じく精密化の前に止める: 物理的に不可能な要求)。"""
    for phase_name, values in (occupancies or {}).items():
        for label, value in values.items():
            number = float(value)
            if math.isfinite(number) and not 0.0 <= number <= 1.0 + 1e-9:
                raise TopasInputError(
                    f"初期占有率が物理範囲 [0,1] を外れています: {phase_name}/{label} = {value}"
                )


def _seed_occupancies(
    doc: TopasDocument, occupancies: "Mapping[str, Mapping[str, float]]"
) -> TopasDocument:
    """占有率の種を書く (値だけ。解放フラグは占有率段が決める — GSAS と同じ)。

    組 (混合占有・等値・和) の原子の占有率は 1 つの式 (``x`` と ``1-x`` 等) で書かれるので、1 原子だけ
    種を書くと組の拘束と食い違う。黙って片方を書かず `TopasInputError` で止める。
    """
    phases = []
    for phase in doc.phases:
        values = {
            label: float(v) for label, v in occupancies.get(phase.phase_name, {}).items()
            if math.isfinite(float(v))
        }
        grouped = {
            label
            for groups in (phase.mixed_occupancy_groups, phase.occupancy_equiv_groups,
                           phase.occupancy_parent_sum_groups)
            for group in groups for label in group
        }
        constrained = sorted(label for label in values if label in grouped)
        if constrained:
            raise TopasInputError(
                f"相 {phase.phase_name!r} の {constrained} は占有率の組 (混合占有・等値・和) の原子で、"
                "1 原子だけ種を書くと組の拘束と食い違います。組を外すか、種を外してください"
            )
        sites = tuple(
            replace(site, occupancy=replace(site.occupancy, value=values[site.label]))
            if site.label in values and not site.occupancy.is_reference else site
            for site in phase.sites
        )
        phases.append(phase.with_updates(sites=sites))
    return doc.with_updates(phases=tuple(phases))


def _content_constraint_terms(
    doc: TopasDocument, coefficients: "Mapping[str, float]"
) -> "tuple[tuple[str, float], ...]":
    """張れる係数だけ (相の順) を残す。2 相未満・全係数 ~0 なら空 (GSAS `_apply_content_constraint` と同じ)。"""
    terms = tuple(
        (phase.phase_name, float(coefficients[phase.phase_name]))
        for phase in doc.phases
        if phase.phase_name in coefficients and math.isfinite(float(coefficients[phase.phase_name]))
    )
    if len(terms) < 2 or not any(abs(c) > 1e-12 for _, c in terms):
        return ()
    # 【従属側 (末尾) は係数が 0 でない相】: 末尾の相の scale を ``−Σ… / (c·V)`` で書くので、
    #   xᵢ = x_total の相 (c ≈ 0) が末尾に来ると 0 除算になる。0 でない最後の相を末尾へ回す。
    last = max(i for i, (_, c) in enumerate(terms) if abs(c) > 1e-12)
    return (*terms[:last], *terms[last + 1:], terms[last])


def _live_phase_fractions(doc: TopasDocument) -> "dict[str, float] | None":
    """相名→相分率 (先頭ヒストグラムの ``scale`` を和 = 1 に正規化)。取れなければ None。

    値は**直前に受理した段の精密化値** (`TopasDocument.carried_values`)、無ければ出発値。
    GSAS の `_phase_fraction_map` (live な HAP Scale) に当たる。単相は 1.0。
    """
    if not doc.phases or not doc.histograms:
        return None
    if len(doc.phases) == 1:
        return {doc.phases[0].phase_name: 1.0}
    if doc.content_constraint:
        return None  # 相間拘束で式になった scale は値を持たない (fail open)
    first = doc.histograms[0]
    raw: dict[str, float] = {}
    for phase in doc.phases:
        start = (first.phase_terms.get(phase.phase_name) or PhaseHistogramTerms()).scale or (
            Param(DEFAULT_SCALE)
        )
        key = start.name or scale_param_name(phase.phase_name, 0)
        value = float(doc.carried_values.get(key, start.value))
        raw[phase.phase_name] = value if math.isfinite(value) and value > 0.0 else 0.0
    total = sum(raw.values())
    if total <= 0.0:
        return None
    return {name: value / total for name, value in raw.items()}


def _auto_frozen_cells(
    doc: TopasDocument, stage: RefinementStage, threshold: "float | None"
) -> "tuple[str, ...]":
    """この段で分率が閾値未満のため格子を解放しない相 (``auto_freeze_minor_cells``, Issue #80)。

    格子を解放する段でだけ判定する。規則は GSAS と共有 (`stagepolicy.should_refine_cell`)。
    手動凍結 (``refine_cell=False``) は自動凍結として数えない (GSAS `_apply_stage` の
    ``auto_frozen`` と同じ)。分率が取れなければ凍結しない (fail open)。
    """
    if threshold is None or stage.flags.get("cell") in (None, False):
        return ()
    fractions = _live_phase_fractions(doc) or {}
    return tuple(
        phase.phase_name
        for phase in doc.phases
        if phase.refine_cell
        and not should_refine_cell(True, fractions.get(phase.phase_name), threshold)
    )


def _cell_strain_from_records(
    records: TopasRecords,
) -> "tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]":
    """``cell_strain`` レコードを (値, esd) の 相→``"<軸>_h<索引>"`` マップ 2 本へ畳む。

    **ε は per-histogram の量**なので索引をキーに残す (相名+軸だけだと joint で後勝ちになる)。
    **esd も運ぶ** — ε が ±0.002% なのか ±0.4% (未決定) なのかで意味が反転する。

    キーは ``<相名>/<軸>/h<索引>`` だが、**相名に ``/`` が入りうる**ので後ろ 2 つを軸と索引と
    見なし、残りを相名へ戻す (末尾から数える)。3 つ未満だけを壊れたレコードとして落とす。
    """
    values: dict[str, dict[str, float]] = {}
    esds: dict[str, dict[str, float]] = {}
    for key, (value, esd) in records.keyed.get("cell_strain", {}).items():
        parts = key.split("/")
        if len(parts) < 3:
            continue
        phase, axis, hist = "/".join(parts[:-2]), parts[-2], parts[-1]
        values.setdefault(phase, {})[f"{axis}_{hist}"] = value
        if esd is not None and math.isfinite(esd) and esd > 0.0:
            esds.setdefault(phase, {})[f"{axis}_{hist}"] = esd
    return values, esds


def refined_cells_from_records(
    records: TopasRecords,
    doc: TopasDocument,
    reference_cells: "Mapping[str, tuple[float, ...]] | None" = None,
) -> "dict[str, tuple[float, float, float, float, float, float]]":
    """``Out()`` が吐いたセルレコードから精密化後セルを組む。

    **`backends.topas.TopasBackend` も使う** (#180): 従属軸の解決を別実装で持つと、
    片方だけが「格子が動かなかった」ように見える結果を返すようになる。

    従属軸 (``b =Get(a);``) は Out に出していないので、参照式から独立変数を引いて復元する。
    回収できなかった相は参照セルへフォールバックする (**空にしない** — validity ゲートが
    「取れなかった」と「動かなかった」を区別できなくなるため)。
    """
    cells = records.keyed.get("cell", {})
    resolved: dict[str, tuple[float, float, float, float, float, float]] = {}
    for phase in doc.phases:
        name = phase.phase_name
        values: dict[str, float] = {}
        for axis in phase.cell:
            record = cells.get(f"{name}/{axis}")
            if record is not None:
                values[axis] = record[0]
        if not values:
            continue
        for axis, param in phase.cell.items():
            if axis in values:
                continue
            # ``Get(a)`` → 独立変数 a の精密化後値を使う。
            source = _reference_source(param)
            if source is not None and source in values:
                values[axis] = values[source]
                continue
            values[axis] = param.value
        resolved[name] = tuple(  # type: ignore[assignment]
            values.get(axis, _DEFAULT_ANGLES.get(axis, 0.0)) for axis in _CELL_ORDER
        )
    for name, cell in (reference_cells or {}).items():
        resolved.setdefault(name, tuple(cell))  # type: ignore[arg-type]
    return resolved


def _count_observations(histograms: Sequence[HistogramSpec], workdir: Path) -> int:
    """精密化に用いた観測点数 (レンジ制限・除外区間を反映)。

    TOPAS には点数を返す ``Get()`` キーが無いため、**自分で書き出した ``.xye``** から数える。
    BIC の dof に効くので 0 のままにしない。
    """
    total = 0
    for index, spec in enumerate(histograms):
        path = workdir / f"hist{index}.xye"
        if not path.is_file():
            continue
        x = np.array(
            [float(line.split()[0]) for line in path.read_text().splitlines() if line.strip()]
        )
        mask = np.ones(x.shape, dtype=bool)
        if spec.two_theta_limits is not None:
            low, high = spec.two_theta_limits
            mask &= (x >= low) & (x <= high)
        for low, high in spec.excluded_regions:
            mask &= ~((x >= low) & (x <= high))
        total += int(mask.sum())
    return total


_COORD_AXES = ("x", "y", "z")
#: ``(相, ラベル)`` → 軸 → 値 / esd (組み立て途中の座標)。
_AxisValues = dict[tuple[str, str], dict[str, float]]
_AxisEsds = dict[tuple[str, str], dict[str, "float | None"]]


def _atom_coord_maps(
    records: "TopasRecords | None", doc: TopasDocument
) -> "tuple[dict[str, dict[str, CoordTriple]], dict[str, dict[str, CoordEsd]], tuple[str, ...]]":
    """文書の全サイトについて相→ラベル→(x,y,z) と同型の esd を組む。

    値は ``coord`` (最後に受理した段で解放した軸) と ``coord_unrefined`` (解放しなかった軸) の
    両方から採る — どちらも TOPAS がその run で使った値である。GSAS 経路が原子行を読むのと
    同じく、**精密化したかどうかによらず全原子が載る**。esd は GSAS と同じ 3 状態
    (`atomrows.coord_esd_state`): 正の su / サイト対称で固定 (``0.0``,
    `TopasSite.fixed_coord_axes`) / それ以外 (``None`` = この精密化では決まっていない)。

    **欠けた軸を 0.0 で埋めない**: 3 軸そろわない原子は載せず、3 つ目の戻り値で名前を返す
    (呼び出し側が validity の警告と ledger に残す — 0.0 は実在する座標値なので、埋めると誤った
    位置を黙って返し、黙って落とすと原子が消えたことが見えない)。

    :param records: 最後に受理した run のレコード。**None = 受理した run が無い** (全段が
        revert/失敗)。そのときは文書の出発値を返す — 受理しなければ持ち越し (#218) も起きない
        ので、各サイトの `Param` の値がそのまま TOPAS に渡した値である (GSAS も精密化前の
        原子行を返す; `refined_cells` が参照セルへ戻るのと同じ扱い)。
    :param doc: 最後に受理した段の文書 (サイトの一覧と固定軸の判定に使う)。
    :returns: ``(座標, esd, 組めなかった原子 ["相/ラベル (欠けた軸)"])``
    """
    values, esds = _coord_records(records) if records is not None else _starting_coords(doc)
    coords: dict[str, dict[str, CoordTriple]] = {}
    coord_esd: dict[str, dict[str, CoordEsd]] = {}
    gaps: list[str] = []
    for phase in doc.phases:
        name = phase.phase_name
        for site in phase.sites:
            axes = values.get((name, site.label), {})
            missing = [axis for axis in _COORD_AXES if axis not in axes]
            if missing:
                gaps.append(f"{name}/{site.label} ({','.join(missing)})")
                continue
            site_esds = esds.get((name, site.label), {})
            x, y, z = (axes[axis] for axis in _COORD_AXES)
            ex, ey, ez = (
                coord_esd_state(site_esds.get(axis), symmetry_fixed=axis in site.fixed_coord_axes)
                for axis in _COORD_AXES
            )
            coords.setdefault(name, {})[site.label] = (x, y, z)
            coord_esd.setdefault(name, {})[site.label] = (ex, ey, ez)
    return coords, coord_esd, tuple(gaps)


def _coord_records(records: TopasRecords) -> "tuple[_AxisValues, _AxisEsds]":
    """座標レコード → ``(相, ラベル)`` → 軸 → 値 / esd。"""
    values: _AxisValues = {}
    esds: _AxisEsds = {}
    for kind in ("coord_unrefined", "coord"):  # 後に読む ``coord`` (精密化値) が勝つ
        for key, (value, esd) in records.keyed.get(kind, {}).items():
            parts = key.split("/")
            if len(parts) < 3:
                continue
            # 【相名に ``/`` が入りうる】: 後ろ 2 つをラベルと軸と見なし、残りを相名へ戻す
            #   (`_cell_strain_from_records` と同じ)。「3 つでなければ捨てる」にすると、その相の
            #   座標が丸ごと黙って消える。
            phase, label, axis = "/".join(parts[:-2]), parts[-2], parts[-1]
            values.setdefault((phase, label), {})[axis] = value
            # 未精密化の値は su を持たない (書式に esd を付けていないが、規則として明示する)。
            esds.setdefault((phase, label), {})[axis] = esd if kind == "coord" else None
    return values, esds


def _starting_coords(doc: TopasDocument) -> "tuple[_AxisValues, _AxisEsds]":
    """受理した run が無いときの座標 = 各サイトの `Param` の値 (esd は無し)。

    参照式の座標は値を持たないので載せない (呼び出し側が欠落として報告する)。
    """
    values: _AxisValues = {}
    for phase in doc.phases:
        for site in phase.sites:
            values[(phase.phase_name, site.label)] = {
                axis: param.value
                for axis, param in zip(_COORD_AXES, (site.x, site.y, site.z))
                if not param.is_reference
            }
    return values, {}


def _atom_scalar_maps(
    records: TopasRecords, kind: str
) -> "tuple[dict[str, dict[str, float]], dict[str, dict[str, float | None]]]":
    """``occ`` / ``beq`` レコードを相→ラベル→値 と同型の esd へ畳む。

    esd は座標と同じ規則 (`coord_esd_state`) で、正の su 以外は None (0 を「厳密に決まった」と
    名乗らせない)。GSAS 経路 (`esds_from_cov_data`) と同じ 2 状態。
    """
    values: dict[str, dict[str, float]] = {}
    esds: dict[str, dict[str, "float | None"]] = {}
    for key, (value, esd) in records.keyed.get(kind, {}).items():
        phase, _, label = key.partition("/")
        if not label:
            continue
        values.setdefault(phase, {})[label] = value
        esds.setdefault(phase, {})[label] = coord_esd_state(esd, symmetry_fixed=False)
    return values, esds


def _cell_esd_map(
    records: TopasRecords, doc: TopasDocument
) -> "dict[str, tuple]":
    """``cell`` レコードの esd を GSAS 契約と同じ 6 要素 (a,b,c,al,be,ga) 順に並べる。

    従属軸 (``b =Get(a);``) は独立変数と同じ esd を持つ (同一パラメータだから)。
    出していない角は ``None`` (対称固定なので「決まっていない」ではなく「変数でない」)。
    """
    cells = records.keyed.get("cell", {})
    out: dict[str, tuple] = {}
    for phase in doc.phases:
        name = phase.phase_name
        if not any(p.refine for p in phase.cell.values() if not p.is_reference):
            # 【精密化していない格子の esd を捏造しない】: 固定した ``prm`` にも TOPAS は ``Out``
            #   で esd 0 を書くが、それは「精密化して 0 に決まった」ではない。GSAS 経路と同じく
            #   **None × 6** (`refine_cell=False` / 格子段が revert された / ``freeze_others``)。
            #   ``doc`` は最後に受理した段の文書なので、revert も自然に反映される。
            if any(f"{name}/{axis}" in cells for axis in phase.cell):
                out[name] = (None,) * len(_CELL_ORDER)
            continue
        per_axis: dict[str, "float | None"] = {}
        for axis, param in phase.cell.items():
            record = cells.get(f"{name}/{axis}")
            if record is not None:
                per_axis[axis] = record[1]
            elif param.is_reference and param.expression:
                lead = _reference_source(param)
                source = cells.get(f"{name}/{lead}") if lead else None
                per_axis[axis] = source[1] if source else None
        if per_axis:
            out[name] = tuple(per_axis.get(a) for a in _CELL_ORDER)
    return out


def _contact_warnings(
    specs: "Sequence[PhaseSpec]",
    *,
    refined_cells: "Mapping[str, tuple[float, ...]]",
    atom_coords: "Mapping[str, Mapping[str, Sequence[float]]]",
    atom_occupancy: "Mapping[str, Mapping[str, float]]",
) -> tuple[str, ...]:
    """精密化後の座標で近すぎる原子の対を警告する (GSAS 経路と同じ検査, #198)。

    対称操作は精密化に使ったもの (`result_export.source_symops`) をそのまま使う。
    """
    from ..autorietveld.cif_normalize import read_structure_cif
    from ..autorietveld.contacts import SiteAtom, short_contact_warnings
    from ..site_symmetry import parse_symop

    out: list[str] = []
    for spec in specs:
        name = spec.phase_name
        try:
            structure = read_structure_cif(spec.structure_path)
            coords, occ = atom_coords.get(name, {}), atom_occupancy.get(name, {})
            atoms = [
                SiteAtom(at.label, at.type_symbol, tuple(float(v) for v in coords[at.label]),
                         float(occ.get(at.label, at.occ)))
                for at in structure.atoms if at.label in coords
            ]
            _, symops = source_symops(structure)
            out.extend(short_contact_warnings(
                name, atoms, [parse_symop(op) for op in symops], refined_cells[name]
            ))
        except Exception as exc:  # noqa: BLE001 — 観測の失敗でフィットを落とさない。黙りもしない
            out.append(f"相 {name!r}: 原子間距離を検査できませんでした ({type(exc).__name__}: {exc})")
    return tuple(out)


def _validity(
    *,
    refined_cells: "Mapping[str, tuple[float, ...]]",
    reference_cells: "Mapping[str, tuple[float, ...]] | None",
    atom_uiso: "Mapping[str, Mapping[str, float]]",
    atom_occupancy: "Mapping[str, Mapping[str, float]]",
    weight_fractions: "Mapping[str, float]",
    converged: bool,
    extra_warnings: tuple[str, ...] = (),
    extra_checks: "tuple[tuple[str, bool, str], ...]" = (),
) -> ValidityReport:
    """物理妥当性ゲート。**GSAS 経路と同じ `check_validity` を使う** (中立層の共用)。

    これを繋がないと「Rwp は下がったが Uiso が負・占有率が 1 超」という結果が**合格として
    返る**。実 fluoroapatite で実際にそうなった (占有率を全解放していた頃、Rwp 10.1 に見えて
    占有率 0.68-2.24)。精密化の良し悪しを Rwp だけで判定しないための要。
    """
    from ..autorietveld.validity import check_validity

    report = check_validity(
        refined_cells={k: tuple(v) for k, v in refined_cells.items()},
        reference_cells={k: tuple(v) for k, v in (reference_cells or {}).items()},
        # `check_validity` は相名→**値の並び**を取る (ラベルではなく添字で報告する既存契約)。
        uiso={ph: list(vals.values()) for ph, vals in atom_uiso.items()},
        occupancies={ph: list(vals.values()) for ph, vals in atom_occupancy.items()},
        # 【並びで渡す】: `check_validity` は相分率を**値の列**で取る。dict を渡すと
        #   ``sum()`` がキー (相名) を足そうとして TypeError になる。単相では和=1 検査が
        #   たまたま通り、**多相で初めて落ちる** (T4 NAC+CaF2 で露見)。
        phase_fractions=list(weight_fractions.values()) or None,
        converged=converged,
    )
    if extra_warnings or extra_checks:
        from dataclasses import replace as _replace

        report = _replace(
            report,
            passed=report.passed and all(ok for _, ok, _ in extra_checks),
            checks=(*report.checks, *extra_checks),
            warnings=(*report.warnings, *extra_warnings),
        )
    return report


def _gaussian_width_checks(doc: TopasDocument) -> "tuple[tuple[str, bool, str], ...]":
    """採用した TCHZ のガウス幅² が測定範囲で ≥ 0 か (#291)。

    INP 側では ``w`` に幅² ≥ 0 の下限式を張る (`topas.instrument._tchz_w_bounds`) が、TOPAS は
    **固定パラメータに min/max を掛けない** — ``profile: ['U']`` のように w を凍結して u だけ
    動かすと下限は効かない。TCHZ は幅を ``Sqrt(Abs(…))`` で計算するので負の幅² でも当てはまり、
    Rwp からは見えない。そこで最後に採用した値 (持ち越し済み) を Python 側でも検める。

    範囲は `TopasHistogram.two_theta_span` (INP を組むときに測った 2θ 両端 = TOPAS の
    ``X1``/``X2``)。TOF (TCHZ でない) と範囲の無いヒストグラムは検査しない。
    """
    checks: list[tuple[str, bool, str]] = []
    for index, hist in enumerate(doc.histograms):
        span = hist.two_theta_span
        if hist.is_tof or span is None:
            continue
        for phase_name, terms in hist.phase_terms.items():
            values = tchz_values(terms.peak_type or "", doc.carried_values)
            if not values or not {"u", "v", "w", "z"} <= set(values):
                continue
            minimum = tchz_gaussian_width_sq_min(
                values["u"], values["v"], values["w"], values["z"], span
            )
            # 【許容は係数の桁に比例させる】: 下限に張り付いた解の真の最小は 0 で、丸めた値から
            #   計算し直すと負の端数が出る (絶対値の許容だと物理的な解を落とす)。
            ok = minimum >= -tchz_width_sq_tolerance(
                values["u"], values["v"], values["w"], values["z"], span
            )
            checks.append((
                f"TCHZ ガウス幅² ≥ 0 ({phase_name}, h{index})",
                ok,
                f"2θ {span[0]:g}–{span[1]:g}° での最小 {minimum:.4g} 度² "
                f"(u={values['u']:.4g}, v={values['v']:.4g}, w={values['w']:.4g}, z={values['z']:.4g})"
                + ("" if ok else (
                    " — 負の幅² は TOPAS が Abs で当てはめた非物理な分解能関数。w の下限は w を解放した"
                    "段でしか効かない (TOPAS は固定パラメータに min/max を掛けない) ので、profile 段を"
                    " ['U'] や ['U','V'] のように w 抜きで解放していないか確かめ、w も解放してください"
                )),
            ))
    return tuple(checks)
