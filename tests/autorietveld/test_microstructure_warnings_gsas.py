"""サイズ/歪みの縮退と警告を GSAS-II の実データ (T2 garnet) で確かめる。

T1・T3 の X 線・CaTeO3 は fit-then-judge の準 hold-out なので使わない (`tests/test_holdout_guard.py`)。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation
from tsumugin.autorietveld.engine import run_auto_rietveld
from tsumugin.autorietveld.model import InstrumentProfile
from tsumugin.autorietveld.recipe import build_recipe

_DATA = Path("docs/benchmark/testdata/m7/cwneutron")

pytestmark = [
    pytest.mark.gsas,
    pytest.mark.skipif(
        not all((_DATA / f).exists() for f in ("garnet.raw", "garnet_YFeAlO.cif", "inst_d1a.prm")),
        reason="M7 T2 データ未取得",
    ),
]

_HIST = HistogramSpec(
    data_path=str(_DATA / "garnet.raw"),
    instrument_path=str(_DATA / "inst_d1a.prm"),
    radiation=Radiation.NEUTRON_CW,
    geometry=Geometry.DEBYE_SCHERRER,
    data_format="GSAS",
)
_PHASE = PhaseSpec(
    structure_path=str(_DATA / "garnet_YFeAlO.cif"),
    phase_name="garnet",
    mixed_occupancy_groups=(("Fe1", "Al1"), ("Al2", "Fe2")),
)


def _width_warnings(result):
    return [w for w in result.validity.warnings if w.startswith("ヒストグラム 0: ")]


@pytest.fixture(scope="module")
def degenerate():
    """サイズ/歪みの段で X,Y も同時に解く (CW 中性子の既定は X,Y を解かない)。

    U,V,W は装置ファイルの値のまま (一緒に解くとサイズが感度の外へ出て esd を見られない)。
    """
    stages = tuple(
        replace(s, flags={**s.flags, "profile": ["X", "Y"]})
        if "size_strain" in s.flags
        else s
        for s in build_recipe([_HIST], [_PHASE])
    )
    assert any(s.flags.get("profile") == ["X", "Y"] for s in stages)
    return run_auto_rietveld([_HIST], [_PHASE], recipe=stages, save_gpx=False)


def test_x_and_size_are_the_same_parameter_and_the_esd_does_not_tell(degenerate):
    pairs = {frozenset((c.a, c.b)): c.r for c in degenerate.final_covariance.correlations}
    assert abs(pairs[frozenset((":0:X", "0:0:Size;i"))]) > 0.9999
    assert abs(pairs[frozenset((":0:Y", "0:0:Mustrain;i"))]) > 0.9999
    # 和しか決まらないのに esd は値の数 % — esd からは縮退に気づけない
    size, esd = degenerate.hap_size["garnet"]["hist0"], degenerate.hap_size_esd["garnet"]["hist0"]
    assert esd is not None and esd < 0.1 * size


def test_the_degenerate_result_says_so(degenerate):
    text = "\n".join(_width_warnings(degenerate))
    assert "X と Size" in text and "Y と Mustrain" in text
    assert "instrument_profile" in text


def test_a_measured_resolution_removes_the_warnings():
    """装置分解能を固定したヒストグラムは X,Y を解かず、縮退も装置の幅の警告も出ない。

    値は機構の確認用 (標準試料の測定ではない)。
    """
    values = {"U": 250.0, "V": -600.0, "W": 540.0, "X": 0.0, "Y": 0.0}
    hist = replace(_HIST, instrument_profile=InstrumentProfile(values=values))
    result = run_auto_rietveld([hist], [_PHASE], save_gpx=False)
    assert result.hap_size_esd["garnet"]["hist0"] is not None, "サイズが解かれていないと空振り"
    assert result.hist_profile[0]["X"] == 0.0
    assert _width_warnings(result) == []
