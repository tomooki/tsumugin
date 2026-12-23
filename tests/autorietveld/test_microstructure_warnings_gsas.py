"""サイズ/歪みの縮退と警告を GSAS-II の実データ (T1 fluoroapatite) で確かめる。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation
from tsumugin.autorietveld.engine import run_auto_rietveld
from tsumugin.autorietveld.model import InstrumentProfile, RefinementStage
from tsumugin.autorietveld.recipe import build_recipe

_DATA = Path("docs/benchmark/testdata/m7/labdata")

pytestmark = [
    pytest.mark.gsas,
    pytest.mark.skipif(not (_DATA / "FAP.XRA").exists(), reason="M7 T1 データ未取得"),
]

_HIST = HistogramSpec(
    data_path=str(_DATA / "FAP.XRA"),
    instrument_path=str(_DATA / "INST_XRY.PRM"),
    radiation=Radiation.XRAY_LAB,
    geometry=Geometry.BRAGG_BRENTANO,
    data_format="GSAS",
)
_PHASE = PhaseSpec(structure_path=str(_DATA / "FAP.EXP"), phase_name="fap", format_hint="EXP")


def _width_warnings(result):
    return [w for w in result.validity.warnings if w.startswith("ヒストグラム 0: ")]


@pytest.fixture(scope="module")
def degenerate():
    """既定の段列の最後に X,Y だけを足す (既定の X,Y+Zero 段は T1 では revert される)。"""
    stages = (
        *build_recipe([_HIST], [_PHASE]),
        RefinementStage(label="lorentzian_xy", flags={"profile_lorentzian": ["X", "Y"]}, note=""),
    )
    return run_auto_rietveld([_HIST], [_PHASE], recipe=stages, save_gpx=False)


def test_x_and_size_are_the_same_parameter_and_the_esd_does_not_tell(degenerate):
    assert not degenerate.stage_results[-1].reverted
    pairs = {frozenset((c.a, c.b)): c.r for c in degenerate.final_covariance.correlations}
    assert abs(pairs[frozenset((":0:X", "0:0:Size;i"))]) > 0.9999
    assert abs(pairs[frozenset((":0:Y", "0:0:Mustrain;i"))]) > 0.9999
    # 決まっていないのに esd は値の数 % — esd からは縮退に気づけない
    size, esd = degenerate.hap_size["fap"]["hist0"], degenerate.hap_size_esd["fap"]["hist0"]
    assert esd is not None and esd < 0.1 * size


def test_the_degenerate_result_says_so(degenerate):
    text = "\n".join(_width_warnings(degenerate))
    assert "X と Size" in text and "Y と Mustrain" in text
    assert "instrument_profile" in text


def test_a_measured_resolution_removes_the_warnings():
    """装置分解能を固定したヒストグラムは X,Y を解かず、警告も出ない。

    値は機構の確認用 (このデータ自身の幅から作ったもので、標準試料の測定ではない)。
    """
    values = {"U": 2.0, "V": -2.0, "W": 5.0, "X": 0.0, "Y": 0.0}
    hist = replace(_HIST, instrument_profile=InstrumentProfile(values=values))
    result = run_auto_rietveld([hist], [_PHASE], save_gpx=False)
    assert result.hap_size_esd["fap"]["hist0"] is not None, "サイズが解かれていないと空振り"
    assert result.hist_profile[0]["X"] == 0.0
    assert _width_warnings(result) == []
