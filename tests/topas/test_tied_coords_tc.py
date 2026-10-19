"""結束した特殊位置の座標を実 tc.exe で精密化する (#250)。

軸が結束した特殊位置 — Fm-3m の 32f ``(x,x,x)``・P-3m1 の 6i ``(x,-x,z)``・P6₃/mmc の 6h
``(x,2x,1/4)`` — は以前の TOPAS 経路では一度も解放されず、座標段を通っても CIF の値のまま
だった (エラーも警告も出ない)。GSAS は ``GetCSxinel`` で拘束付きで動かすので、同じレシピで
精密化される変数がエンジンで食い違い、実 operando データでアルカリ量が系統的にずれた。

ここでは **TOPAS 自身で計算した無雑音パターン**を観測とし、主軸をずらした CIF から座標段を
回して、(1) tc.exe が式 (``=主軸 * 係数 + 定数;``) を受理する、(2) 主軸が真値へ戻る、
(3) 精密化後も結束が保たれる、を確かめる。
"""

from __future__ import annotations

import math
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
from tsumugin.topas import engine as eng
from tsumugin.topas.driver import run_tc
from tsumugin.topas.inp import Param
from tsumugin.topas.instrument import write_xye

pytestmark = pytest.mark.topas

_CIF = """\
data_tied
_cell_length_a    {a:.5f}
_cell_length_b    {a:.5f}
_cell_length_c    {c:.5f}
_cell_angle_alpha 90.0000
_cell_angle_beta  90.0000
_cell_angle_gamma {gamma:.4f}
_symmetry_space_group_name_H-M   '{hm}'
_symmetry_Int_Tables_number      {it}
loop_
 _atom_site_label
 _atom_site_type_symbol
 _atom_site_fract_x
 _atom_site_fract_y
 _atom_site_fract_z
 _atom_site_occupancy
 _atom_site_U_iso_or_equiv
{atoms}
"""

#: (名前, 格子, 空間群, 固定原子, 結束原子の (元素, 真の座標, 出発座標), 結束 [(従属, 主軸, 係数, 定数)])
#: 対称操作は CIF に書かない — engine が TOPAS の ``Sg/`` から補完する (実運用と同じ経路)。
_CASES = [
    pytest.param(
        dict(a=10.2, c=10.2, gamma=90.0, hm="F m -3 m", it=225,
             fixed=["Fe Fe 0.00000 0.00000 0.00000 1.000 0.00800"],
             element="K", true=(0.30, 0.30, 0.30), start=(0.285, 0.285, 0.285)),
        id="Fm-3m 32f (x,x,x)",
    ),
    pytest.param(
        dict(a=5.0, c=6.0, gamma=120.0, hm="P -3 m 1", it=164,
             fixed=["Mg Mg 0.00000 0.00000 0.00000 1.000 0.00800"],
             element="O", true=(0.18, 0.82, 0.25), start=(0.17, 0.83, 0.25)),
        id="P-3m1 6i (x,-x,z)",
    ),
    pytest.param(
        dict(a=5.0, c=8.0, gamma=120.0, hm="P 63/m m c", it=194,
             fixed=["Ti Ti 0.00000 0.00000 0.00000 1.000 0.00800"],
             element="O", true=(0.17, 0.34, 0.25), start=(0.16, 0.32, 0.25)),
        id="P63/mmc 6h (x,2x,1/4)",
    ),
]


def _write_cif(path: Path, case: dict, position) -> PhaseSpec:
    atom = f"X1 {case['element']} " + " ".join(f"{v:.5f}" for v in position) + " 1.000 0.01000"
    path.write_text(
        _CIF.format(atoms="\n".join(" " + row for row in (*case["fixed"], atom)), **case),
        encoding="ascii",
    )
    return PhaseSpec(structure_path=str(path), phase_name="T")


def _histogram(data: Path, instprm: Path) -> HistogramSpec:
    return HistogramSpec(
        data_path=str(data),
        instrument_path=str(instprm),
        radiation=Radiation.XRAY_LAB,
        geometry=Geometry.BRAGG_BRENTANO,
        data_format="XYE",
    )


def _synthesise(tmp_path: Path, spec: PhaseSpec, instprm: Path) -> Path:
    """真の構造の計算パターン (TOPAS 自身の前方模型) に計数雑音 (種固定) を足して観測にする。

    無雑音だと完全一致して esd が 0 になり、「従属軸に esd が伝播する」を確かめられない。
    """
    grid = np.arange(10.0, 110.0, 0.02)
    flat = tmp_path / "flat.xye"
    write_xye(flat, grid, np.ones_like(grid))
    work = tmp_path / "sim"
    work.mkdir()
    doc = eng._build_document(
        [_histogram(flat, instprm)], [spec], work, background_coeffs=6, max_cyc=0
    )
    (hist,) = doc.histograms
    # 【背景を凍結する】: 既定の文書は ``bkg @`` (解放) で、``iters 0`` でも平坦なダミー観測へ
    #   背景が合わせ込まれ、計算パターンが負になる (実測 -848)。
    doc = doc.with_updates(
        histograms=(
            hist.with_updates(
                background=Param(0.0),
                extras=(*hist.extras, 'Out_X_Ycalc("calc.txt")'),
            ),
        )
    )
    run_tc(doc.render(), workdir=work, basename="sim", timeout=600.0)
    calc = np.loadtxt(work / "calc.txt", dtype=float)
    ycalc = np.interp(grid, calc[:, 0], calc[:, 1])
    assert ycalc.max() > 0, "前方模型が空のパターンを返した"
    expected = 50.0 + ycalc * (2.0e4 / ycalc.max())
    observed = np.maximum(
        expected + np.random.default_rng(250).normal(size=grid.size) * np.sqrt(expected), 1.0
    )
    obs = tmp_path / "obs.xye"
    obs.write_text(
        "\n".join(f"{x:.4f} {y:.6f} {math.sqrt(y):.6f}" for x, y in zip(grid, observed)) + "\n",
        encoding="ascii",
    )
    return obs


@pytest.mark.parametrize("case", _CASES)
def test_tied_site_is_refined_through_its_lead_axis(case, tmp_path, synthetic_data):
    """★実 tc.exe: 結束した特殊位置の主軸が真値へ戻り、精密化後も結束が保たれる (#250)。"""
    _, instprm = synthetic_data
    observed = _synthesise(tmp_path, _write_cif(tmp_path / "true.cif", case, case["true"]), instprm)
    start = _write_cif(tmp_path / "start.cif", case, case["start"])

    result = eng.run_topas_rietveld(
        [_histogram(observed, instprm)],
        [start],
        recipe=(
            RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
            RefinementStage(label="S1 coords", flags={"coords": True}),
        ),
    )
    coords_stage = result.stage_results[-1]
    assert math.isfinite(coords_stage.rwp), "tc.exe が結束の式を受理していない (rwp=inf)"
    assert not coords_stage.reverted, f"座標段が revert された: {coords_stage.note}"

    refined = np.asarray(result.atom_coords["T"]["X1"])
    true, begin = np.asarray(case["true"]), np.asarray(case["start"])
    # 主軸が動いた (出発点から真値へ寄った) — 以前は出発点のまま 1 ビットも動かなかった。
    assert np.abs(refined - true).max() < 0.1 * np.abs(begin - true).max(), (
        f"結束した座標が真値へ戻っていない: start={begin} refined={refined} true={true}"
    )
    # 精密化後も特殊位置の上にある: 結束の関係が真値と同じ形で成り立つ (式は TOPAS が評価)。
    # 許容差は出力の桁 (``%.8f`` の丸め 5e-9 が 2 軸ぶん)。
    if case["it"] == 225:
        assert refined[0] == pytest.approx(refined[1], abs=2e-8)
        assert refined[0] == pytest.approx(refined[2], abs=2e-8)
    elif case["it"] == 164:
        assert refined[1] == pytest.approx(1.0 - refined[0], abs=2e-8)
    else:
        assert refined[0] == pytest.approx(0.5 * refined[1], abs=2e-8)
        assert refined[2] == pytest.approx(0.25, abs=1e-12)
    # 従属軸も精密化値として esd を持つ (Out は式を取り、esd は主軸から伝播する)。
    esd = result.atom_coord_esd["T"]["X1"]
    tied_axes = {225: (0, 1, 2), 164: (0, 1), 194: (0, 1)}[case["it"]]
    assert all(esd[i] is not None and esd[i] > 0 for i in tied_axes), esd
