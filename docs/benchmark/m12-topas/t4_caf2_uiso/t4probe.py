"""T4 CaF2 Uiso<0 の切り分けプローブ (GSAS-II)。

usage: python t4probe.py <variant> <outdir>
"""

import json
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation
from tsumugin.autorietveld.engine import run_auto_rietveld
from tsumugin.autorietveld.model import RefinementStage
from tsumugin.autorietveld.recipe import build_recipe
from tsumugin.store.ledger import Ledger

LEDGER = Ledger()

D = Path("docs/benchmark/testdata/m7/tofcw")
variant, outdir = sys.argv[1], Path(sys.argv[2])
outdir.mkdir(parents=True, exist_ok=True)

HX = HistogramSpec(
    data_path=str(D / "11BM_NAC.fxye"),
    instrument_path=str(D / "11bm_gsas.prm"),
    radiation=Radiation.XRAY_SYNCHROTRON,
    geometry=Geometry.DEBYE_SCHERRER,
    data_format="FXYE",
    two_theta_limits=(2.5, 32.0),
    temperature=298.0,
)
HT1 = HistogramSpec(
    data_path=str(D / "PG3_22048.gsa"),
    instrument_path=str(D / "POWGEN_1066.instprm"),
    radiation=Radiation.NEUTRON_TOF,
    geometry=Geometry.DEBYE_SCHERRER,
    data_format="GSAS",
    two_theta_limits=(11750.0, 103794.0),
    temperature=298.0,
)
HT2 = HistogramSpec(
    data_path=str(D / "PG3_22049.gsa"),
    instrument_path=str(D / "POWGEN_2665.instprm"),
    radiation=Radiation.NEUTRON_TOF,
    geometry=Geometry.DEBYE_SCHERRER,
    data_format="GSAS",
)
NAC = PhaseSpec(structure_path=str(D / "NAC.cif"), phase_name="NAC")
CAF2 = PhaseSpec(structure_path=str(D / "CaF2.cif"), phase_name="CaF2")


def iso_nac_cif() -> str:
    """NAC.cif を Uani → Uiso (U_equiv) に置き換えた等方版。"""
    txt = (D / "NAC.cif").read_text()
    txt = txt.replace(" Uani ", " Uiso ")
    # aniso ループを丸ごと落とす
    txt = re.sub(
        r"loop_\s*\n\s*_atom_site_aniso_label.*?(?=\n\s*\n|\nloop_|\Z)", "", txt, flags=re.S
    )
    p = outdir / "NAC_iso.cif"
    p.write_text(txt)
    return str(p)


hists = [HX, HT1, HT2]
phases = [NAC, CAF2]
recipe = None
kw: dict = {}

if variant == "base":
    pass
elif variant == "no_11bm":
    hists = [HT1, HT2]
elif variant == "no_1066":
    hists = [HX, HT2]
elif variant == "no_2665":
    hists = [HX, HT1]
elif variant == "only_11bm":
    hists = [HX]
elif variant == "only_tof":
    hists = [HT1, HT2]
elif variant == "caf2_uiso_frozen":
    phases = [NAC, replace(CAF2, free_uiso_labels=())]
elif variant == "caf2_ca_only":  # F 凍結・Ca だけ解放 (縮退の検査)
    phases = [NAC, replace(CAF2, free_uiso_labels=("CA1",))]
elif variant == "caf2_f_only":
    phases = [NAC, replace(CAF2, free_uiso_labels=("F2",))]
elif variant == "nac_iso":
    phases = [replace(NAC, structure_path=iso_nac_cif()), CAF2]
elif variant in ("abs_before_uiso", "abs_after"):
    stages = list(build_recipe(hists, phases))
    abs_stage = RefinementStage(label="absorption", flags={"absorption": True}, note="probe")
    if variant == "abs_after":
        stages.append(abs_stage)
    else:
        idx = next(i for i, s in enumerate(stages) if "uiso" in s.flags)
        stages.insert(idx, abs_stage)
    recipe = stages
elif variant == "upto_uiso":  # size_strain 前で止めて、その時点の Uiso を見る
    stages = list(build_recipe(hists, phases))
    idx = next(i for i, s in enumerate(stages) if "uiso" in s.flags)
    recipe = stages[: idx + 1]
elif variant == "ss_before_uiso":  # size_strain を Uiso の前へ (プロファイルが合ってから Uiso)
    stages = list(build_recipe(hists, phases))
    iu = next(i for i, s in enumerate(stages) if "uiso" in s.flags)
    iss = next(i for i, s in enumerate(stages) if "size_strain" in s.flags)
    stages[iu], stages[iss] = stages[iss], stages[iu]
    recipe = stages
elif variant == "bkg20":
    recipe = build_recipe(hists, phases, background_coeffs=20)
else:
    raise SystemExit(f"unknown variant {variant}")

t0 = time.time()
res = run_auto_rietveld(
    hists,
    phases,
    recipe=recipe,
    max_cyc=10,
    keep_gpx=str(outdir / f"{variant}.gpx"),
    ledger=LEDGER,
    **kw,
)
out = {
    "variant": variant,
    "seconds": round(time.time() - t0, 1),
    "final_rwp": res.final_rwp,
    "histogram_rwp": list(res.histogram_rwp),
    "validity_passed": res.validity.passed,
    "atom_uiso": {k: dict(v) for k, v in res.atom_uiso.items()},
    "phase_fractions": dict(res.phase_fractions),
    "cells": {k: list(v) for k, v in res.refined_cells.items()},
    "hist_absorption": list(res.hist_absorption),
    "stages": [
        {
            "label": s.label,
            "rwp": s.rwp,
            "reverted": s.reverted,
            "reason": getattr(s, "revert_reason", ""),
        }
        for s in res.stage_results
    ],
    "gpx": res.gpx_path,
    "errors": [e.payload for e in LEDGER.entries if e.kind == "m7_stage_error"],
}
(outdir / f"{variant}.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
print(
    json.dumps(
        {
            k: out[k]
            for k in (
                "variant",
                "final_rwp",
                "histogram_rwp",
                "atom_uiso",
                "phase_fractions",
                "seconds",
            )
        },
        ensure_ascii=False,
    )
)
