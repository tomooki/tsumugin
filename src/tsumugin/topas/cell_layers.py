"""電池 operando セルの層補正 → TOPAS INP (設計 ``docs/design/topas-cell-layer-corrections`` §5) — 純関数。

`HistogramSpec.cell_layers` (`autorietveld.cell_layers.CellLayerStack`) を、xdd ごとのトップレベル共有
``prm`` (厚み・µ・入射面の変位 s₀ と各層の位置の式) と、各相の ``str`` に書く補正行へ写す。

**マクロを使わず展開形を書く**: Rowles の ``layermacros.inc`` はライセンス表記の無い配布物なので取り込まない。
加えて名前を受け取るマクロに ``=name;`` を渡すと ``Error loading sstring_in`` で落ちる (M12 の既知の制約,
`flags._apply_absorption`) ので、共有 prm を参照させる本件ではどのみちマクロを呼べない。展開形が
マクロと同じ ycalc を出すことは T0 で実測した (最大差 0.0; 設計 §5.3)。

**T0 実測 (tc.exe, 2026-11-03)** — 設計 §5.3 の 6 項目:

1. ``str`` 内の ``th2_offset`` は xdd 直下のゼロ点 ``th2_offset = ze0;`` と**加算**される
2. 同じ ``str`` 内の複数の ``scale_pks`` (選択配向の球面調和も ``scale_pks``) は**乗算**される
3. ``Th`` 依存の ``min`` を持つ ``user_defined_convolution`` が ``str`` 内で通る
4. 式中の共有 prm の名前参照は通る (``=name;`` を介さない)。従属 prm (``prm a = b - c;``) は ``.out`` に
   値なしで書き戻され、持ち越し (`topas.carry`) にも解放パラメータ数にも入らない
5. 正の ``th2_offset`` はピークを高角へ動かす (透過の s > 0 = 線源側 → 高角, Rowles 式 39 の規約どおり)
6. ``#include "layermacros.inc"`` でマクロを呼んだ INP と本展開形の ycalc が一致 (相対差 0.0)

半径 R は ``Rs`` キーワードではなく**数値で式に埋める** — ``Rs`` を書き換えると ``Simple_Axial_Model``
(``axial_conv`` は Rs/Rp を使う) の意味まで変わる。ω も数値で埋める (精密化しない)。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import numpy as np

from ..autorietveld.cell_layers import (
    CellLayerStack,
    PhaseAbsorption,
    ResolvedMu,
    cell_layer_warnings,
    phase_absorption,
    resolve_layer_mu,
)
from ..autorietveld.model import Geometry, HistogramSpec, RefinementStage
from ..errors import CellLayerOrphanPhaseError, TopasInputError
from .inp import Param, TopasDocument, TopasHistogram, TopasPhase, _fmt

__all__ = [
    "CellLayerReport",
    "SIN_BETA_MARGIN_DEG",
    "apply_cell_layers",
    "cell_displacement_name",
    "cell_displacement_reference_warnings",
    "cell_displacements_from_records",
    "check_cell_layer_specs",
    "check_cell_layer_stages",
    "displacement_box_problem",
    "layer_phase_mismatch",
    "layer_phase_problems",
]

#: 透過で 1/sin β (β = 180° − 2θ − ω) が発散する角の手前に取る余裕 [°]。データの 2θ_max がこれを
#: 超えると後置層・自層強度・プロファイルの式が NaN / 符号反転する。
SIN_BETA_MARGIN_DEG = 5.0

#: 補正行の目印の頭。行末のコメント ``' cl:h{i}:{項}:{層}`` 全体を `flags._phase_extras` の目印にする
#: (``scale_pks`` のような共通の部分文字列を目印にすると、前置層が 2 つある相で後の行が前の行を消す)。
MARKER_PREFIX = "cl:"


def cell_displacement_name(index: int) -> str:
    """ヒストグラム ``index`` の入射面の変位 s₀ の prm 名 (``cell_displacement`` 段が解放する)。"""
    return f"cl_h{index}_sd"


def _t(index: int, layer: str) -> str:
    return f"cl_h{index}_t_{layer}"


def _mu(index: int, layer: str) -> str:
    return f"cl_h{index}_mu_{layer}"


def _sd(index: int, layer: str) -> str:
    return f"cl_h{index}_sd_{layer}"


def _marker(index: int, term: str, layer: str) -> str:
    return f"' {MARKER_PREFIX}h{index}:{term}:{layer}"


# ---------------------------------------------------------------- 入口の検査


def layer_phase_mismatch(
    stack: "CellLayerStack", allowed: "Iterable[str]", required: "Iterable[str] | None" = None,
) -> "tuple[list[str], list[str]]":
    """層の相と精密化する相の食い違い ``(層に存在しない相, どの層にも属さない相)`` (どちらも昇順)。

    :param allowed: 層に書いてよい相 (層の相がこの外なら「存在しない相」= 綴り違い)
    :param required: どれかの層に属していなければならない相 (既定 = ``allowed`` 全部)

    単発の入口 (`check_cell_layer_specs`, フレームの相 = allowed = required) と系列の入口
    (`insitu.engine.check_series_layer_phases`, 系列の全相) が共有する — 同じ規則を 2 か所に書いて
    片方だけ直る事故を避ける。
    """
    names = set(allowed)
    needed = names if required is None else set(required)
    owned = set(stack.phase_layers)
    return sorted(owned - names), sorted(needed - owned)


def layer_phase_problems(
    stack: "CellLayerStack", allowed: "Iterable[str]", required: "Iterable[str] | None" = None,
) -> list[str]:
    """`layer_phase_mismatch` を利用者向けの文に (空 = 食い違いなし)。"""
    names = sorted(set(allowed))
    unknown, orphans = layer_phase_mismatch(stack, names, required)
    return [m for m in (_unknown_phase_message(unknown, names), _orphan_phase_message(orphans)) if m]


def _unknown_phase_message(unknown: "list[str]", names: "list[str]") -> str:
    if not unknown:
        return ""
    return f"層に存在しない相 {unknown} があります (綴り違いの無言 no-op を避けるため止めます; 相は {names})"


def _orphan_phase_message(orphans: "list[str]") -> str:
    if not orphans:
        return ""
    return (
        f"相 {orphans} がどの層にも属していません — 黙って無補正にするとその相だけ格子が"
        "系統的にずれるので、層の phases に入れてください (純吸収体の層には相を置かなくてよい)"
    )


def displacement_box_problem(stack: "CellLayerStack", geometry: Geometry) -> str:
    """s₀ が光学系ごとの箱 (#295) の外なら理由 (内なら ``""``)。"""
    return stack.entry_displacement_problem(geometry is not Geometry.BRAGG_BRENTANO)


def check_cell_layer_specs(
    histograms: "Sequence[HistogramSpec]", phase_names: "Sequence[str]"
) -> None:
    """層の指定を**データを読む前に**検める (設計 §4.3)。該当を 1 度に全部名指す。

    :raises TopasInputError: 相が層に属さない / 2 層に属する / 層に存在しない相 / 吸収層との併用 /
        TOF / µ の直接指定の無い中性子 / 反射で ``profile`` 項 / s₀ が光学系ごとの箱の外 (#295)
    """
    names = set(phase_names)
    problems: list[str] = []  # 置き忘れ (どの層にも属さない相) 以外の問題
    orphaned: list[str] = []  # 置き忘れ — 種類で分けて持つ (例外の型を件数でなく種類で決める)
    for index, spec in enumerate(histograms):
        stack = spec.cell_layers
        if stack is None:
            continue
        where = f"ヒストグラム {index}"
        unknown, orphans = layer_phase_mismatch(stack, names)
        if unknown:
            problems.append(f"{where}: {_unknown_phase_message(unknown, sorted(names))}")
        if orphans:
            orphaned.append(f"{where}: {_orphan_phase_message(orphans)}")
        if spec.absorber_layers:
            problems.append(
                f"{where}: cell_layers と absorber_layers は併用できません (同じ窓を 2 度吸収させる)。"
                "窓・電解液は cell_layers の相を持たない層として書いてください"
            )
        if spec.radiation.is_tof:
            problems.append(f"{where}: cell_layers は角度分散の式なので TOF には当てられません")
        elif spec.radiation.is_neutron:
            missing = [layer.name for layer in stack.layers if layer.mu_cm is None]
            if missing:
                problems.append(
                    f"{where}: 中性子では µ を構造から解けません (X 線の断面積で解くため)。層 {missing} に "
                    "mu_cm を直接与えてください"
                )
        box_problem = displacement_box_problem(stack, spec.geometry)
        if box_problem:
            problems.append(f"{where}: {box_problem}")
        if spec.geometry is Geometry.BRAGG_BRENTANO and "profile" in stack.terms_for(False):
            problems.append(
                f"{where}: 反射の profile 項 (薄層の深さ方向の広がり) は v1 未実装です。terms から profile を"
                "外してください (Bruker の反射参照も使っていません)"
            )
    if problems or orphaned:
        # 置き忘れ**だけ**なら専用の型で (逐次解析の相追加トライアルが「その候補の棄却」として捕まえる;
        # 自動同定で入る相は層に書けない — #289)。他の問題 (綴り違い・µ・光学系) が混ざれば通常の型 —
        # 入力の誤りを「候補の棄却」に見せない。TopasInputError の子なので従来の捕まえ方とも互換。
        error = TopasInputError if problems else CellLayerOrphanPhaseError
        raise error("cell_layers の指定を受け付けられません — " + "; ".join(orphaned + problems))


def check_cell_layer_stages(
    histograms: "Sequence[HistogramSpec]", stages: "Sequence[RefinementStage]"
) -> None:
    """層の補正と段の組み合わせを検める (精密化の前)。

    :raises UnsupportedStageFlagError: ``cell_layers`` と ``absorption`` 段 (円筒 µR) の併用 = 吸収モデルの
        二重化 / ``cell_layers`` が無いのに ``cell_displacement`` 段
    """
    from .flags import UnsupportedStageFlagError

    with_layers = [i for i, spec in enumerate(histograms) if spec.cell_layers is not None]
    for stage in stages:
        if with_layers and stage.flags.get("absorption"):
            raise UnsupportedStageFlagError(
                f"(段 '{stage.label}') absorption 段 (円筒 µR) は cell_layers (ヒストグラム {with_layers}) と"
                "併用できません — 吸収を 2 つのモデルで二重に掛けることになります"
            )
        if stage.flags.get("cell_displacement") and not with_layers:
            raise UnsupportedStageFlagError(
                f"(段 '{stage.label}') cell_displacement 段は cell_layers を持つヒストグラムが無いと何も"
                "解放しません (無言 no-op を避けるため止めます)"
            )


def cell_displacement_reference_warnings(
    histograms: "Sequence[HistogramSpec]", phases: "Sequence[object]",
    stages: "Sequence[RefinementStage]",
) -> "tuple[str, ...]":
    """s₀ を決める基準が無いまま ``cell_displacement`` 段を回すときの警告 (設計 §6.1; 拒否はしない)。

    s₀ と全相共通の格子のずれはほぼ縮退する — 透過では s₀ の効き (∝ sin2θ) と格子のずれ (∝ tanθ) の比が
    2cos²θ で、Mo の 2θ ≲ 40° では 12% しか変わらない。スタック内に格子を固定した相
    (``refine_cell=False``、通常は集電体を内部標準にする) が無いと s₀ は格子に吸われてほぼ決まらない。
    広い 2θ 範囲なら分離できるので止めはしない。
    """
    if not any(stage.flags.get("cell_displacement") for stage in stages):
        return ()
    frozen = {getattr(p, "phase_name") for p in phases if not getattr(p, "refine_cell", True)}
    out = []
    for index, spec in enumerate(histograms):
        stack = spec.cell_layers
        if stack is None or not stack.refine_displacement:
            continue
        if not frozen & set(stack.phase_layers):
            out.append(
                f"cell_layers (ヒストグラム {index}): 格子を固定した相 (refine_cell=False) がスタックに無いまま "
                "入射面の変位 s₀ を解放します — s₀ は全相共通の格子のずれとほぼ縮退するので、既知の格子の相 "
                "(集電体の Cu/Al 箔など) を 1 つ固定して内部標準にしてください"
            )
    return tuple(out)


# ---------------------------------------------------------------- µ の解決


def _phase_absorption_of(phase: TopasPhase, wavelength_A: float) -> PhaseAbsorption:
    """TOPAS の相 (対称展開の多重度 × 占有率・出発格子) から吸収の性質を求める。"""
    from .engine import _starting_cell

    atoms: dict[str, float] = {}
    for site in phase.sites:
        multiplicity = phase.site_multiplicity.get(site.label)
        if multiplicity is None:
            raise TopasInputError(
                f"相 {phase.phase_name!r} のサイト {site.label!r} の多重度が分からないので µ を解けません"
            )
        occupancy = site.occupancy.value
        atoms[site.element] = atoms.get(site.element, 0.0) + multiplicity * occupancy
    a, b, c, al, be, ga = _starting_cell(phase)
    ca, cb, cg = (math.cos(math.radians(x)) for x in (al, be, ga))
    volume = a * b * c * math.sqrt(max(1 - ca * ca - cb * cb - cg * cg + 2 * ca * cb * cg, 0.0))
    try:
        return phase_absorption(atoms, volume, wavelength_A)
    except (ValueError, AttributeError) as exc:
        raise TopasInputError(f"相 {phase.phase_name!r} の µ を解けません: {exc}") from exc


def _resolve_stack(
    stack: CellLayerStack, phases: "Sequence[TopasPhase]", wavelength_A: "float | None"
) -> "tuple[ResolvedMu, ...]":
    by_name = {p.phase_name: p for p in phases}
    absorption: dict[str, PhaseAbsorption] = {}
    out = []
    for layer in stack.layers:
        if layer.mu_cm is None:
            if wavelength_A is None:
                raise TopasInputError(f"層 {layer.name!r} の µ を解くための波長がありません")
            for name in layer.phases:
                if name not in absorption:
                    absorption[name] = _phase_absorption_of(by_name[name], wavelength_A)
        try:
            out.append(resolve_layer_mu(layer, absorption, wavelength_A or 0.0))
        except ValueError as exc:
            raise TopasInputError(f"cell_layers: {exc}") from exc
    return tuple(out)


# ---------------------------------------------------------------- INP への写像


@dataclass(frozen=True)
class CellLayerReport:
    """写像の副産物 (結果欄と warnings へ)。

    :param layer_mu: ヒストグラム → 層 → (層名, µ [1/cm], 出どころ)。層を持たないヒストグラムは空
    :param warnings: 入力として受け付けたが利用者に知らせる事柄
    """

    layer_mu: tuple[tuple[tuple[str, float, str], ...], ...]
    warnings: tuple[str, ...]


def _sin_beta(omega: float) -> str:
    """sin β = sin(180° − 2θ − ω) の TOPAS 式 (``Th`` はラジアンの θ)。"""
    return f"Sin((180 - 2 Th Rad - {_fmt(omega)}) Deg)"


def _phase_lines(
    stack: CellLayerStack, index: int, k: int, transmission: bool
) -> "list[tuple[str, str]]":
    """層 ``k`` にいる相の補正行を ``(行, 目印)`` の列で返す。"""
    layers = stack.layers
    layer = layers[k].name
    radius = _fmt(stack.radius_mm)
    omega = stack.incidence_deg
    sin_omega = f"Sin({_fmt(omega)} Deg)"
    terms = stack.terms_for(transmission)
    out: list[tuple[str, str]] = []

    def mut(name: str) -> str:
        return f"({_mu(index, name)} / 10) {_t(index, name)}"

    def add(term: str, which: str, body: str) -> None:
        marker = _marker(index, term, which)
        out.append((f"{body} {marker}", marker))

    if transmission:
        sin_beta = _sin_beta(omega)
        if "displacement" in terms:
            add("displacement", layer,
                f"th2_offset = ({_sd(index, layer)} / {radius}) (Sin(2 Th) / {sin_omega}) Rad;")
        if "pre_layers" in terms:
            for other in layers[:k]:
                add("pre_layers", other.name, f"scale_pks = Exp(-{mut(other.name)} / {sin_omega});")
        if "post_layers" in terms:
            for other in layers[k + 1:]:
                add("post_layers", other.name, f"scale_pks = Exp(-{mut(other.name)} / {sin_beta});")
        if "self_intensity" in terms:
            # 層内の平均減衰 (e^{-p} − e^{-q}) / (q − p), p = µt/sinβ, q = µt/sinω。p → q (対称に近い) は
            # 0/0 なので極限 e^{-p} に切り替える (`autorietveld.cell_layers.layer_intensity_factor` と同じ式)。
            p, q = f"({mut(layer)} / {sin_beta})", f"({mut(layer)} / {sin_omega})"
            add("self_intensity", layer,
                f"scale_pks = If(Abs({q} - {p}) < 1e-9, Exp(-{p}), (Exp(-{p}) - Exp(-{q})) / ({q} - {p}));")
        if "profile" in terms:
            # Rowles 式 36 (``Asymmetric_Transmission_Absorption_Correction`` の展開形)。畳み込みは TOPAS が
            # 規格化するので強度には効かない。X は畳み込みの変数 [°2θ] (≤ 0 = 深い側)。
            t, mu = _t(index, layer), _mu(index, layer)
            add("profile", layer,
                f"user_defined_convolution = Exp(-({mu} / 10) ((X {radius} / Sin(2 Th) Deg "
                f"({sin_omega} / {sin_beta} - 1) + ({t} / {sin_beta})))); "
                f"min = (-{t} / {radius}) (Sin(2 Th) / {sin_omega}) Rad; max 0")
    else:
        if "displacement" in terms:
            # TOPAS ``Specimen_Displacement`` と同じ式 (s > 0 = 試料の内側 → 低角)。
            add("displacement", layer, f"th2_offset = -2 ({_sd(index, layer)} / {radius}) Cos(Th) Rad;")
        if "pre_layers" in terms:
            for other in layers[:k]:
                add("pre_layers", other.name, f"scale_pks = Exp(-2 {mut(other.name)} / Sin(Th));")
        if "self_intensity" in terms:
            x = f"(2 {mut(layer)})"
            add("self_intensity", layer,
                f"scale_pks = If({x} < 1e-12, 1 / Sin(Th), (1 - Exp(-{x} / Sin(Th))) / {x});")
    return out


def _data_two_theta_max(hist: TopasHistogram, workdir: Path) -> float:
    path = Path(hist.data_path)
    if not path.is_absolute():
        path = workdir / path
    x = np.loadtxt(path, usecols=0, dtype=float, ndmin=1)
    top = float(np.max(x))
    if hist.two_theta_limits is not None:
        top = min(top, float(hist.two_theta_limits[1]))
    return top


def apply_cell_layers(
    doc: TopasDocument,
    specs: "Sequence[HistogramSpec]",
    wavelengths: "Sequence[float | None]",
    workdir: Path,
) -> "tuple[TopasDocument, CellLayerReport]":
    """``cell_layers`` を持つヒストグラムに層の prm と相ごとの補正行を張った文書を返す。

    s₀ (``cl_h{i}_sd``) は**固定で宣言する** — 解放は ``cell_displacement`` 段の担当
    (`flags.apply_stage`)。``refine_displacement=False`` の s₀ はどの段も解放しない。

    :param wavelengths: ヒストグラムごとの波長 [Å] (µ を構造から解く層があるときに要る)
    :raises TopasInputError: µ を解けない / 透過でデータの 2θ_max が 1/sinβ の発散に近すぎる
    """
    from .flags import _phase_extras

    histograms = list(doc.histograms)
    shared = list(doc.shared_params)
    fixed = set(doc.fixed_cell_displacements)
    layer_mu: list[tuple[tuple[str, float, str], ...]] = []
    warnings: list[str] = []
    for index, spec in enumerate(specs):
        stack = spec.cell_layers
        if stack is None:
            layer_mu.append(())
            continue
        transmission = spec.geometry is not Geometry.BRAGG_BRENTANO
        box_problem = displacement_box_problem(stack, spec.geometry)
        if box_problem:
            # 入口 (`check_cell_layer_specs`) を通らずに呼ばれても、TOPAS の min/max の外の出発値を書かない。
            raise TopasInputError(f"ヒストグラム {index}: {box_problem}")
        hist = histograms[index]
        if transmission and stack.terms_for(True) & {"post_layers", "self_intensity", "profile"}:
            limit = 180.0 - stack.incidence_deg - SIN_BETA_MARGIN_DEG
            top = _data_two_theta_max(hist, workdir)
            if top >= limit:
                raise TopasInputError(
                    f"ヒストグラム {index}: データの 2θ_max = {top:.2f}° が ω = {stack.incidence_deg}° の透過で "
                    f"1/sinβ が発散する角 (180° − 2θ − ω → 0) の手前 {limit:.1f}° を超えます — それより高角では "
                    "後置層・自層強度・プロファイルの式が NaN か符号反転します。two_theta_limits で 2θ 範囲を"
                    "切るか、ω を見直してください"
                )
        resolved = _resolve_stack(stack, doc.phases, wavelengths[index] if index < len(wavelengths) else None)
        layer_mu.append(tuple((layer.name, mu.mu_cm, mu.source) for layer, mu in zip(stack.layers, resolved)))
        warnings.extend(f"ヒストグラム {index}: {w}" for w in cell_layer_warnings(stack))

        for layer, mu in zip(stack.layers, resolved):
            shared.append(Param(layer.thickness_mm, name=_t(index, layer.name)))
            shared.append(Param(mu.mu_cm, name=_mu(index, layer.name)))
        # 箱は光学系ごと (#295): 透過は |s₀| ≤ max((10/280)·R·sinω, 2) mm (1 次式との差が 5e-4° 未満)、
        # 反射は ±2 mm。精密化は旧 ±2 mm と出発値 ±2 mm の包絡に絞る (s₀ は格子と縮退するので漂わせない)。
        start, lo, hi = stack.refine_bounds(transmission)
        shared.append(Param(
            start, refine=False, name=cell_displacement_name(index),
            minimum=lo, maximum=hi,
        ))
        if not stack.refine_displacement:
            fixed.add(cell_displacement_name(index))
        sign = "-" if transmission else "+"
        for k, layer in enumerate(stack.layers):
            expression = cell_displacement_name(index) if k == 0 else (
                f"{_sd(index, stack.layers[k - 1].name)} {sign} {_t(index, stack.layers[k - 1].name)}"
            )
            shared.append(Param(name=_sd(index, layer.name), expression=expression))

        for phase_name, k in stack.phase_layers.items():
            for line, marker in _phase_lines(stack, index, k, transmission):
                hist = _phase_extras(hist, phase_name, line, marker)
        hist = hist.with_updates(result_lines=(
            *hist.result_lines,
            f'Out({cell_displacement_name(index)}, "cell_displacement\\th{index}\\t%.8f", "\\t%.8f\\n")',
        ))
        histograms[index] = hist
    return (
        doc.with_updates(
            histograms=tuple(histograms), shared_params=tuple(shared),
            fixed_cell_displacements=frozenset(fixed),
        ),
        CellLayerReport(layer_mu=tuple(layer_mu), warnings=tuple(warnings)),
    )


def cell_displacements_from_records(
    keyed: "Mapping[str, Mapping[str, tuple[float, float | None]]]", count: int,
    specs: "Sequence[HistogramSpec]",
) -> "tuple[tuple[float | None, ...], tuple[float | None, ...]]":
    """``results.txt`` の ``cell_displacement`` レコード → (値, esd) をヒストグラム順に。

    層を持たないヒストグラムは None。固定 (解放していない) s₀ の esd は TOPAS が書かないので None
    (``Out`` は固定値の esd を 0 で書くので、0 以下は None に読む — 0.0 を捏造しない)。層があるのに値が
    無ければ None (欠けを 0 と読ませない)。
    """
    rows = keyed.get("cell_displacement", {})
    values: list[float | None] = []
    esds: list[float | None] = []
    for index in range(count):
        if index >= len(specs) or specs[index].cell_layers is None:
            values.append(None)
            esds.append(None)
            continue
        found = rows.get(f"h{index}")
        # 受理した段が 1 つも無い (レコードが無い) なら s₀ は INP に書いた出発値のまま — 固定の s₀ を消さず、
        # 箱の内へ寄せた値 (`refine_bounds`) を報告して書いた値と食い違わせない。
        if found is None:
            stack = specs[index].cell_layers
            values.append(stack.refine_bounds(specs[index].geometry is not Geometry.BRAGG_BRENTANO)[0])
        else:
            values.append(float(found[0]))
        esds.append(None if found is None or found[1] is None or found[1] <= 0 else float(found[1]))
    return tuple(values), tuple(esds)

