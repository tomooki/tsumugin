"""保存 gpx を別プロセスで再評価し、初期 chi² が記録 chisq と一致するかを見る。"""

import re
import shutil
import subprocess
import sys
from pathlib import Path

from GSASII import GSASIIscriptable as G2sc

py = sys.executable
for src in map(Path, sys.argv[1:]):
    rec = G2sc.G2Project(gpxfile=str(src))["Covariance"]["data"]["Rvals"]
    dst = src.with_name("re_" + src.name)
    shutil.copy(src, dst)
    code = (
        "import numpy as np; np.seterr(all='ignore')\n"
        "from GSASII import GSASIIstrMain as M\n"
        f"M.Refine(r'{dst}')\n"
    )
    p = subprocess.run([py, "-c", code], capture_output=True, text=True, errors="replace")
    m = re.search(r"initial chi\^2 ([0-9.e+]+)", p.stdout + p.stderr)
    print(
        "REEVAL %-16s recorded chisq=%.4g Rwp=%.3f | fresh initial chisq=%s"
        % (src.stem, rec["chisq"], rec["Rwp"], m.group(1) if m else "?"),
        flush=True,
    )
