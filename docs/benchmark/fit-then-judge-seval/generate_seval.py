"""合成 `S-eval` を生成する (fit-then-judge P0 §6.3・§7 R3)。計画: `docs/tasks/fit-then-judge/s-eval.md` (生成前に固定)。

    uv run python docs/benchmark/fit-then-judge-seval/generate_seval.py --extraction <extraction_manifest.json>
        --snapshot <dir> --private-candidates <json> [--out results] [--cache results/cod_cache]

- 種は H-pub と同じ drand round の値から ``int(sha256("<r>:s-eval")[:8], 16)`` (凍結した規則)。
- 母集団は COD のスナップショット (`cod_all.csv`) をメタデータで絞ったもの。引きの順に CIF を取得して検査し、通ったものを採る。
- 全事例 2 相 (主相 = テンプレートの対象相、副相 1–10 wt% は格子凍結)。注入事例は 5 種のプローブ × 20 (1×Δ 10 + 3×Δ 10)、
  無注入は共通の 20。manifest (期待する結果を含む) を**パターンの前に**組み、パターンの sha256 を足して追跡する。
- 凍結した部品 (`prereg_eval` の生成・判定) は呼ぶだけ。このスクリプトは凍結の部品の外。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np

HERE = Path(__file__).resolve().parent

#: 凍結した効果量 (`prereg_eval.probes` と同じ値。ここで変えない — 照合はテストで)
DELTA = {"zero_fixed": 0.01, "minor_cell_frozen": 0.005, "minor_coords_frozen": 0.02,
         "minor_uiso_frozen": 0.002, "uiso_grouping": 0.002}
PROBE_IDS = tuple(DELTA)
N_INJECTED = 20
N_CLEAN = 20
MAGNITUDES = (1.0, 3.0)
MIN_TYPE = 10  # 極性・結合した特殊位置・混合占有の主相の最少件数 (§6.1 の型)
MISMATCH_FRACTION = 0.6
MAX_ASYM_ATOMS = 10
MAX_VOLUME = 800.0
_MIRROR = "https://qiserver.ugr.es/cod/{id}.cif"
#: 混合占有を合成する同族の組 (S-dev の Mg↔Fe と同じ考え方)
MIX_PARTNERS = {"Mg": "Fe", "Ca": "Sr", "Al": "Ga", "Na": "K", "Zn": "Co", "Ti": "Zr", "Ba": "Sr", "Li": "Na",
                "Fe": "Mg", "Sr": "Ca", "K": "Na", "Co": "Zn"}
MIX_FRACTION = 0.15
#: 極性の点群に当たる空間群番号 (1, 2, m, mm2, 4, 4mm, 3, 3m, 6, 6mm)
POLAR_SG = set(range(1, 2)) | set(range(3, 10)) | set(range(25, 47)) | set(range(75, 81)) | set(range(99, 111)) \
    | set(range(143, 147)) | set(range(156, 162)) | set(range(168, 174)) | set(range(183, 187))


# --- 種と母集団 (純関数) -------------------------------------------------------------------------


def seval_seed(randomness: str) -> int:
    from tsumugin.prereg_eval.hpub_draw import seed_from_round

    return seed_from_round(randomness, "s-eval")


def _num(v: str) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def population_reason(row: Mapping[str, str], excluded: Callable[[str], str | None]) -> str | None:
    """母集団に入れない理由 (メタデータだけ)。入れるなら None。"""
    formula = (row.get("formula") or "").strip().strip("-").strip()
    if not formula:
        return "no formula"
    els = set(formula.replace("(", " ").replace(")", " ").split())
    symbols = {"".join(ch for ch in tok if ch.isalpha()) for tok in els}
    if symbols & {"H", "D", "C"}:
        return "contains H/D/C"
    nel = _num(row.get("nel", ""))
    if nel is None or not 2 <= nel <= 4:
        return "element count"
    vol = _num(row.get("vol", ""))
    if vol is None or vol > MAX_VOLUME:
        return "volume"
    if not (row.get("sgNumber") or "").strip():
        return "no space group number"
    t = _num(row.get("celltemp", "")) or _num(row.get("diffrtemp", ""))
    if t is not None and not 280.0 <= t <= 310.0:
        return "temperature"
    if (row.get("cellpressure") or row.get("diffrpressure") or "").strip():
        return "pressure"
    return excluded(formula)


def read_population(csv_path: Path, excluded: Callable[[str], str | None]) -> tuple[list[dict], dict[str, int]]:
    """(母集団の行 (COD のファイル番号の昇順), 除外理由ごとの件数)。"""
    text = csv_path.read_text(encoding="utf-8", errors="replace")
    body = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
    rows, counts = [], {}
    for row in csv.DictReader(io.StringIO(body)):
        why = population_reason(row, excluded)
        if why is None:
            rows.append(row)
        else:
            key = why.split(" (")[0]
            counts[key] = counts.get(key, 0) + 1
    rows.sort(key=lambda r: int(r["file"]))
    return rows, counts


# --- 構造の操作 (純関数) ---------------------------------------------------------------------------


def _element(sym: str) -> str:
    s = "".join(ch for ch in sym if ch.isalpha())
    return s[:2] if len(s) >= 2 and s[1].islower() else s[:1]


def independent_cell_factors(s, m: float, rng: np.random.Generator) -> tuple[float, float, float]:
    """独立な格子定数ごとに (1 ± m·Δ_cell)。等しい軸は同じ因子 (立方晶 1 つ・正方/六方 2 つ・他 3 つ)。"""
    d = m * DELTA["minor_cell_frozen"]
    a, b, c = s.a, s.b, s.c
    fa = 1.0 + float(rng.choice([-1.0, 1.0])) * d
    fb = fa if math.isclose(a, b, rel_tol=1e-6) else 1.0 + float(rng.choice([-1.0, 1.0])) * d
    if math.isclose(a, c, rel_tol=1e-6):
        fc = fa
    elif math.isclose(b, c, rel_tol=1e-6):
        fc = fb
    else:
        fc = 1.0 + float(rng.choice([-1.0, 1.0])) * d
    return fa, fb, fc


def displace_free(s, distance_ang: float, rng: np.random.Generator):
    """全原子を、対称の自由な部分空間の中で ``distance_ang`` Å ずつ動かす (向きは乱数)。動けない原子はそのまま。"""
    from tsumugin.prereg_eval.defects import lattice_matrix
    from tsumugin.site_symmetry import _site_symmetry_images

    lat = lattice_matrix(s)  # 行 = a, b, c (Å)
    inv = np.linalg.inv(lat)
    atoms = []
    for a in s.atoms:
        x0 = np.array([a.x, a.y, a.z])
        # サイト対称群の射影子 P = 平均 R (元の位置で決める — 動かした点で決めると特殊位置の拘束を失う)
        rots = [r for r, _img in _site_symmetry_images(tuple(s.symops), x0, 1e-4)]
        proj = np.mean(rots, axis=0) if rots else np.eye(3)
        v = rng.normal(size=3)
        step = proj @ ((v / np.linalg.norm(v)) @ inv)  # 分率の変位を自由な部分空間へ
        length = float(np.linalg.norm(step @ lat))
        if length < 1e-9:
            atoms.append(a)
            continue
        new = x0 + step * (distance_ang / length)
        atoms.append(replace(a, x=float(new[0]), y=float(new[1]), z=float(new[2])))
    return replace(s, atoms=tuple(atoms))


#: 注入後の Uiso の下限。これに当たる向きなら符号を反転する (v1.7 — v1.6 は下限で切り詰め、名目より小さく入った)
UISO_FLOOR = 0.001


def unclamped_shift(uiso: float, shift: float) -> float:
    """``uiso + shift`` が下限 (``UISO_FLOOR``) を割るなら符号を反転した shift (大きさは名目どおり)。"""
    return -shift if uiso + shift <= UISO_FLOOR else shift


def shift_uiso_by_element(s, delta: float, rng: np.random.Generator):
    """元素ごとに Uiso を ±delta (符号は元素ごとに乱数)。その元素のどれかの原子が下限に当たる向きなら符号を反転する。"""
    elements = sorted({_element(a.type_symbol) for a in s.atoms})
    signs = {el: float(rng.choice([-1.0, 1.0])) for el in elements}
    for el in elements:
        low = min(a.uiso for a in s.atoms if _element(a.type_symbol) == el)
        signs[el] = unclamped_shift(low, signs[el] * delta) / delta
    return replace(s, atoms=tuple(replace(a, uiso=a.uiso + signs[_element(a.type_symbol)] * delta) for a in s.atoms))


def mix_cation(s, label: str, fraction: float = MIX_FRACTION):
    """席 ``label`` に同族の元素を ``fraction`` 混ぜる (同じ位置・同じ Uiso)。(構造, 組) を返す。"""
    atoms, group = [], None
    for a in s.atoms:
        if a.label == label:
            partner = MIX_PARTNERS[_element(a.type_symbol)]
            new_label = partner + "m" + label
            atoms.append(replace(a, occ=a.occ * (1.0 - fraction)))
            atoms.append(replace(a, label=new_label, type_symbol=partner, occ=a.occ * fraction))
            group = (label, new_label)
        else:
            atoms.append(a)
    return replace(s, atoms=tuple(atoms)), group


def mixable_label(s) -> str | None:
    for a in s.atoms:
        if _element(a.type_symbol) in MIX_PARTNERS and a.occ > 0.999:
            return a.label
    return None


# --- 事例の割り当て (純関数) -------------------------------------------------------------------------


def plan_cases(pool: Sequence[dict], rng: np.random.Generator) -> tuple[list[dict], dict]:
    """主相・副相・種類・大きさ・装置を割り当てる。``pool`` の要素は {id, polar, tied, mixable, uiso_ok}。

    - 主相は ``pool`` の先頭から 120 件。極性・結合した特殊位置がそれぞれ MIN_TYPE に届かなければ、120 件より後ろの
      該当する構造で、型に当たらない主相を後ろから入れ替える。
    - 混合占有は主相のうち合成できる最初の MIN_TYPE 件。
    - ``uiso_grouping`` の注入と無注入は Uiso の組を作れる主相から (無注入でも 5 種を全部当てるため)。
    - 副相は ``pool`` から乱数で (主相と同じ構造を除く)。
    """
    n = N_CLEAN + N_INJECTED * len(PROBE_IDS)
    mains = list(pool[:n])
    rest = list(pool[n:])
    notes: dict = {}
    for key, other in (("polar", "tied"), ("tied", "polar")):
        extra = [p for p in rest if p[key]]
        i = len(mains) - 1
        while sum(1 for p in mains if p[key]) < MIN_TYPE and extra and i >= 0:
            # 入れ替えてよい主相: この型でなく、もう一方の型を下限より多く持っている (下限を割らない) もの
            if not mains[i][key] and (not mains[i][other] or sum(1 for p in mains if p[other]) > MIN_TYPE):
                new = extra.pop(0)
                rest = [p for p in rest if p is not new]
                mains[i] = new
            i -= 1
    notes["polar_mains"] = sum(1 for p in mains if p["polar"])
    notes["tied_mains"] = sum(1 for p in mains if p["tied"])
    mixed = [p["id"] for p in mains if p["mixable"]][:MIN_TYPE]
    notes["mixed_mains"] = len(mixed)

    order = list(rng.permutation(len(mains)))
    uiso_first = [i for i in order if mains[i]["uiso_ok"]] + [i for i in order if not mains[i]["uiso_ok"]]
    kinds: list[tuple[str, float | None]] = [("clean", None)] * N_CLEAN + [("uiso_grouping", m) for m in
                                                                            MAGNITUDES for _ in range(N_INJECTED // 2)]
    others = [(p, m) for p in PROBE_IDS if p != "uiso_grouping" for m in MAGNITUDES for _ in range(N_INJECTED // 2)]
    others = [others[i] for i in rng.permutation(len(others))]
    assignment = {}
    for idx, kind in zip(uiso_first[: len(kinds)], kinds):
        assignment[idx] = kind
    for idx, kind in zip([i for i in order if i not in assignment], others):
        assignment[idx] = kind
    notes["uiso_ok_for_grouping_and_clean"] = sum(1 for i in uiso_first[: len(kinds)] if mains[i]["uiso_ok"])

    cases = []
    ids = [p["id"] for p in pool]
    for k, i in enumerate(sorted(assignment)):
        probe, mag = assignment[i]
        main = mains[i]
        minor_choices = [x for x in ids if x != main["id"]]
        minor = minor_choices[int(rng.integers(len(minor_choices)))]
        instrument = "lab_bb" if rng.random() < 0.5 else "sync_ds"
        if probe == "zero_fixed":
            instrument = "lab_bb"  # v1.7: テンプレートがゼロ点を固定するのは BB だけ (DS ではプローブが当てられない)
        mismatch: tuple[str, ...] = ()
        if rng.random() < MISMATCH_FRACTION:
            options = ["asymmetry", "impurity_peak", "amorphous_hump"] + (["kalpha2_ratio"] if instrument == "lab_bb" else [])
            mismatch = (options[int(rng.integers(len(options)))],)
        cases.append({
            "case_id": f"seval{k + 1:03d}", "probe": probe, "magnitude": mag, "main": main["id"], "minor": minor,
            "minor_wt": float(rng.uniform(0.01, 0.10)), "instrument": instrument,
            "max_counts": float(rng.choice([1e4, 1e5])), "mismatches": list(mismatch),
            "mixed": main["id"] in mixed, "seed": int(rng.integers(2**31 - 1)),
        })
    return cases, notes


# --- GSAS と取得 (実行時) -------------------------------------------------------------------------


def fetch_cif(cod_id: str, cache: Path) -> Path:
    path = cache / f"{cod_id}.cif"
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(_MIRROR.format(id=cod_id), timeout=60) as r:  # noqa: S310 — 固定の COD ミラー
            path.write_bytes(r.read())
    return path


def _snap(s):
    from tsumugin.topas.symmetry import snap_to_special_position

    return replace(s, atoms=tuple(
        replace(a, **dict(zip("xyz", snap_to_special_position(s.symops, (a.x, a.y, a.z))))) for a in s.atoms))


def missing_form_factors(symbols: Sequence[str], lookup: Callable[[str], bool] | None = None) -> list[str]:
    """GSAS-II の X 線散乱因子表に無い型記号 (CIF の読み込みと同じ ``FixValence`` で正規化してから引く)。

    計画 (s-eval.md) の「全原子が GSAS の散乱因子表にある」の検査。これが無かったため ``Pt+3`` (GSAS は Pt+2/Pt+4 だけ)
    を採り、シミュレーションが全点 0 になって止まった (2026-10-19)。
    """
    if lookup is None:
        from GSASII import GSASIIElem as E

        def lookup(sym: str) -> bool:
            return bool(E.GetFFtable([E.FixValence(sym)]))

    return sorted({sym for sym in symbols if not lookup(sym)})


#: 真値の Uiso の許す範囲 (Å²)。0 (異方性しか無い CIF の読み残し) では Uiso の注入が下限 0.001 で潰れる
UISO_RANGE = (0.001, 0.1)


def uiso_out_of_range(values: Sequence[float]) -> bool:
    lo, hi = UISO_RANGE
    return any(not (lo < float(u) < hi) for u in values)


def gsas_can_read(cif_path: Path) -> bool:
    """GSAS-II の CIF の読み込みが通るか (非標準のセッティング記号などで読めない CIF を採らない)。"""
    import tempfile

    from GSASII import GSASIIscriptable as G2sc

    with tempfile.TemporaryDirectory(prefix="tsumugin-seval-read-") as tmp:
        try:
            gpx = G2sc.G2Project(newgpx=str(Path(tmp) / "probe.gpx"))
            gpx.add_phase(str(cif_path), phasename="P", fmthint="CIF")
        except Exception:  # noqa: BLE001
            return False
    return True


def examine(cif: Path, sg_number: int) -> tuple[object | None, dict | str]:
    """CIF を検査して (射影した構造, 型) か (None, 理由)。中身の値は表示しない。"""
    from tsumugin.autorietveld.cif_normalize import read_structure_cif, write_gsas_cif
    from tsumugin.claims.chemistry import crystal_chemistry
    from tsumugin.claims.model import Check
    from tsumugin.topas.symmetry import free_coord_axes
    from tsumugin.template.uiso import uiso_groups_from_cif

    try:
        s = read_structure_cif(cif)
    except Exception as exc:  # noqa: BLE001
        return None, f"unreadable: {type(exc).__name__}"
    if not s.symops:
        return None, "no symmetry operators"
    if not 1 <= len(s.atoms) <= MAX_ASYM_ATOMS:
        return None, "asymmetric unit size"
    if any(a.occ < 0.999 for a in s.atoms):
        return None, "partial occupancy"
    if missing_form_factors([a.type_symbol for a in s.atoms]):
        return None, "no X-ray form factor in GSAS"
    if uiso_out_of_range([a.uiso for a in s.atoms]):
        return None, "Uiso out of range"
    try:
        s = _snap(s)
    except Exception as exc:  # noqa: BLE001
        return None, f"cannot snap special positions: {type(exc).__name__}"
    free = [tuple(free_coord_axes(s.symops, (a.x, a.y, a.z))) for a in s.atoms]
    if not any(free):
        return None, "no free coordinate"
    tied = any(has_tied_axes(s.symops, (a.x, a.y, a.z)) for a in s.atoms)
    tmp = cif.with_suffix(".snap.cif")
    write_gsas_cif(s, tmp, phase_name="P")
    if not gsas_can_read(tmp):
        return None, "GSAS cannot read the CIF"
    fake = SimpleNamespace(
        refined_cells={"P": (s.a, s.b, s.c, s.alpha, s.beta, s.gamma)},
        atom_coords={"P": {a.label: (a.x, a.y, a.z) for a in s.atoms}},
        atom_occupancy={"P": {a.label: a.occ for a in s.atoms}},
    )
    chem = crystal_chemistry("P", str(tmp), fake)
    if any(chem.get(n, (None,))[0] == Check.FAIL for n in ("short_contact", "bvs_gii", "charge_neutrality")):
        return None, "crystal chemistry fail on the truth"
    groups = uiso_groups_from_cif(str(tmp))
    return s, {"polar": sg_number in POLAR_SG, "tied": tied, "mixable": mixable_label(s) is not None,
               "uiso_ok": bool(groups.groups)}


def has_tied_axes(symops, xyz) -> bool:  # noqa: ANN001
    """(x,x,x)・(x,2x,z) のように結束した軸があるか: 動ける軸 (3 − 固定軸) が独立に解放できる軸より多い。"""
    from tsumugin.site_symmetry import site_coord_axes

    free, fixed = site_coord_axes(tuple(symops), tuple(xyz))
    return (3 - len(fixed)) > len(free)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--extraction", required=True)
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--private-candidates", required=True)
    ap.add_argument("--out", default=str(HERE / "results"))
    ap.add_argument("--cache", default=str(HERE / "results" / "cod_cache"))
    ap.add_argument("--max-fetch", type=int, default=1500)
    ap.add_argument("--plan-only", action="store_true", help="構造の引きと割り当てまで (パターンを作らない)")
    args = ap.parse_args()
    raise SystemExit(run(args))


def run(args) -> int:  # noqa: ANN001
    sys.path.insert(0, str(HERE.parent / "fit-then-judge-hpub"))
    from candidates import DEV_COMPOUNDS  # noqa: PLC0415

    from tsumugin.prereg_eval.hpub import SNAPSHOT_SHA256
    from tsumugin.prereg_eval.synth import _same_composition, composition_fractions, excluded_reason

    extraction = json.loads(Path(args.extraction).read_text(encoding="utf-8"))
    seed = seval_seed(str(extraction["drand"]["randomness"]))
    snapshot = Path(args.snapshot)
    csv_path = snapshot / "cod_dl" / "cod_all.csv"
    digest = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    if digest != SNAPSHOT_SHA256["cod_dl/cod_all.csv"]:
        raise SystemExit("COD snapshot sha256 mismatch")

    # 除外する組成: 準 hold-out (excluded_reason)・S-dev と開発用 (DEV_COMPOUNDS)・抽出した H-pub (私的な候補から式を引く)
    by_file: dict[str, dict] = {}
    text = csv_path.read_text(encoding="utf-8", errors="replace")
    for row in csv.DictReader(io.StringIO("\n".join(ln for ln in text.splitlines() if not ln.startswith("#")))):
        by_file[row["file"]] = row
    cands = json.loads(Path(args.private_candidates).read_text(encoding="utf-8"))
    hpub_formulas = [by_file.get(str(c.get("start")), {}).get("formula", "") for c in cands["ref"] + cands["noref"]
                     if c.get("start")]
    extra = [composition_fractions(f) for f in list(DEV_COMPOUNDS) + hpub_formulas]
    extra = [c for c in extra if c]

    def excluded(formula: str) -> str | None:
        why = excluded_reason(formula)
        if why:
            return why
        comp = composition_fractions(formula)
        if comp and any(_same_composition(comp, e) for e in extra):
            return "S-dev/development/H-pub compound"
        return None

    population, pop_counts = read_population(csv_path, excluded)
    rng = np.random.default_rng(seed)
    order = [population[i] for i in rng.permutation(len(population))]

    cache, out = Path(args.cache), Path(args.out)
    need = N_CLEAN + N_INJECTED * len(PROBE_IDS)
    pool, rejected, structures = [], {}, {}
    fetched = 0
    for row in order:
        polar = sum(1 for p in pool if p["polar"])
        tied = sum(1 for p in pool if p["tied"])
        if len(pool) >= need + 20 and polar >= MIN_TYPE and tied >= MIN_TYPE:
            break
        if fetched >= args.max_fetch:
            break
        cod_id = row["file"]
        try:
            cif = fetch_cif(cod_id, cache)
        except Exception as exc:  # noqa: BLE001
            rejected[f"fetch failed: {type(exc).__name__}"] = rejected.get(f"fetch failed: {type(exc).__name__}", 0) + 1
            continue
        fetched += 1
        s, info = examine(cif, int(float(row["sgNumber"])))
        if s is None:
            key = str(info).split(":")[0]
            rejected[key] = rejected.get(key, 0) + 1
            continue
        structures[cod_id] = (s, cif, row)
        pool.append({"id": cod_id, **info})  # type: ignore[arg-type]

    cases, notes = plan_cases(pool, np.random.default_rng(seed + 1))
    plan = {"seed": seed, "drand_round": extraction["drand"]["round"], "population": len(population),
            "population_exclusions": pop_counts, "fetched": fetched, "accepted": len(pool), "rejected": rejected,
            "type_counts": notes, "n_cases": len(cases)}
    out.mkdir(parents=True, exist_ok=True)
    (HERE / "plan.json").write_text(json.dumps({**plan, "cases": cases, "pool": pool}, indent=1) + "\n",
                                    encoding="utf-8", newline="\n")
    print(json.dumps(plan))
    if args.plan_only:
        return 0
    return build_all(cases, structures, out)


def build_all(cases, structures, out: Path) -> int:  # noqa: ANN001
    """事例ごとに真値/出発の CIF・manifest・パターンを作る。"""
    from tsumugin.autorietveld.cif_normalize import write_gsas_cif
    from tsumugin.prereg_eval.defects import scale_cell
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern
    from tsumugin.template.uiso import uiso_groups_from_cif

    commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=HERE).stdout.strip()
    manifests = HERE / "manifests"
    manifests.mkdir(parents=True, exist_ok=True)
    for case in cases:
        rng = np.random.default_rng(case["seed"])
        d = out / case["case_id"]
        d.mkdir(parents=True, exist_ok=True)
        main_s, _, main_row = structures[case["main"]]
        minor_s, _, minor_row = structures[case["minor"]]
        main_truth, group = (mix_cation(main_s, mixable_label(main_s)) if case["mixed"] else (main_s, None))
        main_start, minor_truth, minor_start = main_truth, minor_s, minor_s
        zero_deg, injected = 0.0, {}
        mag, probe = case["magnitude"], case["probe"]
        if probe == "zero_fixed":
            zero_deg = float(rng.choice([-1.0, 1.0])) * mag * DELTA[probe]
            injected = {"zero_deg": zero_deg}
        elif probe == "minor_cell_frozen":
            f = independent_cell_factors(minor_s, mag, rng)
            minor_start = scale_cell(minor_s, f)
            injected = {"cell_factors": list(f)}
        elif probe == "minor_coords_frozen":
            minor_start = displace_free(minor_s, mag * DELTA[probe], rng)
            injected = {"displacement_ang": mag * DELTA[probe]}
        elif probe == "minor_uiso_frozen":
            minor_start = shift_uiso_by_element(minor_s, mag * DELTA[probe], rng)
            injected = {"uiso_shift": mag * DELTA[probe]}
        elif probe == "uiso_grouping":
            tmp = write_gsas_cif(main_truth, d / "main_for_groups.cif", phase_name="M")
            groups = uiso_groups_from_cif(str(tmp)).groups
            if not groups:
                raise RuntimeError(f"{case['case_id']}: uiso_grouping の主相に組が無い")
            g = groups[int(rng.integers(len(groups)))]
            target = g[int(rng.integers(len(g)))]
            base = next(a.uiso for a in main_truth.atoms if a.label == target)
            shift = unclamped_shift(base, float(rng.choice([-1.0, 1.0])) * mag * DELTA[probe])
            main_truth = replace(main_truth, atoms=tuple(
                replace(a, uiso=a.uiso + shift) if a.label == target else a for a in main_truth.atoms))
            injected = {"group": list(g), "target": target, "uiso_shift": shift}
        wt_main = 1.0 - case["minor_wt"]
        paths = {}
        for name, truth, start in (("MAIN", main_truth, main_start), ("MINOR", minor_truth, minor_start)):
            paths[name] = (str(write_gsas_cif(truth, d / f"truth_{name}.cif", phase_name=name)),
                           str(write_gsas_cif(start, d / f"start_{name}.cif", phase_name=name)))
        phases = [
            {"structure_path": paths["MAIN"][1], "phase_name": "MAIN", "refine_cell": True,
             "mixed_occupancy_groups": [list(group)] if group else []},
            {"structure_path": paths["MINOR"][1], "phase_name": "MINOR", "refine_cell": False,
             "mixed_occupancy_groups": []},
        ]
        manifest = {
            "case_id": case["case_id"], "case_set": "S-eval", "generator_commit": commit,
            "phases": [
                {"db": "COD", "entry_id": case["main"], "revision": main_row.get("svnrevision", ""),
                 "sha256": hashlib.sha256(Path(structures[case["main"]][1]).read_bytes()).hexdigest(),
                 "license": "CC0", "role": "main", "wt_fraction": wt_main, "mixed": group},
                {"db": "COD", "entry_id": case["minor"], "revision": minor_row.get("svnrevision", ""),
                 "sha256": hashlib.sha256(Path(structures[case["minor"]][1]).read_bytes()).hexdigest(),
                 "license": "CC0", "role": "minor", "wt_fraction": case["minor_wt"], "cell_frozen": True},
            ],
            "instrument": case["instrument"], "max_counts": case["max_counts"], "seed": case["seed"],
            "probe": probe, "magnitude": mag, "injected": injected, "mismatches": case["mismatches"],
            # 期待する結果 (パターンの前に記入): 注入 → そのプローブが refuted / 無注入 → 5 種とも refuted でない
            "expected": ({probe: "refuted"} if probe != "clean" else {p: "not refuted" for p in PROBE_IDS}),
        }
        sim = simulate_pattern(
            [SimPhase(paths["MAIN"][0], "MAIN", wt_main), SimPhase(paths["MINOR"][0], "MINOR", case["minor_wt"])],
            instrument=case["instrument"], out_dir=str(d), stem=case["case_id"], max_counts=case["max_counts"],
            seed=case["seed"], zero_deg=zero_deg, mismatches=case["mismatches"],
        )
        xye = np.column_stack([sim.x, sim.y, sim.esd])
        manifest["pattern_sha256"] = hashlib.sha256(np.ascontiguousarray(xye).tobytes()).hexdigest()
        (manifests / f"{case['case_id']}.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n",
                                                            encoding="utf-8", newline="\n")
        (d / "phases.json").write_text(json.dumps(phases, indent=1), encoding="utf-8")
        print(case["case_id"], probe, mag, manifest["pattern_sha256"][:12], flush=True)
    return 0


if __name__ == "__main__":
    main()
