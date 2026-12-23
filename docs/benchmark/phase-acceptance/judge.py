"""``fit_cases.py`` の結果に受理の判定を当て、固定 1% と食い違う件を並べる (README.md)。

    PYTHONPATH=src python docs/benchmark/phase-acceptance/judge.py <out> [--rows rows.json]
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

import numpy as np

from tsumugin.insitu.acceptance import phase_addition_significance
from tsumugin.insitu.engine import _model_bic
from tsumugin.insitu.model import PhaseIdConfig

PID = PhaseIdConfig()
FIXED_GAIN = 0.01  # 旧既定


def judge(path: Path) -> dict:
    row = json.loads(path.read_text(encoding="utf-8"))
    z = np.load(path.with_suffix(".npz"))
    b, a = row["before"], row["after"]
    gain = (b["rwp"] - a["rwp"]) / b["rwp"]
    k = max(a["n_params"] - b["n_params"], PID.bic_per_phase_params)
    sig = phase_addition_significance(z["r0"], z["r1"], z["s"], extra_params=k) if z["x0"].size == z["x1"].size else None
    old_bic = [_model_bic(r["gof"], r["n_obs"], n, PID.bic_base_params, PID.bic_per_phase_params)
               for r, n in ((b, 1), (a, 2))]
    cell = row["cell"]
    keep = ("family", "case", "candidate", "present", "true_wt", "counts", "mismatch", "seed", "frame", "spike", "freeze",
            "fraction", "wt", "wt_esd")
    return {
        **{key: row[key] for key in keep if key in row},
        "rwp_before": b["rwp"], "rwp_after": a["rwp"], "gof_after": a["gof"], "gain": gain,
        "guards": bool((row["fraction"] or 0.0) > PID.frac_min and cell and min(cell[:3]) > 1.0),
        "gain_1pct": gain > FIXED_GAIN,
        "plain_bic": old_bic[1] < old_bic[0],
        "significant": None if sig is None else sig.significant,
        "trial_ok": sig is not None and not sig.trial_fit_worse,
        **({} if sig is None else {k_: v for k_, v in sig.to_dict().items() if k_ != "significant"}),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--rows", type=Path)
    ns = ap.parse_args()
    rows = [judge(p) for p in sorted(ns.out.glob("*.json"))]
    print("追加後の方が合っていない試行 (集計から除く):",
          Counter((r["family"], r.get("freeze"), r["present"]) for r in rows if not r["trial_ok"]))
    for fam in ("synth", "cateo3", "synth2", "cucr2o4"):
        for guards in (False, True):
            print(f"\n== {fam} ({'分率・セルのガード込み' if guards else 'スコア基準だけ'})")
            for present in (True, False):
                sub = [r for r in rows if r["family"] == fam and r["present"] is present and r["trial_ok"]]
                hits = {c: sum(bool(r[c]) and (r["guards"] or not guards) for r in sub)
                        for c in ("gain_1pct", "plain_bic", "significant")}
                both = sum(bool(r["gain_1pct"] and r["significant"]) and (r["guards"] or not guards) for r in sub)
                print(f"  {'真の相' if present else '偽の相'} n={len(sub)}: {hits} 両方={both}")
    print("\n== 固定 1% と有意性が食い違う件")
    print(Counter((r["family"], r["present"], r["gain_1pct"], r["significant"]) for r in rows))
    for r in rows:
        if r["gain_1pct"] != r["significant"]:
            print(f"{r['case']:48s} present={r['present']!s:5} gain={100 * r['gain']:6.2f}% 1%={r['gain_1pct']!s:5} "
                  f"sig={r['significant']} dBIC={r.get('delta_bic', float('nan')):9.1f} "
                  f"tau={r.get('autocorrelation_time', float('nan')):6.1f} k={r.get('extra_params')} "
                  f"guards={r['guards']} wt={r['wt']}")
    if ns.rows:
        short = [{k: float(f"{v:.5g}") if isinstance(v, float) else v for k, v in r.items()} for r in rows]
        ns.rows.write_text("[\n" + ",\n".join(json.dumps(r) for r in short) + "\n]\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
