"""S-eval に反証プローブを当て、R3 (i)(ii) の検出率・誤発火率を集計する (P0 §7 R3。計画 `docs/tasks/fit-then-judge/s-eval.md`)。

    uv run python docs/benchmark/fit-then-judge-seval/run_seval.py [--only seval001] [--summarize]

- 事例ごとにテンプレートの単発 (`T-single` と同じ `run_recipe_search(names=("template",))`) を回し、その最終 gpx に
  凍結したプローブ (`prereg_eval.probe_run.run_probe`) を当てる。注入事例はその種類 1 つ、無注入事例は 5 種すべて。
- テンプレートが失敗した事例のプローブは ``unevaluated(template failed)`` (反証なしにしない — P0 §5.3)。
- 結果は ``results/runs/<case>.json`` (gitignore)。``--summarize`` で R3 の表を出す。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
PROBE_IDS = ("zero_fixed", "minor_cell_frozen", "minor_coords_frozen", "minor_uiso_frozen", "uiso_grouping")
MAIN_PROBES = ("zero_fixed", "uiso_grouping")
MINOR_PROBES = ("minor_cell_frozen", "minor_coords_frozen", "minor_uiso_frozen")
#: P0 §7.1 R3 の下限
MIN_DETECT_MAIN = 0.8
MIN_DETECT_MINOR = 0.5
MAX_FALSE_ALARM = 0.10
MAX_UNEVALUATED = 0.5


def probe_phase(probe: str) -> str | None:
    return "MINOR" if probe in MINOR_PROBES else ("MAIN" if probe == "uiso_grouping" else None)


def applicability(probe: str, instrument: str) -> str | None:
    """そのプローブが当てられない理由 (当てられるなら None)。当てられないものは分母に入れない (v1.7)。

    テンプレートは Debye–Scherrer でゼロ点を既に精密化するので、ゼロ点の固定という既定が無い。
    """
    if probe == "zero_fixed" and instrument != "lab_bb":
        return "debye-scherrer refines zero"
    return None


def probes_for(manifest: Mapping) -> tuple[str, ...]:
    return PROBE_IDS if manifest["probe"] == "clean" else (manifest["probe"],)


def summarize(records: Sequence[Mapping]) -> dict:
    """R3 (i)(ii) の集計 (純関数)。``records`` は事例ごとの {probe, magnitude, outcomes: {probe: outcome}}。"""
    table: dict[str, dict] = {}
    def applicable(o: str) -> bool:
        return not o.startswith("not_applicable")

    for p in PROBE_IDS:
        inj = [o for o in (r["outcomes"].get(p, "unevaluated(missing)") for r in records if r["probe"] == p)
               if applicable(o)]
        clean = [o for o in (r["outcomes"].get(p, "unevaluated(missing)") for r in records if r["probe"] == "clean")
                 if applicable(o)]
        unev_inj = sum(o.startswith("unevaluated") for o in inj)
        unev_clean = sum(o.startswith("unevaluated") for o in clean)
        ev_inj = [o for o in inj if not o.startswith("unevaluated")]
        ev_clean = [o for o in clean if not o.startswith("unevaluated")]
        detect = sum(o == "refuted" for o in ev_inj) / len(ev_inj) if ev_inj else None
        false_alarm = sum(o == "refuted" for o in ev_clean) / len(ev_clean) if ev_clean else None
        by_mag = {}
        for m in (1.0, 3.0):
            sub = [o for o in (r["outcomes"].get(p, "unevaluated(missing)") for r in records
                               if r["probe"] == p and r["magnitude"] == m) if applicable(o)]
            ev = [o for o in sub if not o.startswith("unevaluated")]
            by_mag[str(m)] = {"n": len(sub), "evaluated": len(ev),
                              "detected": sum(o == "refuted" for o in ev)}
        unev_rate = (unev_inj + unev_clean) / (len(inj) + len(clean)) if (inj or clean) else None
        floor = MIN_DETECT_MAIN if p in MAIN_PROBES else MIN_DETECT_MINOR
        indeterminate = unev_rate is None or unev_rate > MAX_UNEVALUATED
        fired = []
        if not indeterminate:
            if detect is not None and detect < floor:
                fired.append("(i) detection below floor")
            if false_alarm is not None and false_alarm > MAX_FALSE_ALARM:
                fired.append("(ii) false alarm above 0.10")
        table[p] = {
            "role": "main" if p in MAIN_PROBES else "minor", "floor": floor,
            "injected": len(inj), "injected_unevaluated": unev_inj, "detection_rate": detect, "by_magnitude": by_mag,
            "clean": len(clean), "clean_unevaluated": unev_clean, "false_alarm_rate": false_alarm,
            "unevaluated_rate": unev_rate, "indeterminate": indeterminate, "fired": fired,
        }
    any_fired = any(t["fired"] for t in table.values())
    any_indet = any(t["indeterminate"] for t in table.values())
    return {"probes": table, "r3_i_ii": "fired" if any_fired else ("indeterminate" if any_indet else "not fired")}


def run_case(case_id: str) -> dict:
    from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation
    from tsumugin.autorietveld.search import run_recipe_search
    from tsumugin.prereg_eval.probe_run import run_probe
    from tsumugin.template.declarations import TemplateDeclarations

    manifest = json.loads((HERE / "manifests" / f"{case_id}.json").read_text(encoding="utf-8"))
    d = RESULTS / case_id
    rad, geo = ((Radiation.XRAY_LAB, Geometry.BRAGG_BRENTANO) if manifest["instrument"] == "lab_bb"
                else (Radiation.XRAY_SYNCHROTRON, Geometry.DEBYE_SCHERRER))
    hist = HistogramSpec(data_path=str(d / f"{case_id}.xye"), instrument_path=str(d / f"{case_id}.instprm"),
                         radiation=rad, geometry=geo, data_format="XYE")
    phases = [PhaseSpec(p["structure_path"], p["phase_name"], refine_cell=p["refine_cell"],
                        mixed_occupancy_groups=tuple(tuple(g) for g in p["mixed_occupancy_groups"]))
              for p in json.loads((d / "phases.json").read_text(encoding="utf-8"))]
    t0 = time.time()
    record: dict = {"case_id": case_id, "probe": manifest["probe"], "magnitude": manifest["magnitude"],
                    "outcomes": {}, "details": {}}
    try:
        search = run_recipe_search([hist], phases, names=("template",),
                                   template_declarations=TemplateDeclarations.from_dict({"target_phase": "MAIN"}),
                                   gpx_dir=str(RESULTS / "gpx" / case_id))
        sel = search.selected
        gpx = getattr(getattr(sel, "result", None), "gpx_path", "") if sel else ""
        record["template_rwp"] = getattr(getattr(sel, "result", None), "final_rwp", None) if sel else None
        if not gpx:
            raise RuntimeError("template failed: " + "; ".join(search.warnings)[:200])
    except Exception as exc:  # noqa: BLE001 — テンプレートの失敗はプローブの unevaluated
        record["template_error"] = f"{type(exc).__name__}: {exc}"[:300]
        for p in probes_for(manifest):
            record["outcomes"][p] = "unevaluated(template failed)"
        record["seconds"] = round(time.time() - t0, 1)
        return record
    # v1.7: 土台の fit の収束を先に確かめる (全アーム共通の事後検査)。未収束の土台にプローブを当てない
    try:
        from tsumugin.autorietveld.engine import posthoc_shift_esd
        from tsumugin.prereg_eval.adapter import posthoc_converged

        shift = posthoc_shift_esd(gpx, cycles=1)
        record["base_posthoc_shift_esd"] = shift
        base_ok = posthoc_converged(shift) is True
    except Exception as exc:  # noqa: BLE001 — 事後検査が回らない = 未収束扱い
        record["base_posthoc_error"] = f"{type(exc).__name__}: {exc}"[:200]
        base_ok = False
    for p in probes_for(manifest):
        why = applicability(p, manifest["instrument"])
        if why:
            record["outcomes"][p] = f"not_applicable({why})"
            continue
        if not base_ok:
            record["outcomes"][p] = "unevaluated(base fit not converged)"
            continue
        out = run_probe(gpx, p, phase=probe_phase(p))
        record["outcomes"][p] = out.outcome
        record["details"][p] = {"k": out.k, "statistic": out.statistic, "power": out.power, "lam": out.lam}
    record["seconds"] = round(time.time() - t0, 1)
    return record


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--summarize", action="store_true")
    args = ap.parse_args()
    runs = RESULTS / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    if args.summarize:
        records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(runs.glob("seval*.json"))]
        print(json.dumps({"n_cases": len(records), **summarize(records)}, indent=1, ensure_ascii=False))
        return 0
    for mf in sorted((HERE / "manifests").glob("seval*.json")):
        case_id = mf.stem
        if args.only and case_id != args.only:
            continue
        if (runs / f"{case_id}.json").exists():
            continue  # 再開できるように (同じ事例を 2 回数えない)
        rec = run_case(case_id)
        (runs / f"{case_id}.json").write_text(json.dumps(rec, indent=1, ensure_ascii=False, default=str),
                                              encoding="utf-8")
        print(case_id, rec["probe"], rec["magnitude"], rec["outcomes"], rec.get("seconds"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
