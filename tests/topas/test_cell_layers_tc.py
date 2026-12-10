"""電池セルの層補正を実 tc.exe で確かめる (設計 §7.1-2 と §7.2 の合成版)。

1. **INP 展開形 ↔ numpy 参照実装** (`autorietveld.cell_layers`): 計算のみ (``iters 0``) の ycalc から、
   強度の項は無補正との比 (反射ごとに一定の ``scale_pks`` なのでピーク頂点で比が係数そのもの)、
   位置の項は重心のずれ、プロファイルの項は重心のずれ (= 畳み込み核の 1 次モーメント) を読む。
2. **証人** (設計 §7.2): Cu 箔を内部標準 (格子固定) にして s₀ を決めると、下流の Al 箔の格子が真値へ
   戻る。補正なしでは外れる。符号や累積の向きを誤ると Al は逆向きに外れる (変異実証は PR に記録)。

観測は TOPAS 自身の前方模型 (`test_tied_coords_tc.py` と同じ作り方)。
"""

from __future__ import annotations

import math
import shutil
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from tsumugin.autorietveld.cell_layers import (
    CellLayer,
    CellLayerStack,
    layer_intensity_factor,
    layer_offset_deg,
    layer_profile_kernel,
)
from tsumugin.autorietveld.model import Geometry, HistogramSpec, PhaseSpec, Radiation, RefinementStage
from tsumugin.topas import engine as eng
from tsumugin.topas.cell_layers import apply_cell_layers
from tsumugin.topas.driver import run_tc
from tsumugin.topas.inp import Param
from tsumugin.topas.instrument import write_xye

pytestmark = pytest.mark.topas
pytest.importorskip("periodictable")

LAM = 0.7093
GRID = np.arange(8.0, 45.0, 0.002)

_CIF = """\
data_{n}
_cell_length_a {a}
_cell_length_b {a}
_cell_length_c {a}
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M 'F m -3 m'
_symmetry_Int_Tables_number 225
loop_
 _atom_site_label
 _atom_site_type_symbol
 _atom_site_fract_x
 _atom_site_fract_y
 _atom_site_fract_z
 _atom_site_occupancy
 _atom_site_U_iso_or_equiv
 {n} {n} 0 0 0 1 0.008
"""

#: Fm-3m の反射 (h²+k²+l² の小さい順, 全偶数か全奇数)
_FCC = (3, 4, 8, 11, 12, 16, 19, 20)


def _cif(path: Path, name: str, a: float) -> Path:
    path.write_text(_CIF.format(n=name, a=a), encoding="ascii")
    return path


def _instprm(path: Path) -> Path:
    path.write_text(
        "#GSAS-II instrument parameter file\nType:PXC\nBank:1.0\nLam:0.709300\nZero:0.0\n"
        "Polariz.:0.5\nU:2\nV:-2\nW:5\nX:0\nY:0\nSH/L:0.002\n",
        encoding="ascii",
    )
    return path


def _peaks(a: float) -> np.ndarray:
    """Fm-3m の反射の 2θ [°] (GRID の内側だけ)。"""
    tt = np.degrees(2 * np.arcsin(LAM * np.sqrt(np.array(_FCC)) / (2 * a)))
    return tt[(tt > GRID[0] + 1) & (tt < GRID[-1] - 1)]


def _calc(
    tmp_path: Path, tag: str, spec: HistogramSpec, phases, scales: "dict[str, float]",
    phase_lines: "dict[str, tuple[str, ...]] | None" = None,
) -> np.ndarray:
    """計算のみの ycalc (背景 0・scale 固定) を GRID 上で返す。``phase_lines`` は相の str に足す行。"""
    work = tmp_path / tag
    work.mkdir()
    flat = work / "flat.xye"
    write_xye(flat, GRID, np.ones_like(GRID))
    spec = replace(spec, data_path=str(flat))
    doc = eng._build_document([spec], phases, work, background_coeffs=6, max_cyc=0)
    doc, _ = apply_cell_layers(doc, [spec], [LAM], work)
    (hist,) = doc.histograms
    terms = {
        name: replace(
            term, scale=Param(scales[name], name=f"{name}_scale_h0"),
            extras=(*term.extras, *(phase_lines or {}).get(name, ())),
        )
        for name, term in hist.phase_terms.items()
    }
    doc = doc.with_updates(histograms=(hist.with_updates(
        background=Param(0.0), phase_terms=terms, extras=(*hist.extras, 'Out_X_Ycalc("calc.txt")'),
    ),))
    run_tc(doc.render(), workdir=work, basename="calc", timeout=600.0)
    rows = [line.split() for line in (work / "calc.txt").read_text().splitlines()]
    calc = np.array([[float(r[0]), float(r[1])] for r in rows if len(r) >= 2 and r[0][0].isdigit()])
    return np.interp(GRID, calc[:, 0], calc[:, 1])


def _spec(stack: "CellLayerStack | None", instprm: Path, geometry=Geometry.DEBYE_SCHERRER) -> HistogramSpec:
    return HistogramSpec(
        data_path="unused.xye", instrument_path=str(instprm), radiation=Radiation.XRAY_LAB,
        geometry=geometry, data_format="XYE", cell_layers=stack,
    )


def _sandwich(**kw) -> CellLayerStack:
    """Cu 箔を窓と裏板で挟んだスタック (前置層・後置層の両方がある)。"""
    base = dict(
        layers=(CellLayer("win", 0.05, mu_cm=30.0), CellLayer("Cu", 0.010, phases=("Cu",)),
                CellLayer("back", 0.10, mu_cm=13.7)),
        radius_mm=280.0,
    )
    base.update(kw)
    return CellLayerStack(**base)  # type: ignore[arg-type]


def _centroids(y: np.ndarray, centres: np.ndarray, half: float = 0.12) -> np.ndarray:
    out = []
    for c in centres:
        m = (GRID > c - half) & (GRID < c + half)
        out.append(float((GRID[m] * y[m]).sum() / y[m].sum()))
    return np.array(out)


@pytest.fixture()
def cu(tmp_path) -> "tuple[list[PhaseSpec], Path]":
    return [PhaseSpec(structure_path=str(_cif(tmp_path / "cu.cif", "Cu", 3.615)), phase_name="Cu")], \
        _instprm(tmp_path / "mo.instprm")


@pytest.mark.parametrize("geometry", [Geometry.DEBYE_SCHERRER, Geometry.BRAGG_BRENTANO])
def test_intensity_terms_match_the_numpy_reference(tmp_path, cu, geometry):
    """★実 tc.exe: 前置層・後置層・自層強度の ``scale_pks`` が numpy 参照実装と一致する。"""
    phases, instprm = cu
    terms = frozenset({"pre_layers", "post_layers", "self_intensity"})
    stack = _sandwich(terms=terms)
    # scale を大きくして ``Out_X_Ycalc`` の小数 6 桁の丸め (scale 1e-4 では相対 1e-5) を効かせない。
    base = _calc(tmp_path, "base", _spec(None, instprm, geometry), phases, {"Cu": 1.0})
    layered = _calc(tmp_path, "layered", _spec(stack, instprm, geometry), phases, {"Cu": 1.0})
    peaks = _peaks(3.615)
    tops = [int(np.argmax(np.where(np.abs(GRID - p) < 0.1, base, -1.0))) for p in peaks]
    ratio = layered[tops] / base[tops]
    expected = layer_intensity_factor(
        peaks, [(layer.thickness_mm, layer.mu_cm or 442.6185883976494) for layer in stack.layers], 1,
        transmission=geometry is Geometry.DEBYE_SCHERRER, terms=terms,
    )
    # 許容 1e-4: 頂点には隣の反射の裾 (別の係数が掛かる) が相対 1e-5 ほど重なる (scale を変えても同じ値 =
    #   丸めではない)。符号・µ・厚みの取り違えは桁で外れる。
    assert ratio == pytest.approx(expected, rel=1e-4)


def test_displacement_term_shifts_peaks_like_eq39(tmp_path, cu):
    """★実 tc.exe: 層の位置 (s₀ − 上流の厚み) が Rowles 式 39 のずれを与える。"""
    phases, instprm = cu
    stack = _sandwich(terms=frozenset({"displacement"}), entry_displacement_mm=1.5)
    base = _calc(tmp_path, "base", _spec(None, instprm), phases, {"Cu": 1e-4})
    moved = _calc(tmp_path, "moved", _spec(stack, instprm), phases, {"Cu": 1e-4})
    peaks = _peaks(3.615)
    shift = _centroids(moved, peaks + layer_offset_deg(peaks, 1.45, 280.0, transmission=True)) \
        - _centroids(base, peaks)
    assert shift == pytest.approx(layer_offset_deg(peaks, 1.45, 280.0, transmission=True), abs=2e-4)


def test_profile_term_shifts_the_centroid_by_the_kernel_moment(tmp_path, cu):
    """★実 tc.exe: 自層の厚みの畳み込みは重心を核の 1 次モーメントだけ低角へずらす (式 36)。"""
    phases, instprm = cu
    stack = CellLayerStack((CellLayer("Cu", 0.5, phases=("Cu",), mu_cm=30.0),), 280.0,
                           terms=frozenset({"profile"}))
    base = _calc(tmp_path, "base", _spec(None, instprm), phases, {"Cu": 1e-4})
    blurred = _calc(tmp_path, "blurred", _spec(stack, instprm), phases, {"Cu": 1e-4})
    peaks = _peaks(3.615)
    moments = []
    for p in peaks:
        eps, w = layer_profile_kernel(float(p), 0.5, 30.0, 280.0)
        moments.append(float(np.trapezoid(eps * w, eps)))
    # 窓はずれた先に合わせる — 同じ窓で測ると TCHZ の裾の切り詰めで重心のずれが小さく読める (実測 −6%)。
    shift = _centroids(blurred, peaks + np.array(moments), half=0.2) - _centroids(base, peaks, half=0.2)
    assert np.all(np.array(moments) < 0)
    assert shift == pytest.approx(np.array(moments), abs=3e-4)


def _observed(tmp_path: Path, instprm: Path, positions_mm: "dict[str, float]") -> Path:
    """層の位置を**手で与えた** ``th2_offset`` で作った観測 (被検コードの累積を通さない — 通すと符号や
    累積の向きの誤りが真のパターンにも同じく入り、自己整合で検査が通ってしまう; 変異実証で確認)。"""
    phases = [
        PhaseSpec(structure_path=str(_cif(tmp_path / "cu_t.cif", "Cu", 3.6150)), phase_name="Cu"),
        PhaseSpec(structure_path=str(_cif(tmp_path / "al_t.cif", "Al", 4.0495)), phase_name="Al"),
    ]
    lines = {
        name: (f"th2_offset = ({s!r} / 280) (Sin(2 Th) / Sin(90 Deg)) Rad;",)
        for name, s in positions_mm.items()
    }
    y = _calc(tmp_path, "truth", _spec(None, instprm), phases, {"Cu": 1e-4, "Al": 3e-4}, lines)
    y = 50.0 + y * (2.0e4 / y.max())
    observed = np.maximum(y + np.random.default_rng(281).normal(size=y.size) * np.sqrt(y), 1.0)
    path = tmp_path / "obs.xye"
    path.write_text(
        "\n".join(f"{x:.4f} {v:.5f} {math.sqrt(v):.5f}" for x, v in zip(GRID, observed)) + "\n",
        encoding="ascii",
    )
    return path


def test_internal_standard_witness_recovers_the_downstream_foil_lattice(tmp_path):
    """★実 tc.exe (設計 §7.2 の合成版): Cu 箔の格子を固定して s₀ を決めると Al 箔の格子が真値へ戻る。

    Cu (上流) と Al (下流) は 0.31 mm 離れているので、層の位置を 1 つの変位で済ませると Al の格子が
    外れる。s₀ の真値は 0.8 mm。位置に効く段だけのレシピで回す (後段の非対称プロファイルは真の
    パターンに無いのでピーク位置を別の理由で動かす)。
    """
    instprm = _instprm(tmp_path / "mo.instprm")
    # 真の位置: Cu の入射面 0.8 mm、Al はその下流 Cu 10 µm + 隙間 300 µm (透過は下流ほど小さい)。
    observed = _observed(tmp_path, instprm, {"Cu": 0.8, "Al": 0.8 - 0.010 - 0.300})
    stack = CellLayerStack(
        (CellLayer("Cu", 0.010, phases=("Cu",)), CellLayer("gap", 0.300, mu_cm=1.0),
         CellLayer("Al", 0.015, phases=("Al",))),
        radius_mm=280.0, terms=frozenset({"displacement"}),
    )
    start = [
        PhaseSpec(structure_path=str(_cif(tmp_path / "cu_s.cif", "Cu", 3.6150)), phase_name="Cu",
                  refine_cell=False),
        PhaseSpec(structure_path=str(_cif(tmp_path / "al_s.cif", "Al", 4.0400)), phase_name="Al"),
    ]
    recipe = (
        RefinementStage("S0", {"background": {"coeffs": 6}, "scale": True}),
        RefinementStage("S1", {"profile": True}),
        RefinementStage("S2", {"cell": True, "displacement": True}),
    )
    spec = replace(_spec(stack, instprm), data_path=str(observed))
    corrected = eng.run_topas_rietveld(
        [spec], start, recipe=(*recipe, RefinementStage("S2c", {"cell_displacement": True})),
        save_gpx=False,
    )
    assert not corrected.stage_results[-1].reverted, corrected.stage_results[-1].note
    (s0,) = corrected.hist_cell_displacement_mm
    (s0_esd,) = corrected.hist_cell_displacement_esd
    assert s0 == pytest.approx(0.8, abs=0.02) and s0_esd is not None and s0_esd > 0
    assert corrected.refined_cells["Al"][0] == pytest.approx(4.0495, abs=2e-4)
    assert corrected.hist_cell_layer_mu[0][1] == ("gap", 1.0, "direct")

    uncorrected = eng.run_topas_rietveld(
        [replace(spec, cell_layers=None)], start, recipe=recipe, save_gpx=False,
    )
    error = abs(uncorrected.refined_cells["Al"][0] - 4.0495)
    assert error > 5 * abs(corrected.refined_cells["Al"][0] - 4.0495) and error > 5e-4, error
    assert corrected.final_rwp < uncorrected.final_rwp
    shutil.rmtree(tmp_path / "truth", ignore_errors=True)
