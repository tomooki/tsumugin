"""#290 閾値の較正: 合成パターン (GSAS calc-only) で admissibility の検出力と誤検出を測る (README.md)。

真値: ZnO 主相 + FeS2 少数相 (wt ∈ {0 = 不在, 0.5, 1, 2, 5, 10}%) × 雑音の種 4 つ。真値の側に非晶質のこぶ (背景の
合わせ残しの源) を入れる — 実系列でゴーストが吸っていたもの。精密化は ZnO+FeS2 (2 相) と ZnO (1 相)。
記録: FeS2 の wt・esd・結晶子サイズ・格子のずれ、M10 と同式の ΔBIC (2 相 − 1 相)、admissibility。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
os.environ["TSUMUGIN_GPX_DIR"] = str(OUT / "gpx")
REPO = Path.cwd()

from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation  # noqa: E402
from tsumugin.autorietveld.engine import run_auto_rietveld  # noqa: E402
from tsumugin.autorietveld.model import RefinementStage, StabilityOptions  # noqa: E402
from tsumugin.insitu.anchor.admissibility import crystallite_sizes_nm, frame_inadmissibility  # noqa: E402
from tsumugin.insitu.anchor.model import AnchorConfig  # noqa: E402
from tsumugin.insitu.anchor.select import frame_bic  # noqa: E402
from tsumugin.insitu.model import FrameRietveldResult  # noqa: E402
from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern  # noqa: E402

src = REPO / "tests" / "autorietveld" / "test_engine_polar_origin.py"
spec = importlib.util.spec_from_file_location("_zno", src)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
ZNO = OUT / "zno.cif"
ZNO.write_text(mod._ZNO_CIF.format(oz=0.382), encoding="utf-8")
PYRITE = """data_pyrite
_cell_length_a 5.4166
_cell_length_b 5.4166
_cell_length_c 5.4166
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M 'P a -3'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
Fe1 Fe 0 0 0 1 0.004
S1 S 0.3848 0.3848 0.3848 1 0.005
"""
FES2 = OUT / "fes2.cif"
FES2.write_text(PYRITE, encoding="utf-8")
START = {"FeS2": (5.4166,) * 3 + (90.0,) * 3}

BG = int(os.environ.get("CAL_BG", "6"))
RECIPE = (
    RefinementStage("S0", {"scale": True, "background": {"coeffs": BG}, "phase_fraction_sum": True}),
    RefinementStage("S1", {"cell": True}),
    RefinementStage("S2", {"profile": ["U", "V", "W"]}),
    *((RefinementStage("S3", {"size_strain": True}),) if os.environ.get("CAL_SIZE", "1") == "1" else ()),
)
cfg = AnchorConfig(admissibility=True)  # 既定 OFF なので明示する
rows = []
WTS = [float(x) for x in os.environ.get("CAL_WTS", "0,0.005,0.01,0.02,0.05,0.10").split(",")]
SEEDS = [int(x) for x in os.environ.get("CAL_SEEDS", "1,2,3,4").split(",")]
MISMATCH = tuple(x for x in os.environ.get("CAL_MISMATCH", "amorphous_hump").split(",") if x)
for wt in WTS:
    for seed in SEEDS:
        stem = f"w{int(round(wt * 1000)):03d}_s{seed}"
        phases = [SimPhase(str(ZNO), "ZnO", 1.0 - wt)] + ([SimPhase(str(FES2), "FeS2", wt)] if wt > 0 else [])
        sim = simulate_pattern(phases, instrument="sync_ds", out_dir=str(OUT / "sim"), stem=stem,
                               max_counts=1e5, seed=seed, mismatches=MISMATCH)
        hist = HistogramSpec(data_path=sim.xye_path, instrument_path=sim.instprm_path,
                             radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
                             data_format="XYE")
        fits = {}
        for label, model in (("one", [PhaseSpec(str(ZNO), "ZnO")]),
                             ("two", [PhaseSpec(str(ZNO), "ZnO"), PhaseSpec(str(FES2), "FeS2")])):
            try:
                res = run_auto_rietveld([hist], model, recipe=RECIPE, stability=StabilityOptions(bound_size_strain=True))
            except Exception as exc:  # noqa: BLE001
                print(stem, label, "FAILED", exc, flush=True)
                fits[label] = None
                continue
            names = tuple(p.phase_name for p in model)
            fr = FrameRietveldResult(
                frame_index=0, axis_value=None, data_path="", rwp=res.final_rwp, gof=res.final_gof,
                refined_cells={k: tuple(v) for k, v in res.refined_cells.items()},
                phase_fractions=dict(res.phase_fractions), phase_names=names, n_obs=res.n_obs,
                phase_weight_fractions=dict(res.phase_weight_fractions),
                phase_weight_fraction_esd=dict(res.phase_weight_fraction_esd),
                crystallite_size_nm=crystallite_sizes_nm(res, names),
            )
            fits[label] = (res, fr)
        if fits.get("one") is None or fits.get("two") is None:
            continue
        r2, f2 = fits["two"]
        _, f1 = fits["one"]
        row = {
            "true_wt": wt, "seed": seed,
            "rwp_one": f1.rwp, "rwp_two": f2.rwp,
            "dbic": frame_bic(f2, cfg) - frame_bic(f1, cfg),
            "fes2_wt": f2.phase_weight_fractions.get("FeS2"),
            "fes2_wt_esd": f2.phase_weight_fraction_esd.get("FeS2"),
            "fes2_size_nm": f2.crystallite_size_nm.get("FeS2"),
            "zno_size_nm": f2.crystallite_size_nm.get("ZnO"),
            "fes2_a": f2.refined_cells.get("FeS2", (None,))[0],
            # M10 と同じ判定範囲: 有意性は争点の相 (FeS2; 単相アンカーには無い) だけ
            "reasons": list(frame_inadmissibility(f2, START, cfg, significance_phases=frozenset({"FeS2"}))),
        }
        rows.append(row)
        print(json.dumps(row), flush=True)
(OUT / f"rows_{'_'.join(MISMATCH) or 'clean'}.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
