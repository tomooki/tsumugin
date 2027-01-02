"""格子の発散で失敗した段を、発散した相の格子だけ止めてやり直すこと (#190, 実 GSAS)。

CaTeO3 の 30 °C フレームには delta がほぼ無い。二相で始めると delta の格子が決まらず、格子を解放する段が
``Invalid metric tensor for phase #1`` で落ちる。修正前の実測: 段が丸ごと revert され、alpha の格子も
プロファイルも解放されないまま Rwp 48.9% で止まる (既定の全段では 33.2%)。格子の箱 ±1% を張っても同じ。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)
from tsumugin.autorietveld.recipe import build_recipe

pytestmark = pytest.mark.gsas
pytest.importorskip("GSASII")

_DATA = Path("docs/benchmark/testdata/m9/cateo3")


@pytest.mark.skipif(
    not (_DATA / "NB-LM01MO_030.XRDML").exists(), reason="M9 CaTeO3 データが未配置"
)
def test_a_phase_that_is_not_there_does_not_cost_the_main_phase_its_cell(tmp_path):
    from tsumugin.autorietveld.engine import run_auto_rietveld
    from tsumugin.insitu.engine import _xrdml_to_xye
    from tsumugin.store import Ledger

    data = tmp_path / "030.xye"
    _xrdml_to_xye(str(_DATA / "NB-LM01MO_030.XRDML"), str(data))
    hist = HistogramSpec(
        data_path=str(data), instrument_path=str(_DATA / "cateo3_CuKa.instprm"),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
        data_format="XYE", two_theta_limits=(12.0, 70.0),
    )
    phases = [
        PhaseSpec(str(_DATA / "alpha_CaTeO3_H2O.cif"), "alpha", format_hint="CIF"),
        PhaseSpec(str(_DATA / "delta_CaTeO3.cif"), "delta", format_hint="CIF"),
    ]
    ledger = Ledger()
    result = run_auto_rietveld(
        [hist], phases, recipe=build_recipe([hist], phases, background_coeffs=24)[:3],
        ledger=ledger, keep_gpx=str(tmp_path / "final.gpx"), blas_threads=1,
    )
    stage = result.stage_results[-1]
    assert not stage.reverted and "cell_held=delta" in stage.note, stage
    assert stage.cells_held == result.held_cells == ("delta",)
    assert result.final_rwp < 20.0
    assert result.failed_stages == ()
    # 主相の格子は精密化され、止めた相は「決まっていない」と答える (0.0 = 対称で固定、とは違う)。
    assert all(v > 0 for v in result.cell_esd["alpha"][:3])
    assert result.cell_esd["delta"] == (None,) * 6
    assert result.refined_cells["delta"][:3] == pytest.approx((8.17065, 6.5275, 13.3218))
    assert any("'delta'" in w and "発散" in w for w in result.validity.warnings)
    holds = [e.payload for e in ledger.entries if e.kind == "m7_stage_cell_hold"]
    assert [(h["phases"], h["revert_reason"]) for h in holds] == [(["delta"], "error")]
    assert "Invalid metric tensor" in holds[0]["error"]
    assert ledger.verify()


@pytest.mark.skipif(
    not (_DATA / "NB-LM01MO_180.XRDML").exists(), reason="M9 CaTeO3 データが未配置"
)
def test_a_wrong_phase_is_not_added_because_its_cell_was_held(tmp_path):
    """試料に無い CuCr2O4 を足すと格子が発散する。止めて解けた分の改善で採らない。

    既定の全段での実測: 35.3 → 32.0%・分率 0.09 で、歯止めが無いと採用される (#190)。
    """
    from tsumugin.insitu import FrameSpec, make_gsas_runner
    from tsumugin.insitu.engine import _try_add_phase
    from tsumugin.insitu.model import PhaseIdConfig
    from tsumugin.store import Ledger

    stages = (
        RefinementStage("bg", {"scale": True, "background": {"coeffs": 24}}, ""),
        RefinementStage("fractions", {"phase_fraction_sum": True}, ""),
        RefinementStage("cell", {"cell": True, "displacement": {0: ["Shift"]},
                                 "profile": ["U", "V", "W"]}, ""),
    )
    runner = make_gsas_runner(
        instrument_path=str(_DATA / "cateo3_CuKa.instprm"), radiation=Radiation.XRAY_LAB,
        geometry=Geometry.BRAGG_BRENTANO, recipe=stages,
    )
    frame = FrameSpec(str(_DATA / "NB-LM01MO_180.XRDML"), axis_value=180.0,
                      data_format="XRDML", two_theta_limits=(12.0, 70.0))
    alpha = PhaseSpec(str(_DATA / "alpha_CaTeO3_H2O.cif"), "alpha", format_hint="CIF")
    wrong = PhaseSpec(str(_DATA.parent / "cucr2o4/CuCr2O4.cif"), "wrong", format_hint="CIF")
    base = runner(frame, (alpha,), None)
    # 短い段列では改善が小さいので、閾値を 0 にして「格子の歯止めだけが棄却の理由」にする。
    pid = PhaseIdConfig(elements=("Cu", "Cr", "O"), min_rwp_gain=0.0, frac_min=0.01)
    ledger = Ledger()
    _, appearance, _ = _try_add_phase(
        frame, [alpha], [], base, base.final_rwp, pid,
        lambda *_: [(wrong, {})], runner, str(tmp_path), 0, ledger,
    )
    trial = next(e.payload for e in ledger.entries if e.kind == "m9_phaseid_trial")
    assert trial["cell_held"] and trial["fraction"] > 0.01 and trial["rwp_after"] < base.final_rwp
    assert appearance is None
