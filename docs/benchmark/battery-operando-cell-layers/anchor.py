"""T7 (設計 §7.2): パウチ Mo 透過の代表フレームで層補正の証人 (Al/Cu の格子) を回す。

使い方: python anchor.py <src_dir> <work_dir> <frame_xy> <mode> [terms]
  mode: cu_fixed_corr / cu_fixed_none / al_fixed_corr / al_fixed_none
  terms: bruker (displacement+profile; 既定) / all (光学系の既定 = 5 項)
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
sys.path.insert(0, str(Path(__file__).parent))

from cifs import write_cifs  # noqa: E402

from tsumugin.autorietveld.cell_layers import CellLayer, CellLayerStack  # noqa: E402
from tsumugin.autorietveld.model import (  # noqa: E402
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)
from tsumugin.topas import engine as eng  # noqa: E402

CU_A, AL_A = 3.6150, 4.0495
RADIUS_MM = 280.0  # .brml の PrimaryTrack/SecondaryTrack Radius
# Bruker 参照モデルの外装 Al の位置 (sd_Al_Pouch = -sd_Cu + t_Cu) を、出発 s₀ = 1.019 で
# 層の厚みへ直したもの (= 正極集電体 Al の出口から外装 Al の入射面まで)。
GAP_MM = 1.798

INSTPRM = """#GSAS-II instrument parameter file
Type:PXC
Bank:1.0
Lam1:0.709300
Lam2:0.713574
I(L2)/I(L1):0.5307
Zero:0.0
Polariz.:0.5
U:0
V:0
W:10
X:0
Y:2
SH/L:0.002
"""

#: 放電状態 (3.0-3.1 V) の代表フレームの負極は黒鉛だけ。リチウム化相を入れると格子・scale が
#: 自由に動いて他相の残差を吸う (初回の実測: LiC12 が wt 29%)。系列では全相を入れる。
ANODE = ("Graphite",)
#: セパレータ (PE) の (110) 反射。セル由来の固定ピーク — 除外する
EXCLUDED = ((9.5, 10.4),)
#: Al_pouch の格子を Al (集電体) に結ぶ固定点反復の回数。同じ物質なので格子は同じ — 自由にすると
#: 自分の変位 (-1.8 mm 下流) を格子で打ち消して集電体の Al の位置へ重なる (初回の実測: a=4.022)。
TIE_ITERS = 3
#: 診断: 上流側の外装 Al (40 µm + 樹脂 50 µm を Cu の手前に置く)。環境変数で切り替える
import os  # noqa: E402
UPSTREAM_POUCH = os.environ.get("T7_UPSTREAM_POUCH") == "1"


def stack(terms: str, k: float = 1.0, anode: "tuple[str, ...]" = ()) -> CellLayerStack:
    """``k``: 負極・セパレータ・正極の厚みの倍率 (Cu–Al の間隔を変える診断用)。"""
    t = frozenset({"displacement", "profile"}) if terms == "bruker" else None
    up = UPSTREAM_POUCH
    return CellLayerStack(
        (
            *((CellLayer("Al_pouch_up", 0.040, phases=("Al_pouch_up",)),
               CellLayer("laminate_up", 0.050, material="pp")) if up else ()),
            CellLayer("Cu", 0.010, phases=("Cu",)),
            CellLayer("anode", 0.046 * k, phases=anode or ANODE, packing_fraction=1.0),
            CellLayer("separator", 0.020 * k, material="pe"),
            CellLayer("cathode", 0.139 * k, phases=("NMC",), packing_fraction=1.0),
            CellLayer("Al", 0.015, phases=("Al",)),
            CellLayer("gap", GAP_MM + 0.205 * (1 - k), mu_cm=0.0),  # keep Al_pouch position
            CellLayer("Al_pouch", 0.015, phases=("Al_pouch",)),
        ),
        radius_mm=RADIUS_MM,
        entry_displacement_mm=0.0,  # Bruker の解 (1.02) から始めない
        terms=t,
    )


def run_once(run_dir, frame, mode, terms, al_pouch_a, k=1.0):
    run_dir.mkdir(parents=True, exist_ok=True)
    instprm = run_dir / "mo.instprm"
    instprm.write_text(INSTPRM, encoding="ascii")
    cifs = write_cifs(run_dir / "cif",
                      al_a=AL_A if mode.startswith(("al_fixed", "both_fixed")) else 4.040,
                      cu_a=CU_A if mode.startswith(("cu_fixed", "both_fixed")) else 3.610,
                      al_pouch_a=al_pouch_a)
    # Al_pouch は常に格子固定 (Al 固定の回は文献値、Cu 固定の回は直前の反復の Al の値)
    fixed = {"Cu", "Al_pouch", "Al_pouch_up"} if mode.startswith("cu_fixed") else {"Al", "Al_pouch", "Al_pouch_up"}
    if mode.startswith("both_fixed"):
        fixed = {"Cu", "Al", "Al_pouch"}
    phases = [
        PhaseSpec(structure_path=str(cifs[n]), phase_name=n, refine_cell=n not in fixed)
        for n in ("Cu", "Al", "Al_pouch", *(("Al_pouch_up",) if UPSTREAM_POUCH else ()), "NMC", *ANODE)
    ]
    corrected = mode.endswith("_corr")
    spec = HistogramSpec(
        data_path=frame, instrument_path=str(instprm), radiation=Radiation.XRAY_LAB,
        geometry=Geometry.DEBYE_SCHERRER, data_format="XY",
        two_theta_limits=(7.2, 26.9), excluded_regions=EXCLUDED,
        cell_layers=stack(terms, k) if corrected else None,
    )
    recipe = [
        RefinementStage("S0", {"background": {"coeffs": 12}, "scale": True}),
        RefinementStage("S1", {"profile": True}),
        # s₀ は格子・ze と同じ段で解放する (別段にすると ze と取り合って僅差で revert される; 初回の実測)
        RefinementStage("S2", {"cell": True, "displacement": True}
                        | ({"cell_displacement": True} if corrected else {})),
    ]
    recipe += [
        RefinementStage("S3", {"preferred_orientation": True}),
        RefinementStage("S4", {"size_strain": True}),
    ]
    t0 = time.time()
    res = eng.run_topas_rietveld(
        [spec], phases, recipe=recipe, save_gpx=False, keep_project=str(run_dir / "project"),
        max_cyc=30,
    )
    return res, t0


def main() -> None:
    work, frame, mode = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
    terms = sys.argv[5] if len(sys.argv) > 5 else "bruker"
    k = float(sys.argv[6]) if len(sys.argv) > 6 else 1.0
    tag = f"{mode}_{terms}" + (f"_k{k:g}" if len(sys.argv) > 6 else "") + ("_up" if UPSTREAM_POUCH else "")
    al_pouch_a = AL_A if mode.startswith(("al_fixed", "both_fixed")) else 4.040
    history = []
    for it in range(TIE_ITERS if mode.startswith("cu_fixed") else 1):
        res, t0 = run_once(work / tag / f"it{it}", frame, mode, terms, al_pouch_a, k)
        history.append({"al_pouch_a_in": al_pouch_a, "al_a_out": res.refined_cells["Al"][0],
                        "rwp": res.final_rwp})
        print(tag, it, history[-1], flush=True)
        al_pouch_a = res.refined_cells["Al"][0]
    corrected = mode.endswith("_corr")
    out = {
        "mode": mode, "terms": terms, "corrected": corrected, "frame": frame,
        "tie_history": history, "k": k,
        "final_rwp": res.final_rwp,
        "cells": {k: list(v) for k, v in res.refined_cells.items()},
        "cell_esd": {k: str(v) for k, v in res.cell_esd.items()},
        "s0_mm": list(res.hist_cell_displacement_mm),
        "s0_esd": list(res.hist_cell_displacement_esd),
        "mu": [list(map(list, h)) for h in res.hist_cell_layer_mu],
        "stages": [
            {"label": s.label, "rwp": s.rwp, "reverted": s.reverted, "note": s.note}
            for s in res.stage_results
        ],
        "phase_fractions": dict(getattr(res, "phase_fractions", {}) or {}),
        "warnings": [str(w) for w in getattr(res, "warnings", ()) or ()],
        "undetermined": [str(w) for w in res.undetermined_parameters],
        "seconds": time.time() - t0,
    }
    (work / f"{tag}.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(tag, "Rwp", res.final_rwp, "Al", out["cells"].get("Al"), "Cu", out["cells"].get("Cu"),
          "s0", out["s0_mm"])


if __name__ == "__main__":
    main()
