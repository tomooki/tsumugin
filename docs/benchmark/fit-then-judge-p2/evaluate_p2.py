"""P2 (P0 v1.7, **探索的・in-sample**) の集計: 事例ごとの W_i → 通過基準・3 値の結論、反証条件 R1-1〜R1-4・R3、1A の指標。

入力は `run_p2.py` の結果 (私的) と、v1.7 の S-eval の結果 (R3 (i)(ii))。出力 (public) は事例を salt 付きの ID でだけ示した集計。

    python evaluate_p2.py --p2 <私的な p2 ディレクトリ> --seval-runs <S-eval の results/runs> --out <p2_result.json>
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import numpy as np

PERMUTATIONS = ("swap_T1_T2", "swap_T5_T6", "T8_before_T5", "T7_before_T6")
STRUCTURE_CLASSES = ("cell", "coord", "occupancy")
MAIN_PROBES = ("zero_fixed", "uiso_grouping")
MINOR_PROBES = ("minor_cell_frozen", "minor_coords_frozen", "minor_uiso_frozen")
ONEA_ARMS = ("B-AB", "B-single", "T-AB")


# --- 結果 → 評価の型 (純関数) -------------------------------------------------------------------


def arm_outcome(d: Mapping | None):
    from tsumugin.prereg_eval.case import ArmOutcome
    from tsumugin.prereg_eval.structure import FitValue

    if d is None:
        return ArmOutcome(failed=True, failure_reason="arm not run")
    vals = tuple(FitValue(v["kind"], v["key"], tuple(v["value"]) if isinstance(v["value"], list) else v["value"],
                          tuple(v["sigma"]) if isinstance(v["sigma"], list) else v["sigma"], bool(v["refined"]))
                 for v in d.get("values", ()))
    return ArmOutcome(failed=bool(d["failed"]), chi2=d.get("chi2"), obs_hash=d.get("obs_hash"), values=vals,
                      fail_count=d.get("fail_count"), short_bonds=d.get("short_bonds"),
                      failure_reason=d.get("failure_reason") or "")


def claims_of(rec: Mapping, arm: str) -> dict:
    from tsumugin.claims.model import Claim

    raw = (rec.get("claims") or {}).get(arm) or {}
    return {k: Claim.from_dict(v) for k, v in raw.items()}


def split_row(rec: Mapping):
    """R1-4 の 1 事例 (P0 §7.1 の注): 構造クラスで開始点が割れた、**または そのアームでそのクラスを凍結していた**。

    「凍結していた」の解釈 (v1.7 で明記): そのクラスを**もう一方のアームは精密化したのに、このアームは精密化しなかった**こと。
    両アームとも精密化しなかったクラス (例: 自由座標の無い構造の座標) は、どちらの傍証にもならず差も生まないので数えない。
    """
    from tsumugin.prereg_eval.falsify import SplitRow

    ms_t, ms_b = (rec.get("multistart") or {}).get("T-AB"), (rec.get("multistart") or {}).get("B-AB")

    def perturbed(ms) -> bool:  # noqa: ANN001
        return bool(ms) and ms["perturbation_applied"] and not ms["perturbation_had_no_effect"]

    ct, cb = claims_of(rec, "T-AB"), claims_of(rec, "B-AB")

    def refined_classes(cl) -> set[str]:  # noqa: ANN001
        return {c.param_class for c in cl.values() if c.param_class in STRUCTURE_CLASSES and "refined" in c.provenance}

    def split(cl, other) -> bool:  # noqa: ANN001
        dep = any(c.param_class in STRUCTURE_CLASSES and c.determinacy.value == "initial_value_dependent"
                  for c in cl.values())
        frozen = bool(refined_classes(other) - refined_classes(cl))
        return dep or frozen

    return SplitRow(both_perturbed=perturbed(ms_t) and perturbed(ms_b), t_split=split(ct, cb), b_split=split(cb, ct))


def case_input(rec: Mapping, reference, lattice):  # noqa: ANN001
    from tsumugin.prereg_eval.case import CaseInput

    arms = {name: arm_outcome(d) for name, d in (rec.get("arms") or {}).items()}
    return CaseInput(rec["case"], reference, lattice, arms)


# --- 参照構造 (P0 §1.3) -----------------------------------------------------------------------------


def reference_for(spec: Mapping):
    """(参照値, 格子) — 参照の無い事例は (None, None)。出発構造の対象相のラベルへ写す (`prereg_eval.mapping`)。"""
    if not spec.get("reference"):
        return None, None
    from tsumugin.autorietveld.cif_normalize import read_structure_cif
    from tsumugin.prereg_eval.defects import lattice_matrix
    from tsumugin.prereg_eval.hpub import atom_site_rows
    from tsumugin.prereg_eval.mapping import esd_of, map_atoms, reference_values

    phase = spec.get("reference_phase") or spec["target"]
    start_path = next(p["start"] for p in spec["phases"] if p["name"] == phase)
    start, ref = read_structure_cif(start_path), read_structure_cif(spec["reference"])
    mapping = map_atoms(start, ref)
    rows = {r["_atom_site_label"]: r for r in atom_site_rows(Path(spec["reference"]).read_text(encoding="utf-8",
                                                                                                  errors="replace"))}
    esd = {lab: tuple(esd_of(row.get(f"_atom_site_fract_{a}", "")) for a in "xyz") for lab, row in rows.items()}
    vals = tuple(reference_values(start, ref, mapping, esd, phase=phase))
    return (vals if vals else None), lattice_matrix(start)


# --- 集計 ------------------------------------------------------------------------------------------


def judgments(cases: Sequence, *, template: str, comparator: str, template_fit: str):
    from tsumugin.prereg_eval.case import judge

    return [judge(c, template=template, comparator=comparator, template_fit=template_fit) for c in cases]


def probe_rows_seval(seval_records: Sequence[Mapping]):
    from tsumugin.prereg_eval.falsify import ProbeRow

    rows = []
    for r in seval_records:
        for p, o in (r.get("outcomes") or {}).items():
            if o.startswith("not_applicable"):
                continue  # v1.7: 当てられないプローブは分母に入れない
            role = "main" if p in MAIN_PROBES else "minor"
            injected = r["probe"] == p if r["probe"] != "clean" else False
            power = ((r.get("details") or {}).get(p) or {}).get("power")
            rows.append(ProbeRow(p, role, injected, o, power))
    return rows


def holdout_power(records: Sequence[Mapping]) -> list[float]:
    out = []
    for r in records:
        for p in MAIN_PROBES:
            d = (r.get("probes") or {}).get(p) or {}
            if d.get("outcome", "").startswith(("not_applicable", "unevaluated")) or d.get("power") is None:
                continue
            out.append(float(d["power"]))
    return out


def falsifications(h_cases, all_cases, h_recs, all_recs, seval_records) -> dict:  # noqa: ANN001
    from tsumugin.prereg_eval import falsify as F

    def r11(cs):  # noqa: ANN001
        return F.r1_1(judgments(cs, template="T-single", comparator="B-single", template_fit="T-single/bkg"),
                      judgments(cs, template="T-AB", comparator="B-AB", template_fit="T-AB/bkg"))

    def r12(cs):  # noqa: ANN001
        return F.r1_2(judgments(cs, template="X-transplant", comparator="T-single", template_fit="X-transplant"))

    def r13(cs):  # noqa: ANN001
        per = {j: [F.exceeds_equivalence(c, f"T-perm:{j}", "T-single") if not c.arms[f"T-perm:{j}"].failed else None
                   for c in cs if f"T-perm:{j}" in c.arms] for j in PERMUTATIONS}
        return F.r1_3(per)

    def r14(rs):  # noqa: ANN001
        return F.r1_4([split_row(r) for r in rs])

    rows = probe_rows_seval(seval_records)
    out = {}
    for name, fh, fa in (("R1-1", r11(h_cases), r11(all_cases)), ("R1-2", r12(h_cases), r12(all_cases)),
                         ("R1-3", r13(h_cases), r13(all_cases)), ("R1-4", r14(h_recs), r14(all_recs)),
                         ("R3", F.r3(rows, holdout_power=holdout_power(h_recs)),
                          F.r3(rows, holdout_power=holdout_power(all_recs)))):
        both = F.either(fh, fa)
        out[name] = {"state": both.state, "holdout": f"{fh.state}: {fh.detail}", "combined": f"{fa.state}: {fa.detail}"}
    return out


def onea(recs: Sequence[Mapping], refs: Mapping[str, tuple]) -> dict:
    from tsumugin.prereg_eval.onea import assess_1a
    from tsumugin.prereg_eval.values import outlier_map, value_states

    result = {}
    for arm in ONEA_ARMS:
        per_case = []
        for r in recs:
            cl = claims_of(r, arm)
            a = (r.get("arms") or {}).get(arm)
            if not cl or a is None:
                continue
            ref, lat = refs.get(r["case"], (None, None))
            outliers = {}
            if ref is not None and not a["failed"]:
                outliers = outlier_map(ref, arm_outcome(a).values, lattice=np.asarray(lat, dtype=float))
            per_case.append(value_states(cl, main=a.get("main_phase"), outliers=outliers))
        res = assess_1a(per_case)
        result[arm] = json.loads(json.dumps(res, default=lambda o: getattr(o, "__dict__", str(o))))
    return result


def main() -> int:
    from tsumugin.prereg_eval.criteria import compare, conclude

    ap = argparse.ArgumentParser()
    ap.add_argument("--p2", required=True)
    ap.add_argument("--seval-runs", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    p2 = Path(args.p2)
    specs = {json.loads(p.read_text(encoding="utf-8"))["case"]: json.loads(p.read_text(encoding="utf-8"))
             for p in (p2 / "cases").glob("*/case.json")}
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((p2 / "runs").glob("*.json"))]
    refs = {r["case"]: reference_for(specs[r["case"]]) for r in recs}
    cases = {r["case"]: case_input(r, *refs[r["case"]]) for r in recs}
    h = [r for r in recs if r["set"].startswith("H-pub")]
    h_cases = [cases[r["case"]] for r in h]
    all_cases = [cases[r["case"]] for r in recs]
    single = compare(judgments(h_cases, template="T-single", comparator="B-single", template_fit="T-single/bkg"))
    ab = compare(judgments(h_cases, template="T-AB", comparator="B-AB", template_fit="T-AB/bkg"))
    seval = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(Path(args.seval_runs).glob("seval*.json"))]
    fals = falsifications(h_cases, all_cases, h, recs, seval)
    fired = [k for k, v in fals.items() if v["state"] == "fired"]
    indet = [k for k, v in fals.items() if v["state"] == "indeterminate"]
    conclusion = conclude(single, ab, fired=fired, indeterminate=indet)
    per_case = {
        r["case"]: {
            "set": r["set"],
            "single": json.loads(json.dumps(judgments([cases[r["case"]]], template="T-single", comparator="B-single",
                                                      template_fit="T-single/bkg")[0], default=lambda o: o.__dict__)),
            "ab": json.loads(json.dumps(judgments([cases[r["case"]]], template="T-AB", comparator="B-AB",
                                                  template_fit="T-AB/bkg")[0], default=lambda o: o.__dict__)),
        } for r in recs
    }
    out = {
        "label": "P0 v1.7 — exploratory (in-sample). H-priv absent: pass/fail computed on H-pub only.",
        "n_cases": {"H-pub": len(h), "quasi": len(recs) - len(h)},
        "comparisons": {"single": json.loads(json.dumps(single, default=lambda o: o.__dict__)),
                        "ab": json.loads(json.dumps(ab, default=lambda o: o.__dict__))},
        "falsifications": fals,
        "conclusion_1B": json.loads(json.dumps(conclusion, default=lambda o: o.__dict__)),
        # 1A は H 単独と H ∪ 準 hold-out の両方 (§2.2 — R1A-2 は参照のある値が 30 以上要る)
        "onea": {"holdout": onea(h, refs), "combined": onea(recs, refs)},
        "per_case": per_case,
    }
    Path(args.out).write_text(json.dumps(out, indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    print(json.dumps({"conclusion_1B": out["conclusion_1B"], "falsifications": {k: v["state"] for k, v in fals.items()}},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
