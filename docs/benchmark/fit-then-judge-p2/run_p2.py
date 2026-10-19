"""P2 (P0 v1.7, 探索的) の実行: 各 (事例, アーム) を **1 回だけ** 回す (P0 §3.4)。

- 事例は `prepare_p2.py` が組んだ ``<p2>/cases/<case>/case.json``。結果は ``<p2>/runs/<case>.json`` (私的 — hold-out の値を含む)。
- **既に結果がある事例は回さない** (結果を見ての再実行の禁止)。基盤の故障で落ちた事例だけを ``--retry-failed-infra`` で回し直し、
  理由を ledger に書く。
- 1 事例ごとに: 全アーム (`prereg_eval.arms.run_arms`) → 事後の収束検査込みの `ArmOutcome` → 出版状態 (claims) →
  テンプレートの単発に主相のプローブ (R3 (iii) の検出力)。環境の指紋と BLAS のスレッド数を記録する。

    python run_p2.py --p2 <私的な p2 ディレクトリ> [--only <case>]
"""

from __future__ import annotations

import argparse
import os
import json
import platform
import subprocess
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

# P0 §3.4: BLAS のスレッド数を固定する (numpy/GSAS は関数の中で遅延 import するので、ここで足りる)
for _var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_var] = "1"

#: R3 (iii) の hold-out の主相プローブ (ゼロ点は BB だけ — v1.7)
MAIN_PROBES = ("zero_fixed", "uiso_grouping")
CLAIM_ARMS = ("B-single", "B-AB", "T-single", "T-AB")


def environment() -> dict:
    import numpy

    env = {"python": platform.python_version(), "numpy": numpy.__version__, "platform": platform.platform(),
           "omp_threads": os.environ.get("OMP_NUM_THREADS", ""), "openblas_threads": os.environ.get("OPENBLAS_NUM_THREADS", "")}
    try:
        from GSASII import GSASIIpath

        env["gsas2"] = str(GSASIIpath.GetVersionNumber())
    except Exception:  # noqa: BLE001
        env["gsas2"] = "unknown"
    return env


FREEZE = Path(__file__).resolve().parents[1] / "fit-then-judge-freeze" / "freeze_manifest_v1.7.json"


def frozen_identity() -> dict:
    """P0 §8-4: 従う P0 の版・凍結 manifest の sha256。部品の sha256 が凍結と違えば止める (凍結版で回していると言えない)。"""
    from tsumugin.prereg_eval.freeze import content_sha256, freeze_manifest

    frozen = json.loads(FREEZE.read_text(encoding="utf-8"))
    root = FREEZE.parents[3]
    now = freeze_manifest(root, p0_commit=frozen["p0_commit"])
    if now["components"] != frozen["components"]:
        raise SystemExit("凍結した部品のファイルが v1.7 の凍結 manifest と違う — 凍結版で回せない")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=root).stdout.strip()
    dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True,
                           cwd=root).stdout.strip()
    here = Path(__file__).resolve().parent
    return {"p0_commit": frozen["p0_commit"], "freeze_manifest": FREEZE.name,
            "freeze_manifest_sha256": content_sha256(FREEZE),
            "code_commit": commit, "worktree_dirty": bool(dirty),
            # P2 の駆動スクリプトは凍結の部品の外 (凍結後に書いた) — 版はその sha256 で残す
            "driver_sha256": {f.name: content_sha256(f) for f in sorted(here.glob("*.py"))}}


def build_inputs(spec: dict):
    from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation

    hist = HistogramSpec(data_path=spec["data"], instrument_path=spec["instrument"],
                         radiation=Radiation(spec["radiation"]), geometry=Geometry(spec["geometry"]),
                         data_format=spec["data_format"])
    phases = [PhaseSpec(p["start"], p["name"]) for p in spec["phases"]]
    return hist, phases


def _outcome_dict(outcome) -> dict:  # noqa: ANN001
    d = asdict(outcome)
    d["values"] = [asdict(v) for v in outcome.values]
    return d


def run_case(spec: dict, gpx_root: Path, identity: dict | None = None) -> dict:
    from tsumugin.claims.publication import publication_state
    from tsumugin.prereg_eval.adapter import outcome_from_result, posthoc_converged
    from tsumugin.prereg_eval.arms import run_arms
    from tsumugin.prereg_eval.probe_run import run_probe
    from tsumugin.template.declarations import TemplateDeclarations

    hist, phases = build_inputs(spec)
    decl = TemplateDeclarations.from_dict({"target_phase": spec["target"]})
    t0 = time.time()
    arms = run_arms([hist], phases, decl, run_kwargs={"gpx_dir": str(gpx_root / spec["case"])})
    rec: dict = {"case": spec["case"], "set": spec["set"], "seconds": None, "arms": {}, "claims": {},
                 "multistart": {}, "probes": {}, "environment": environment(), "frozen": identity or {},
                 "time": datetime.now(timezone.utc).isoformat()}
    for name, run in arms.items():
        if run is None:
            rec["arms"][name] = None
            continue
        oc = outcome_from_result(run.result, histograms=run.histograms, phases=run.phases, error=run.error,
                                 posthoc_converged=posthoc_converged(run.posthoc_shift_esd))
        rec["arms"][name] = {**_outcome_dict(oc), "posthoc_shift_esd": run.posthoc_shift_esd,
                             "background_coeffs": run.background_coeffs, "stages": list(run.stage_labels),
                             "gpx": getattr(run.result, "gpx_path", "") if run.result is not None else "",
                             "main_phase": _main_phase(run.result)}
        if name in CLAIM_ARMS and run.result is not None:
            st = publication_state(run.result, list(run.phases), multistart=run.multistart, derivation=run.derivation)
            rec["claims"][name] = st.get("claims")
            ms = run.multistart
            rec["multistart"][name] = None if ms is None else {
                "perturbation_applied": bool(getattr(ms, "perturbation_applied", False)),
                "perturbation_had_no_effect": bool(getattr(ms, "perturbation_had_no_effect", False)),
            }
    t = arms.get("T-single")
    gpx = getattr(getattr(t, "result", None), "gpx_path", "") if t is not None else ""
    if gpx and rec["arms"]["T-single"] and not rec["arms"]["T-single"]["failed"]:
        for p in MAIN_PROBES:
            if p == "zero_fixed" and spec["geometry"] != "bragg_brentano":
                rec["probes"][p] = {"outcome": "not_applicable(debye-scherrer refines zero)"}
                continue
            out = run_probe(gpx, p, phase=spec["target"] if p == "uiso_grouping" else None)
            rec["probes"][p] = {"outcome": out.outcome, "power": out.power, "k": out.k, "statistic": out.statistic}
    rec["seconds"] = round(time.time() - t0, 1)
    return rec


def _main_phase(result) -> str | None:  # noqa: ANN001
    from tsumugin.prereg_eval.values import main_phase

    return None if result is None else main_phase(result)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--p2", required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--retry-failed-infra", default="", help="基盤の故障で落ちた事例 (理由を書く)")
    args = ap.parse_args()
    p2 = Path(args.p2)
    runs = p2 / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    ledger = p2 / "p2_ledger.jsonl"
    identity = frozen_identity()
    for cj in sorted((p2 / "cases").glob("*/case.json")):
        spec = json.loads(cj.read_text(encoding="utf-8"))
        case = spec["case"]
        if args.only and case != args.only:
            continue
        out = runs / f"{case}.json"
        if out.exists():
            continue  # 1 回だけ (§3.4)
        retry = bool(args.retry_failed_infra)
        try:
            rec = run_case(spec, p2 / "gpx", identity)
        except Exception as exc:  # noqa: BLE001 — 基盤の故障は記録して止めずに次へ (結果ファイルは書かない)
            with ledger.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"case": case, "infra_error": f"{type(exc).__name__}: {exc}"[:500],
                                    "time": datetime.now(timezone.utc).isoformat()}) + "\n")
            print(case, "INFRA ERROR", type(exc).__name__, flush=True)
            continue
        out.write_text(json.dumps(rec, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
        with ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"case": case, "ran": True, "retry_reason": args.retry_failed_infra if retry else "",
                                "seconds": rec["seconds"], "time": rec["time"]}) + "\n")
        print(case, rec["seconds"], flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
