"""保存 gpx (S4 受理状態) に size/mustrain を立てて GSAS を直接回し、例外の traceback を取る。"""

import shutil
import sys
import traceback

import numpy as np

from GSASII import GSASIIscriptable as G2sc
from GSASII import GSASIIstrMain as G2stM

src, dst = sys.argv[1], sys.argv[2]
shutil.copy(src, dst)
gpx = G2sc.G2Project(gpxfile=dst)
hists = gpx.histograms()
for ph in gpx.phases():
    ph.set_HAP_refinements(
        {
            "Size": {"type": "isotropic", "refine": True},
            "Mustrain": {"type": "isotropic", "refine": True},
        },
        histograms=hists,
    )
gpx.data["Controls"]["data"]["max cyc"] = 10
gpx.save()
# G2Project.refine は Refine の失敗戻り値を捨てるので、Refine を直接呼んで traceback を出す
orig = G2stM.Refine


def wrapped(*a, **k):
    try:
        return orig(*a, **k)
    except Exception:
        traceback.print_exc()
        raise


G2stM.Refine = wrapped

np.seterr(all="ignore")
try:
    res = G2stM.Refine(dst)
    print("Refine returned:", res if not isinstance(res, tuple) else res[:2])
except Exception as e:
    print("EXC", repr(e))
