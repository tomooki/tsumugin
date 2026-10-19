"""P2 (P0 v1.7, 探索的) の事例を組む: `H-pub` 30 件 + 準 hold-out 5 件。

- `H-pub`: 抽出した事例 (私的 ledger の最新の ``extract``) の RRUFF の測定パターンを、スナップショットから取り出して
  **ヘッダを丸ごと除いて** 2 列 (+ esd = √I) の XYE にする (P0 §3.2.1-5)。出発構造・参照構造は COD の CIF (候補を作ったときの
  キャッシュ)。装置は全事例に共通の汎用の実験室 Bragg–Brentano Cu Kα1/Kα2 (`hpub_generic_lab.instprm`, §3.2.1-7)。
- 準 hold-out: `fit-then-judge-quasi/case_table.json` のファイル・宣言・参照 (T1・T4-11BM)。
- 出力は**私的な場所** (RRUFF は再配布しない — U14)。標準出力は件数だけ (値は表示しない)。

    python prepare_p2.py --holdout <tsumugin-holdout-data> --testdata <docs/benchmark/testdata> --out <私的な p2 ディレクトリ>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]

#: 準 hold-out の対象相 (テンプレートの宣言)。事例表の相の並びの先頭 = 主相として事前に固定 (データを見て選ばない)
QUASI_TARGET = {"T1": "FAP", "T3-xray": "PbSO4", "T4-11BM": "NAC", "CaTeO3-030": "alpha", "CaTeO3-180": "alpha"}


def raw_to_xye(text: str) -> np.ndarray:
    """RRUFF の RAW (``##`` のヘッダ + ``2θ, I`` の行) → (2θ, I, √I)。ヘッダは読まない (セルの記載をアームに渡さない)。"""
    rows = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = [p for p in s.replace(",", " ").split() if p]
        if len(parts) < 2:
            continue
        try:
            x, y = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        rows.append((x, y))
    a = np.array(sorted(rows), dtype=float)
    if a.size == 0:
        raise ValueError("no data rows")
    return np.column_stack([a[:, 0], a[:, 1], np.sqrt(np.maximum(a[:, 1], 1.0))])


def case_key(salt: str, rruff_id: str) -> str:
    from tsumugin.prereg_eval.hpub import salted_hash

    return "h-" + salted_hash(salt, rruff_id)[:12]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--holdout", required=True)
    ap.add_argument("--testdata", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    h, td, out = Path(args.holdout), Path(args.testdata), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    from tsumugin.prereg_eval.hpub import decode_raw

    ledger = [json.loads(line) for line in (h / "hpub_ledger.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    ex = [r for r in ledger if r.get("stage") == "extract"][-1]
    cands = json.loads((h / "hpub_candidates_private.json").read_text(encoding="utf-8"))
    by_id = {c["rruff_id"]: c for c in cands["ref"] + cands["noref"]}
    salt = (h / "hpub_salt.txt").read_text(encoding="utf-8").strip()
    instprm = REPO / "docs" / "benchmark" / "fit-then-judge-hpub" / "hpub_generic_lab.instprm"
    counts = {"hpub_ref": 0, "hpub_noref": 0, "quasi": 0}
    # 抽出 manifest (public) に記録したファイルの sha256 と照合する (抽出したものと違うファイルで回さない)
    extraction = json.loads((REPO / "docs" / "benchmark" / "fit-then-judge-hpub" / "extraction_manifest.json")
                            .read_text(encoding="utf-8"))
    recorded = {a["salted_id"]: a["file_sha256"] for g in ("ref", "noref") for a in extraction[g]["adopted"]}

    with zipfile.ZipFile(h / "snapshot-2026-10-13" / "rruff_dl" / "XY_RAW.zip") as z:
        for group in ("ref", "noref"):
            for rid in ex[group]["adopted"]:
                cand = by_id[rid]
                key = case_key(salt, rid)
                d = out / "cases" / key
                d.mkdir(parents=True, exist_ok=True)
                raw = z.read(ex["files"][rid])
                from tsumugin.prereg_eval.hpub import salted_hash

                if recorded.get(salted_hash(salt, rid)) != hashlib.sha256(raw).hexdigest():
                    raise SystemExit("抽出 manifest の sha256 と一致しないファイル — 抽出したものと違う")
                xye = raw_to_xye(decode_raw(raw))
                np.savetxt(d / "data.xye", xye, fmt="%.6f")
                spec = {
                    "case": key, "set": f"H-pub-{group}", "data": str(d / "data.xye"), "data_format": "XYE",
                    "data_file_sha256": hashlib.sha256(raw).hexdigest(),
                    "instrument": str(instprm), "radiation": "xray_lab", "geometry": "bragg_brentano",
                    "phases": [{"name": "MAIN", "start": str(h / "cod_cifs" / f"{cand['start']}.cif")}],
                    "target": "MAIN",
                    "reference": str(h / "cod_cifs" / f"{cand['reference']}.cif") if group == "ref" else None,
                    "lattice_scope": "relative", "occupancy_in_comparison": False,
                }
                (d / "case.json").write_text(json.dumps(spec, indent=1), encoding="utf-8")
                counts[f"hpub_{group}"] += 1

    table = json.loads((REPO / "docs" / "benchmark" / "fit-then-judge-quasi" / "case_table.json").read_text(encoding="utf-8"))
    for case, row in table.items():
        d = out / "cases" / f"q-{case}"
        d.mkdir(parents=True, exist_ok=True)
        data = td / row["data"]["path"]
        fmt = {".xra": "GSAS", ".fxye": "FXYE"}.get(data.suffix.lower())
        if data.suffix.lower() == ".xrdml":
            from tsumugin.reference.io import load_pattern

            pat = load_pattern(str(data), "XRDML")
            x, y = np.asarray(pat[0], float), np.asarray(pat[1], float)
            np.savetxt(d / "data.xye", np.column_stack([x, y, np.sqrt(np.maximum(y, 1.0))]), fmt="%.6f")
            data, fmt = d / "data.xye", "XYE"
        ref = None
        for ph in row["phases"].values():
            cod = ph["reference"].get("cod_id")
            if cod:
                ref = str(h / "u10_refs" / f"{cod}.cif")
        spec = {
            "case": f"q-{case}", "set": "quasi", "data": str(data), "data_format": fmt,
            "instrument": str(td / row["instrument"]["path"]), "radiation": row["declaration"]["radiation"],
            "geometry": row["declaration"]["geometry"],
            "phases": [{"name": n, "start": str(td / p["start"]["path"])} for n, p in row["phases"].items()],
            "target": QUASI_TARGET[case], "reference": ref, "reference_phase": next(
                (n for n, p in row["phases"].items() if p["reference"].get("cod_id")), None),
            "lattice_scope": "relative", "occupancy_in_comparison": True,
        }
        (d / "case.json").write_text(json.dumps(spec, indent=1), encoding="utf-8")
        counts["quasi"] += 1
    print(json.dumps(counts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
