"""T7 (設計 §7.2 / §6.3): パウチ 324 フレームを、アンカー (フレーム 0) で決めた s₀・µ を固定して回す。

使い方: python series.py <src_dir> <work_dir> <frames_dir> <corr|none> [max_frames]

アンカーで決めて系列に配る量 (Bruker の手順と同じ形): s₀ と µ (補正ありのみ)、ゼロ点、集電体 (Cu・Al・
外装 Al) の格子・選択配向・結晶子サイズ。集電体の格子はアンカーの証人の回 (Cu 固定・Al を外装 Al と
結んで反復) の値を使う。NMC と負極の相は毎フレーム精密化 (ウォームスタート)。
"""

from __future__ import annotations

import csv
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
sys.path.insert(0, str(Path(__file__).parent))

from anchor import CU_A, EXCLUDED, INSTPRM, stack  # noqa: E402
from cifs import write_cifs  # noqa: E402

from tsumugin.autorietveld.model import (  # noqa: E402
    FixedPreferredOrientation,
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)
from tsumugin.insitu.engine import make_runner, run_sequential_rietveld  # noqa: E402
from tsumugin.insitu.model import FrameSpec, SequentialConfig  # noqa: E402
from tsumugin.topas import engine as eng  # noqa: E402

LIMITS = (7.2, 26.9)
ANODE = ("Graphite", "LixC12", "LiC12", "LiC6")
FOILS = ("Cu", "Al", "Al_pouch")
#: アンカーの証人の回 (runs2: Cu 固定, 外装 Al を結んだ反復の収束値)
AL_A = {"corr": 4.04450, "none": 4.05260}


def main() -> None:
    work, frames_dir, mode = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    max_frames = int(sys.argv[5]) if len(sys.argv) > 5 else None
    corrected = mode == "corr"
    work = work / mode
    work.mkdir(parents=True, exist_ok=True)
    instprm = work / "mo.instprm"
    instprm.write_text(INSTPRM, encoding="ascii")
    cifs = write_cifs(work / "cif", al_a=AL_A[mode], cu_a=CU_A, al_pouch_a=AL_A[mode])
    # 補正なしでは外装 Al は集電体 Al と同じ位置の複製になる (scale が完全に縮退する) ので入れない
    foils = FOILS if corrected else ("Cu", "Al")

    # ---- アンカー (フレーム 0): 系列で固定する量を決める
    anchor_phases = [
        PhaseSpec(structure_path=str(cifs[n]), phase_name=n, refine_cell=n not in foils)
        for n in (*foils, "NMC", "Graphite")
    ]
    hist = HistogramSpec(
        data_path=str(frames_dir / "pouch_f0000.xy"), instrument_path=str(instprm),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.DEBYE_SCHERRER, data_format="XY",
        two_theta_limits=LIMITS, excluded_regions=EXCLUDED,
        cell_layers=stack("bruker") if corrected else None,
    )
    anchor_recipe = [
        RefinementStage("S0", {"background": {"coeffs": 12}, "scale": True}),
        RefinementStage("S1", {"profile": True}),
        RefinementStage("S2", {"cell": True, "displacement": True}
                        | ({"cell_displacement": True} if corrected else {})),
        RefinementStage("S3", {"preferred_orientation": True}),
        RefinementStage("S4", {"size_strain": True}),
    ]
    anchor = eng.run_topas_rietveld([hist], anchor_phases, recipe=anchor_recipe, save_gpx=False,
                                    max_cyc=30, keep_project=str(work / "anchor"))
    zero = anchor.hist_profile[0]["Zero"]
    s0 = anchor.hist_cell_displacement_mm[0] if corrected else None
    mu = {name: m for name, m, _src in anchor.hist_cell_layer_mu[0]} if corrected else {}
    fixed_layers = stack("bruker", anode=ANODE).with_fixed(s0, mu) if corrected else None
    print("anchor", anchor.final_rwp, "zero", zero, "s0", s0, flush=True)

    def foil_spec(n: str) -> PhaseSpec:
        # 立方晶の箔の選択配向は固定できない: TOPAS は立方晶に k00/k41 (立方調和) を書き、
        # FixedPreferredOrientation は y.. の名前しか受けない (main の既存の不具合; 別タスク)。
        # 箔の選択配向は毎フレーム精密化する。
        po = None
        size = anchor.crystallite_size_nm.get(n, {}).get("h0")
        return PhaseSpec(
            structure_path=str(cifs[n]), phase_name=n, refine_cell=False,
            fixed_preferred_orientation=FixedPreferredOrientation(**po) if po else None,
            fixed_crystallite_size_nm=size,
        )

    phases = [foil_spec(n) for n in foils] + [
        PhaseSpec(structure_path=str(cifs[n]), phase_name=n) for n in ("NMC", *ANODE)
    ]

    # ---- フレーム表 (電圧は走査に載った記録の平均; reference.brml の docstring 参照)
    rows = list(csv.DictReader(open(frames_dir / "pouch_frames.csv", encoding="utf-8")))
    if max_frames:
        rows = rows[:max_frames]
    t_first = None
    frames = []
    for r in rows:
        from datetime import datetime

        t = datetime.fromisoformat(r["started"])
        t_first = t_first or t
        frames.append(FrameSpec(
            data_path=str(frames_dir / r["file"]), data_format="XY",
            axis_value=(t - t_first).total_seconds() / 3600.0, two_theta_limits=LIMITS,
            excluded_regions=EXCLUDED, label=r["file"],
        ))
    series_recipe = [
        RefinementStage("S0", {"background": {"coeffs": 12}, "scale": True}),
        RefinementStage("S1", {"cell": True}),
        RefinementStage("S2", {"profile": True}),
        RefinementStage("S3", {"preferred_orientation": True}),
    ]
    runner = make_runner(
        backend="topas", instrument_path=str(instprm), radiation=Radiation.XRAY_LAB,
        geometry=Geometry.DEBYE_SCHERRER, two_theta_limits=LIMITS, max_cyc=20,
        background_coeffs=12, recipe=series_recipe, auto_freeze_minor_cells=0.03,
        fixed_zero_deg=zero, cell_layers=fixed_layers,
        series_phase_names=[p.phase_name for p in phases],
    )
    t0 = time.time()
    res = run_sequential_rietveld(
        frames, phases,
        config=SequentialConfig(warm_start=True, two_theta_limits=LIMITS, phase_id=None,
                                backward_propagation=False),
        runner=runner, save_gpx=False, workdir=str(work / "seq"),
    )
    out = {
        "mode": mode, "anchor_rwp": anchor.final_rwp, "zero": zero, "s0_mm": s0, "mu": mu,
        "foil_cells": {n: [CU_A if n == "Cu" else AL_A[mode]] for n in foils},
        "seconds": time.time() - t0, "warnings": [str(w) for w in res.warnings],
        "frames": [],
    }
    for r, fr in zip(rows, res.frames):
        d = {
            "rwp": fr.rwp, "cells": {k: list(v) for k, v in fr.refined_cells.items()},
            "cell_esd": {k: [None if e is None else float(e) for e in v] for k, v in fr.cell_esd.items()},
            "fractions": dict(fr.phase_fractions), "wt": dict(fr.phase_weight_fractions),
            "failed": fr.refine_failed, "changepoint": fr.changepoint,
        }
        out["frames"].append({
            "file": r["file"], "voltage": float(r["mean_modeActualVoltage"]),
            "hours": frames[len(out["frames"])].axis_value,
            "result": d,
        })
    (work / "series.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print("done", mode, len(res.frames), "frames", f"{time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
