"""#291 / #292 を実 tc.exe で確かめる (``-m topas``)。

- #291: 全域で幅² < 0 の出発値 (= 実 CeO2 の解と同じ側) から ``profile`` 段を回すと、旧実装は
  負のまま受理した (TCHZ は ``Sqrt(Abs(…))`` なので符号を反転した解でも同じだけ当てはまる)。
  ``w`` の下限式 (tc.exe の中) と種付けの修復 (Python 側) を、TOPAS 自身が作った観測で確かめる。
- #292: tc.exe が受け付ける球面調和の次数の上限 (8) のカナリア。TOPAS の版が上がって 10 以上を
  受け付けるようになったら、`model.PREFERRED_ORIENTATION_MAX_ORDER` の拒否は過剰になるのでここが落ちて知らせる。
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np
import pytest

from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)
from tsumugin.errors import TopasRunError
from tsumugin.topas import engine as eng
from tsumugin.topas.driver import run_tc
from tsumugin.autorietveld.model import PREFERRED_ORIENTATION_MAX_ORDER as PO_MAX_ORDER
from tsumugin.topas.instrument import (
    GSAS_SIGMA_TO_TCHZ,
    tchz_gaussian_width_sq_min,
    tchz_values,
    tchz_width_sq_tolerance,
    write_xye,
)

pytestmark = pytest.mark.topas
pytest.importorskip("periodictable")

_CIF = """\
data_Cu
_cell_length_a 3.615
_cell_length_b 3.615
_cell_length_c 3.615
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
 Cu Cu 0 0 0 1 0.008
"""

_RANGE = (8.0, 45.0)
#: 観測を作る真の TCHZ (度²): 範囲全域で幅² > 0 の Caglioti。
_TRUE = {"u": 0.004, "v": -0.002, "w": 0.003}

_SYNTH_INP = """\
iters 0
xdd "grid.xye"
   x_calculation_step 0.002
   lam
      ymin_on_ymax 0.0001
      la 1 lo 0.7093 lh 0.1
   LP_Factor(26.4)
   bkg @ 10 0
   Out_X_Ycalc(calc.xy)
   str
      phase_name "Cu"
      space_group Fm-3m
      a 3.615
      b =Get(a);
      c =Get(a);
      site Cu x 0 y 0 z 0 occ Cu 1 beq 0.6
      TCHZ_Peak_Type(!pku, {u}, !pkv, {v}, !pkw, {w}, !pkz, 0, !pkx, 0, !pky, 0.01)
      scale 0.001
"""


def _synthetic_observation(tmp_path: Path) -> Path:
    """TOPAS 自身が計算した Cu (Fm-3m) のパターン + ポアソン雑音 (モデルと観測を一致させる)。"""
    work = tmp_path / "synth"
    work.mkdir()
    grid = np.arange(_RANGE[0], _RANGE[1], 0.002)
    write_xye(work / "grid.xye", grid, np.ones_like(grid))
    run_tc(_SYNTH_INP.format(**_TRUE), workdir=work, basename="synth")
    x, y = np.loadtxt(work / "calc.xy").T
    observed = np.random.default_rng(1).poisson(np.clip(y, 1.0, None)).astype(float)
    path = tmp_path / "obs.xye"
    write_xye(path, x, observed)
    return path


def _inputs(tmp_path: Path, instprm: str) -> "tuple[HistogramSpec, PhaseSpec]":
    data = _synthetic_observation(tmp_path)
    (tmp_path / "cu.cif").write_text(_CIF, encoding="ascii")
    (tmp_path / "mo.instprm").write_text(instprm, encoding="ascii")
    hist = HistogramSpec(
        data_path=str(data), instrument_path=str(tmp_path / "mo.instprm"),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.DEBYE_SCHERRER, data_format="XYE",
    )
    return hist, PhaseSpec(structure_path=str(tmp_path / "cu.cif"), phase_name="Cu")


def _instprm(u: float, v: float, w: float) -> str:
    """TOPAS の u,v,w [度²] を GSAS の U,V,W [センチ度²] へ戻した装置ファイル (種付け経路)。"""
    scale = GSAS_SIGMA_TO_TCHZ
    return (
        "#GSAS-II instrument parameter file\nType:PXC\nBank:1.0\nLam:0.709300\nZero:0.0\n"
        f"Polariz.:0.5\nU:{u / scale!r}\nV:{v / scale!r}\nW:{w / scale!r}\nX:1\nY:0\nSH/L:0.002\n"
    )  # GSAS の X (1/cosθ) = TOPAS の y — 観測の y=0.01 に合わせる (x は種にしない 0 → 既定 0)


def _profile_run(tmp_path: Path, instprm: str, *, seed_profile: bool = True):
    hist, phase = _inputs(tmp_path, instprm)
    project = tmp_path / "project"
    stages = (
        RefinementStage(label="scale", flags={"scale": True, "background": True}),
        RefinementStage(label="profile", flags={"profile": True}),
    )
    result = eng.run_topas_rietveld(
        [hist], [phase], recipe=stages, save_gpx=False, keep_project=str(project),
        seed_profile=seed_profile,
    )
    return result, project


def _gauss_min(line: str) -> float:
    values = tchz_values(line)
    assert values is not None, line
    return tchz_gaussian_width_sq_min(values["u"], values["v"], values["w"], values["z"], _RANGE)


def _tchz(text: str) -> str:
    return next(line for line in text.splitlines() if "TCHZ_Peak_Type(" in line)


def test_real_negative_seed_is_repaired_and_profile_stage_is_accepted(tmp_path):
    """★実 tc.exe: 全域で幅² < 0 の装置ファイル (真値の符号反転) から回しても、幅² ≥ 0 で受理される。

    種を直さないと、負の種は ``Abs`` のせいで真値と同じだけ当てはまり、``profile`` 段の幅² ≥ 0 の
    解 (Rwp 7.195) が出発点 (7.174) より悪くなって revert され、負の値が残った (実測)。
    """
    result, project = _profile_run(tmp_path, _instprm(*(-value for value in _TRUE.values())))

    assert not result.stage_results[1].reverted, result.stage_results
    assert _gauss_min(_tchz((project / "stage1.out").read_text())) >= 0
    assert any("符号を反転" in w for w in result.validity.warnings), result.validity.warnings
    gauss = [check for check in result.validity.checks if "ガウス幅" in check[0]]
    assert len(gauss) == 1 and gauss[0][1] is True, result.validity.checks


@pytest.mark.parametrize(
    "start",
    [
        # 全域負 (#291 の CeO2 と同じ形)。下限を外すと tc.exe は負のまま収束する
        # (実測: u,v,w = -0.0040, 0.0019, -0.0030, Rwp 7.17)
        pytest.param((-0.004, 0.002, -0.003), id="all-negative"),
        # 頂点 (2θ≈19°) だけが下限を決める出発値。下限式の頂点の分岐を ``-v > …`` と書いていた
        # ときは TOPAS が ``-(v > …)`` と読んで分岐が効かず、端点の値で止まって頂点で幅² < 0 の
        # まま収束した (実測: qmin = -0.0021, w が LIMIT_MIN)
        pytest.param((0.05, -0.02, 0.0005), id="vertex-binding"),
    ],
)
def test_real_floor_pulls_a_start_to_nonnegative_width(tmp_path, start):
    """★実 tc.exe: 下限式そのものの検証 — 出発値を INP に直接書いても、tc.exe の解は幅² ≥ 0。

    種付けの修復 (Python 側) を通らない出発値で、``w`` の ``min = …`` が tc.exe の中で効くことを見る。
    """
    _, project = _profile_run(tmp_path, _instprm(*_TRUE.values()))
    inp = (project / "stage1.inp").read_text()
    edited = inp
    for key, value in zip(("u", "v", "w"), start):
        edited = re.sub(rf"(pk{key}\w*), [-+0-9.eE]+", rf"\g<1>, {value!r}", edited, count=1)
    assert _gauss_min(_tchz(edited)) < 0  # 出発値は本当に範囲のどこかで負
    run = run_tc(edited, workdir=project, basename="edited_start")
    values = tchz_values(_tchz(run.out_text))
    minimum = _gauss_min(_tchz(run.out_text))
    assert minimum >= -tchz_width_sq_tolerance(
        values["u"], values["v"], values["w"], values["z"], _RANGE
    ), (values, minimum)


def test_real_profile_stage_with_zero_u_seed_runs(tmp_path):
    """★実 tc.exe: 種付けなし (u = z = 0 → 下限式の頂点の分母が 0) でも profile 段が完走する。"""
    result, project = _profile_run(tmp_path, _instprm(*_TRUE.values()), seed_profile=False)
    assert "pku0_Cu, 0.0," in (project / "stage1.inp").read_text()
    assert result.stage_results[1].revert_reason != "error", result.stage_results
    assert math.isfinite(result.stage_results[1].rwp)


def _po_inp(tmp_path: Path) -> "tuple[str, Path]":
    """選択配向 8 次を解放した段の INP (作業ディレクトリ付き) を実 engine で作る。"""
    hist, phase = _inputs(tmp_path, _instprm(*_TRUE.values()))
    project = tmp_path / "po-project"
    eng.run_topas_rietveld(
        [hist], [phase],
        recipe=(
            RefinementStage(label="scale", flags={"scale": True, "background": True}),
            RefinementStage(label="po", flags={"preferred_orientation": PO_MAX_ORDER}),
        ),
        save_gpx=False, keep_project=str(project),
    )
    return (project / "stage1.inp").read_text(), project


def test_real_tc_order_limit_canary(tmp_path):
    """★実 tc.exe: 球面調和は 8 次まで完走し、10 次は異常終了する (#292 の拒否の根拠)。"""
    inp, project = _po_inp(tmp_path)
    assert re.search(rf"PO_Spherical_Harmonics\(\w+, {PO_MAX_ORDER}\)", inp), inp
    run_tc(inp, workdir=project, basename="order8")  # 例外にならない

    above = re.sub(
        rf"(PO_Spherical_Harmonics\(\w+, ){PO_MAX_ORDER}\)", rf"\g<1>{PO_MAX_ORDER + 2})", inp
    )
    assert above != inp
    with pytest.raises(TopasRunError, match="Abnormal program termination"):
        run_tc(above, workdir=project, basename="order10")
