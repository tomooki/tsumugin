"""keep_project の最終 .out を計算のみで回し、obs/calc/diff を描く (相ごとの Out_X_Ycalc は str 内で通らない)。

使い方: python -I plotfit.py <src_dir> <project_dir> <out_png> [stage]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from tsumugin.topas.driver import run_tc  # noqa: E402

proj = Path(sys.argv[2])
outs = sorted(proj.glob("stage*.out"), key=lambda p: int(re.search(r"(\d+)", p.stem).group(1)))
src = outs[-1] if len(sys.argv) <= 4 else proj / f"stage{sys.argv[4]}.out"
text = src.read_text(encoding="utf-8", errors="replace")
text = re.sub(r"^\s*iters\s+\d+", "", text, flags=re.M)
text = "iters 0\n" + text
text = text.replace('xdd "hist0.xye"', 'xdd "hist0.xye"\n   Out_X_Ycalc("fit.txt")', 1)
run_tc(text, workdir=proj, basename="plotfit", timeout=600.0)
c = np.loadtxt(proj / "fit.txt")
o = np.loadtxt(proj / "hist0.xye")
y = np.interp(c[:, 0], o[:, 0], o[:, 1])
d = np.column_stack([c[:, 0], y, c[:, 1], y - c[:, 1]])
fig, axs = plt.subplots(3, 1, figsize=(16, 12), gridspec_kw={"height_ratios": [3, 3, 1]})
for ax, lim in zip(axs[:2], [(7.2, 27), (16.5, 23.5)]):
    ax.plot(d[:, 0], d[:, 1], "k.", ms=2, label="obs")
    ax.plot(d[:, 0], d[:, 2], "r-", lw=0.8, label="calc")
    ax.set_xlim(*lim)
    ax.set_yscale("log")
    ax.set_ylim(50, None)
    ax.legend(fontsize=7, ncol=5)
axs[2].plot(d[:, 0], d[:, 3], "b-", lw=0.6)
axs[2].set_xlim(7.2, 27)
fig.suptitle(f"{proj.parent.name} {src.name}")
fig.tight_layout()
fig.savefig(sys.argv[3], dpi=75)
print("ok", src.name)
