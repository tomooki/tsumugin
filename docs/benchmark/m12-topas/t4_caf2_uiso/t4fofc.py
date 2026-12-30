"""11BM 単独の k_*.json の CaF2 反射から ln(Fo²/Fc²) を s² に回帰し bootstrap する。

usage: python t4fofc.py <k_*.json> [...]
refl 行は [h, k, l, d, Fo², Fc²] (t4k.py の出力)。強い反射 = Fc² が最大の 1% 以上。
"""

import json
import sys

import numpy as np

rng = np.random.default_rng(0)
for path in sys.argv[1:]:
    d = json.load(open(path))
    r = np.array(d["refl"], dtype=float)
    h, k, l_, dsp, fo, fc = r.T
    m = (fc > 0.01 * fc.max()) & (fo > 0)
    h, k, l_, dsp, fo, fc = h[m], k[m], l_[m], dsp[m], fo[m], fc[m]
    y = np.log(fo / fc)
    s2 = (1 / (2 * dsp)) ** 2
    odd = (h % 2 == 1) & (k % 2 == 1) & (l_ % 2 == 1)

    def fit(idx):
        A = np.c_[np.ones(idx.sum()), s2[idx]]
        c, *_ = np.linalg.lstsq(A, y[idx], rcond=None)
        return c, y[idx] - A @ c

    print(path, "uiso", d["uiso"], "n", m.sum(), "odd", odd.sum())
    for name, sel in (("all", np.ones_like(odd)), ("odd", odd)):
        c, res = fit(sel)
        dU = -c[1] / (16 * np.pi**2)
        boot = []
        idx = np.flatnonzero(sel)
        for _ in range(4000):
            pick = rng.choice(idx, idx.size)
            A = np.c_[np.ones(pick.size), s2[pick]]
            cb, *_ = np.linalg.lstsq(A, y[pick], rcond=None)
            boot.append(-cb[1] / (16 * np.pi**2))
        boot = np.array(boot)
        print(
            f"  {name}: n={sel.sum()} dU={dU:+.4f} boot_sd={boot.std():.4f} "
            f"CI95=[{np.percentile(boot, 2.5):+.4f},{np.percentile(boot, 97.5):+.4f}] "
            f"resid_sd_after_bestU={res.std(ddof=2):.3f} raw_sd={y[sel].std():.3f}"
        )
    for hh, kk, ll, yy in zip(h, k, l_, y):
        if (hh, kk, ll) in ((1, 1, 1), (3, 1, 1), (3, 3, 1), (5, 1, 1), (3, 3, 3)):
            print(f"   {int(hh)}{int(kk)}{int(ll)} ratio={np.exp(yy):.2f}")
    c, res = fit(odd)
    for hh, kk, ll, rr, o in zip(h, k, l_, y - (c[0] + c[1] * s2), odd):
        if o:
            print(f"   odd {int(hh)}{int(kk)}{int(ll)} resid_after_bestU={np.exp(rr):.2f}")
