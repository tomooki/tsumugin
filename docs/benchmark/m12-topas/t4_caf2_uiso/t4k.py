"""収束済み 11BM 単独 gpx (再評価で記録 chisq を再現する) から 1 要素だけ変えて再精密化する。

usage: python t4k.py <base.gpx> <mode> <outdir>
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from GSASII import GSASIIscriptable as G2sc

base, mode, outdir = sys.argv[1], sys.argv[2], Path(sys.argv[3])
outdir.mkdir(parents=True, exist_ok=True)
dst = str(outdir / f"k_{mode}.gpx")
shutil.copy(base, dst)
g = G2sc.G2Project(gpxfile=dst)
H = g.histograms()
caf2 = g.phase("CaF2")


def set_uiso(ca, f):
    for a in caf2.atoms():
        a.uiso = ca if a.label == "CA1" else f
        a.refinement_flags = ""


def ionic(phase, mapping):
    gen = phase.data["General"]
    ct = gen["AtomPtrs"][1]
    for row in phase.data["Atoms"]:
        row[ct] = mapping.get(row[ct], row[ct])
    gen["AtomTypes"] = [mapping.get(t, t) for t in gen["AtomTypes"]]
    for key in ("Isotopes", "Isotope"):
        if key in gen:
            gen[key] = {mapping.get(k, k): v for k, v in gen[key].items()}


parts = mode.split("+")
for p in parts:
    if p == "rerun":
        pass
    elif p.startswith("freeze"):  # freeze=<ca>=<f>
        _, ca, f = p.split("=")
        set_uiso(float(ca), float(f))
    elif p == "ionic":
        ionic(caf2, {"Ca": "Ca+2", "F": "F-1"})
    elif p == "ext":
        caf2.data["Histograms"][H[0].name]["Extinction"][1] = True
    elif p == "abs":
        H[0].data["Sample Parameters"]["Absorption"][1] = True
    elif p == "caf2ms_off":  # 11BM 上の CaF2 size/mustrain を凍結
        hap = caf2.data["Histograms"][H[0].name]
        hap["Size"][2] = [False] * len(hap["Size"][2])
        hap["Mustrain"][2] = [False] * len(hap["Mustrain"][2])
    elif p.startswith("bkg"):  # bkg<n>: 背景項数を n へ
        n = int(p[3:])
        bk = H[0].data["Background"][0]
        bk[2] = n
        del bk[3:]
        bk.extend([0.0] * n)
        bk[1] = True
    elif p.startswith("tmax"):  # tmax<deg>: 高角側リミット
        H[0].data["Limits"][1][1] = float(p[4:])
    elif p.startswith("md"):  # md111 / md100: CaF2 の March-Dollase (11BM)
        po = caf2.data["Histograms"][H[0].name]["Pref.Ori."]
        po[0] = "MD"
        po[1] = 1.0
        po[2] = True
        po[3] = [int(c) for c in p[2:]]
    elif p == "nacU_off":  # NAC の異方 U を凍結 (CIF 値ではなく現在値で)
        nac = g.phase("NAC")
        for a in nac.atoms():
            a.refinement_flags = a.refinement_flags.replace("U", "")
    else:
        raise SystemExit(p)
g.data["Controls"]["data"]["max cyc"] = 20
g.save()
code = (
    "import numpy as np; np.seterr(all='ignore')\n"
    "from GSASII import GSASIIstrMain as M\n"
    f"r = M.Refine(r'{dst}'); print('REFINE_OK', r[0] if isinstance(r, tuple) else r)\n"
)
p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, errors="replace")
ok = re.search(r"REFINE_OK (\S+)", p.stdout)
g = G2sc.G2Project(gpxfile=dst)
caf2 = g.phase("CaF2")
cov = g["Covariance"]["data"]
sig = dict(zip(cov["varyList"], cov.get("sig", [])))
rv = cov["Rvals"]
h = g.histograms()[0]
rl = h.data["Reflection Lists"]["CaF2"]["RefList"]
out = {
    "mode": mode,
    "ok": ok.group(1) if ok else None,
    "Rwp": float(rv["Rwp"]),
    "chisq": float(rv["chisq"]),
    "nvar": len(cov["varyList"]),
    "uiso": {a.label: float(a.uiso) for a in caf2.atoms()},
    "uiso_esd": {k: float(v) for k, v in sig.items() if k.startswith("1::AUiso")},
    "ext": float(caf2.data["Histograms"][h.name]["Extinction"][0]),
    "abs": float(h.data["Sample Parameters"]["Absorption"][0]),
    "scale_caf2": float(caf2.data["Histograms"][h.name]["Scale"][0]),
    "refl": [[int(r[0]), int(r[1]), int(r[2]), float(r[4]), float(r[8]), float(r[9])] for r in rl],
}
(outdir / f"k_{mode}.json").write_text(json.dumps(out))
print("K", json.dumps({k: v for k, v in out.items() if k != "refl"}), flush=True)
