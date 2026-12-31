"""Issue #200: ② の結果に、精密化した占有率・Uiso と esd が原子ラベル鍵で載ること。

① `AutoRietveldResult` は以前から持っていたが ② の直列化が落としていて、③ は
``validity.checks`` の文字列 (原子の番号鍵・esd 無し) から逆算するしかなかった。
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
from tsumugin.mcp.rietveld_tools import (
    _result_from_dict,
    auto_rietveld,
    propose_next_actions,
    refine_with_revisions,
)

_H = {
    "data_path": "d.xra", "instrument_path": "i.prm", "radiation": "xray_lab",
    "geometry": "bragg_brentano", "data_format": "GSAS",
}
_P = {"structure_path": "a.cif", "phase_name": "ph"}


def _result(**overrides: object) -> AutoRietveldResult:
    fields: dict[str, object] = dict(
        stage_results=(),
        final_rwp=9.5,
        final_gof=1.5,
        refined_cells={"ph": (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)},
        validity=ValidityReport(passed=True),
        # K1 は精密化した。Fe1 は解放していない (esd は None)。N1 は異方性なので Uiso のキーが無い
        atom_occupancy={"ph": {"K1": 0.83, "Fe1": 1.0, "N1": 1.0}},
        atom_occupancy_esd={"ph": {"K1": 0.012, "Fe1": None, "N1": None}},
        atom_uiso={"ph": {"K1": 0.031, "Fe1": 0.005}},
        atom_uiso_esd={"ph": {"K1": 0.002, "Fe1": None}},
    )
    fields.update(overrides)
    return AutoRietveldResult(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize("call", [
    lambda run: auto_rietveld([_H], [_P], runner=run),
    lambda run: refine_with_revisions([_H], [_P], [], runner=run),
], ids=["auto_rietveld", "refine_with_revisions"])
def test_refined_occupancy_and_uiso_reach_the_caller_by_label(call):
    out = call(lambda inp: _result())
    assert out["atom_occupancy"] == {"ph": {"K1": 0.83, "Fe1": 1.0, "N1": 1.0}}
    assert out["atom_uiso"] == {"ph": {"K1": 0.031, "Fe1": 0.005}}
    # 精密化していない原子の esd は null。0.0 (厳密に固定) にも、キーの欠落にもしない
    assert out["atom_occupancy_esd"] == {"ph": {"K1": 0.012, "Fe1": None, "N1": None}}
    assert out["atom_uiso_esd"] == {"ph": {"K1": 0.002, "Fe1": None}}


def test_non_finite_values_become_null_and_stay_json_safe():
    out = auto_rietveld([_H], [_P], runner=lambda inp: _result(
        atom_occupancy={"ph": {"K1": math.nan}}, atom_occupancy_esd={"ph": {"K1": math.inf}},
        atom_uiso={"ph": {"K1": math.inf}}, atom_uiso_esd={"ph": {"K1": math.nan}},
    ))
    json.dumps(out, allow_nan=False)
    for key in ("atom_occupancy", "atom_occupancy_esd", "atom_uiso", "atom_uiso_esd"):
        assert out[key] == {"ph": {"K1": None}}, key


def test_keys_are_present_even_when_the_backend_reports_no_atoms():
    out = auto_rietveld([_H], [_P], runner=lambda inp: _result(
        atom_occupancy={}, atom_occupancy_esd={}, atom_uiso={}, atom_uiso_esd={},
    ))
    for key in ("atom_occupancy", "atom_occupancy_esd", "atom_uiso", "atom_uiso_esd"):
        assert out[key] == {}, key


def test_atom_params_survive_the_json_round_trip():
    want = _result()
    out = json.loads(json.dumps(auto_rietveld([_H], [_P], runner=lambda inp: want)))
    back = _result_from_dict(out)
    assert back.atom_occupancy == want.atom_occupancy
    assert back.atom_occupancy_esd == want.atom_occupancy_esd
    assert back.atom_uiso == want.atom_uiso
    assert back.atom_uiso_esd == want.atom_uiso_esd


def test_a_null_value_is_restored_as_non_finite_not_dropped():
    """発散した原子を復元時に消すと、下流には「問題の無い相」に見える。"""
    back = _result_from_dict({"final_rwp": 9.5, "atom_uiso": {"ph": {"K1": None}}})
    assert math.isnan(back.atom_uiso["ph"]["K1"])


def test_results_saved_before_these_keys_existed_still_load():
    back = _result_from_dict({"final_rwp": 9.5})
    assert back.atom_occupancy == {} and back.atom_uiso_esd == {}


@pytest.mark.parametrize("broken", [
    {"atom_uiso": {"ph": None}},
    {"atom_occupancy": {"ph": [0.8, 1.0]}},
    {"atom_occupancy_esd": {"ph": {"K1": "?"}}},
    {"atom_uiso": [1]},
])
def test_malformed_atom_maps_are_reported_not_raised(broken):
    out = propose_next_actions({"final_rwp": 9.5, **broken}, [])
    assert set(out) == {"error", "error_type"} and out["error"]


_CIF = """data_x
_cell_length_a 7.0
_cell_length_b 7.0
_cell_length_c 17.0
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 120
_symmetry_space_group_name_H-M 'R -3'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
Fe1 Fe 0 0 0 1 0.005
Mn1 Mn 0 0 0.5 {occ} 0.005
"""


@pytest.mark.gsas
def test_a_real_fit_returns_the_released_occupancy_with_its_esd(tmp_path):
    """実 GSAS-II (合成データ、真の占有率 0.8): 値と esd が ② まで届き、解放した原子だけ esd が付く。"""
    pytest.importorskip("GSASII")
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern

    truth, start = tmp_path / "truth.cif", tmp_path / "start.cif"
    truth.write_text(_CIF.format(occ=0.8), encoding="utf-8")
    start.write_text(_CIF.format(occ=1.0), encoding="utf-8")
    sim = simulate_pattern(
        [SimPhase(str(truth), "x", 1.0)], instrument="sync_ds", out_dir=str(tmp_path),
        stem="p", max_counts=1e4, seed=1,
    )
    out = auto_rietveld(
        [{
            "data_path": sim.xye_path, "instrument_path": sim.instprm_path,
            "radiation": "xray_synchrotron", "geometry": "debye_scherrer", "data_format": "XYE",
            "two_theta_limits": [4.0, 45.0],
        }],
        [{
            "structure_path": str(start), "phase_name": "x", "format_hint": "CIF",
            "free_occupancy_labels": ["Mn1"], "free_uiso_labels": ["Mn1"],
        }],
        stages=[{"label": "occ", "flags": {"occupancy": True}}],
        gpx_dir=str(tmp_path / "gpx"),
    )
    assert "error" not in out, out.get("error")
    json.dumps(out, allow_nan=False)
    assert out["atom_occupancy"]["x"]["Mn1"] == pytest.approx(0.8, abs=0.03)
    assert out["atom_occupancy"]["x"]["Fe1"] == 1.0
    for key in ("atom_occupancy_esd", "atom_uiso_esd"):
        assert out[key]["x"]["Mn1"] > 0.0, key
        assert out[key]["x"]["Fe1"] is None, key
    assert out["atom_uiso"]["x"]["Fe1"] == pytest.approx(0.005)
    # 出版状態の表と同じ値を指す (2 つの出口が食い違わない)
    assert out["claims"]["occupancy:x.Mn1"]["value"] == out["atom_occupancy"]["x"]["Mn1"]
    assert Path(out["gpx_path"]).is_file()
