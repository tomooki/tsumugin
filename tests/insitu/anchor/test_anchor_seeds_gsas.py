"""アンカーの出発値で、別の解に落ちたアンカーが直ること (#195, 実 GSAS・合成データ)。

構造ファイルの格子は実際より 2% 大きい。そこから始めたアンカーは間違った解で止まる。隣のフレームの格子を
``anchor_seeds`` で渡すと正しい解に着く。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.gsas
pytest.importorskip("GSASII")

_CIF = """data_x
_cell_length_a {a}
_cell_length_b {a}
_cell_length_c {c}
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
Mn1 Mn 0 0 0.5 1 0.005
"""


def _spec(tmp_path: Path) -> dict:
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern

    truth, start = tmp_path / "truth.cif", tmp_path / "start.cif"
    truth.write_text(_CIF.format(a=7.0, c=17.0), encoding="utf-8")
    start.write_text(_CIF.format(a=7.0 * 1.02, c=17.0 * 1.02), encoding="utf-8")
    sims = [
        simulate_pattern(
            [SimPhase(str(truth), "x", 1.0)], instrument="sync_ds", out_dir=str(tmp_path),
            stem=f"p{i}", max_counts=1e4, seed=i + 1,
        )
        for i in range(2)
    ]
    return {
        "frames": [
            {"data_path": s.xye_path, "axis_value": float(i), "data_format": "XYE",
             "two_theta_limits": [4.0, 45.0]}
            for i, s in enumerate(sims)
        ],
        "phases": [{"structure_path": str(start), "phase_name": "x", "format_hint": "CIF"}],
        "anchor_table": {"0": ["x"], "1": ["x"]},
        "anchor_config": {"anchor_rwp_max": 1000.0, "require_anchor_validity": False},
        "instrument": {"path": sims[0].instprm_path, "radiation": "xray_synchrotron",
                       "geometry": "debye_scherrer", "background_coeffs": 3},
        "save_gpx": False,
    }


def test_a_seed_brings_the_anchor_to_the_right_solution(tmp_path):
    from tsumugin.mcp.anchor_tools import anchored_sequential

    spec = _spec(tmp_path)
    seed = {"cells": {"x": [7.01, 7.01, 17.02, 90.0, 90.0, 120.0]}}
    one = anchored_sequential(**spec, anchor_seeds={"0": seed})
    assert "error" not in one, one
    json.dumps(one, allow_nan=False)
    good, bad = one["anchors"]
    assert (good["seeded"], bad["seeded"]) == (True, False)
    assert good["rwp"] < 15.0 < bad["rwp"]
    # 隣のフレームは正しい解なのに、アンカーだけ別の解にいることが警告に出る
    (text,) = [w for w in one["warnings"] if "#195" in w]
    assert "anchor@1" in text

    # その隣の結果をそのまま渡すと直る
    near = one["frames"][0]
    both = anchored_sequential(**spec, anchor_seeds={
        "0": seed, "1": {"cells": near["refined_cells"], "fractions": near["phase_fractions"]},
    })
    assert all(f["rwp"] < 15.0 for f in both["frames"])
    assert both["frames"][1]["refined_cells"]["x"][0] == pytest.approx(7.0, abs=0.02)
    assert not [w for w in both["warnings"] if "#195" in w]
