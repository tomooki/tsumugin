"""gpx の共分散から CaF2 Ca Uiso と強く相関する変数を列挙し、ヒストグラム別 Rwp も出す。"""

import sys

import numpy as np
from GSASII import GSASIIscriptable as G2sc

gpx = G2sc.G2Project(gpxfile=sys.argv[1])
cov = gpx["Covariance"]["data"]
vl = cov["varyList"]
C = np.asarray(cov["covMatrix"])
sig = np.sqrt(np.diag(C))
R = C / np.outer(sig, sig)
vals = cov.get("variables", [None] * len(vl))
for h in gpx.histograms():
    print("HIST", h.name, "wR=%.3f" % h.get_wR())
for ph in gpx.phases():
    print(
        "PHASE",
        ph.name,
        "pId",
        ph.id,
        [(a.label, a.uiso if a.adp_flag == "I" else "aniso") for a in ph.atoms()],
    )
targets = [i for i, n in enumerate(vl) if ":AUiso:" in n]
for t in targets:
    print("==", vl[t], "val=%.5f esd=%.5f" % (vals[t], sig[t]))
    order = np.argsort(-np.abs(R[t]))
    for j in order[1:13]:
        print("   %-24s r=%+.3f" % (vl[j], R[t, j]))
