"""新相の受理判定の比較: 相を足す前・後を実際に精密化し、残差と段の母数を保存する (README.md)。

判定そのものは ``judge.py`` が保存した残差から行う (判定の式を変えても精密化をやり直さない)。

    PYTHONPATH=src python docs/benchmark/phase-acceptance/fit_cases.py <out> [--family F ...] [--workers N] [--cucr2o4 DIR]

- synth: ZnO 主相 + FeS2 少数相 (0–20 wt%) の合成パターン (GSAS-II calc-only + Poisson)。候補 = 正しい FeS2 と
  誤った MgO。モデルの不一致 = なし / 非晶質のこぶ / 非対称。
- cateo3: 公開の CaTeO3 系列 (Jana2020 Cookbook 02.6) の 030 (alpha 単相) と 180 (alpha+delta)。候補 = 実測の delta と、
  偽相 CaO・Ca3TeO6・CaTe3O8 (後の 2 つは Materials Project; キーが無ければ飛ばす)。加えて 030 の実測の計数に
  delta の計算パターンを Poisson で足した少数相 (実データの合わせ残しの上で量だけを変える)。

ここまでの 2 つで判定の式を選んだ。次の 2 つは**式を固定した後に**回した検証用:

- synth2: ZnO + CaO (真)、別の装置 (実験室 Bragg–Brentano, Kα1+Kα2)・別の不一致 (Kα2 比 / 不純物ピーク)。候補 CaO・FeS2・MgO
- cucr2o4: 公開の CuCr2O4 + CuO 系列 (GSAS-II チュートリアル SeqTut, 11-BM) の 3 フレーム。``--cucr2o4`` に .fxye の
  置き場所を渡す。候補 = CuO (真) と偽相 MgO・CaO・Cr2O3・Cu2O・CrCuO2 (後の 3 つは Materials Project)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
M9 = REPO / "docs/benchmark/testdata/m9/cateo3"

CUBIC = """data_{name}
_cell_length_a {a}
_cell_length_b {a}
_cell_length_c {a}
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M '{sg}'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
{atoms}
"""
FES2 = CUBIC.format(name="pyrite", a=5.4166, sg="P a -3",
                    atoms="Fe1 Fe 0 0 0 1 0.004\nS1 S 0.3848 0.3848 0.3848 1 0.005")
MGO = CUBIC.format(name="MgO", a=4.2112, sg="F m -3 m", atoms="Mg1 Mg 0 0 0 1 0.004\nO1 O 0.5 0.5 0.5 1 0.005")
CAO = CUBIC.format(name="CaO", a=4.8105, sg="F m -3 m", atoms="Ca1 Ca 0 0 0 1 0.005\nO1 O 0.5 0.5 0.5 1 0.006")

SYNTH_WT = (0.0, 0.0025, 0.005, 0.01, 0.02, 0.05, 0.10, 0.20)
SYNTH_COUNTS = (1e3, 1e4, 1e5)
SYNTH_MISMATCH = ("", "amorphous_hump", "asymmetry")
SEEDS = (1, 2)
#: 030 に足す delta の量 (alpha の最大ピークに対する delta の最大ピークの高さ)
SPIKES = (0.005, 0.01, 0.02, 0.05)


def _zno() -> str:
    import importlib.util

    spec = importlib.util.spec_from_file_location("_zno", REPO / "tests/autorietveld/test_engine_polar_origin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._ZNO_CIF.format(oz=0.382)


def _dft_cell(path: Path) -> str:
    """実測 delta の格子を MP (DFT) の軸別の誤差 (+3.4 / +0.8 / +0.4 %) だけずらした CIF。原子はそのまま。"""
    import re

    text = path.read_text(encoding="utf-8")
    for axis, err in (("a", 1.034), ("b", 1.008), ("c", 1.004)):
        text, n = re.subn(rf"(_cell_length_{axis}\s+)([0-9.]+)\S*",
                          lambda m, e=err: f"{m.group(1)}{float(m.group(2)) * e:.5f}", text)
        if n != 1:
            raise ValueError(f"{path} の _cell_length_{axis} を書き換えられない")
    return text


def _save(out: Path, name: str, meta: dict, before, after, cand: str) -> str:
    """1 件を書く。``after`` が失敗していても行は残す。"""
    def last(res):
        return {
            "rwp": res.final_rwp, "gof": res.final_gof, "n_obs": res.n_obs,
            "n_params": res.stage_results[-1].n_params if res.stage_results else 0,
            "reverted": [s.label for s in res.stage_results if s.reverted],
            "valid": res.validity.passed,
        }
    row = {**meta, "case": name, "before": last(before), "after": last(after),
           "fraction": after.phase_fractions.get(cand), "wt": after.phase_weight_fractions.get(cand),
           "wt_esd": after.phase_weight_fraction_esd.get(cand),
           "cell": list(after.refined_cells.get(cand, ()))}
    np.savez_compressed(out / f"{name}.npz", x0=before.residual_two_theta, x1=after.residual_two_theta,
                        r0=before.residual_intensity, r1=after.residual_intensity, s=before.residual_sigma)
    (out / f"{name}.json").write_text(json.dumps(row, indent=1), encoding="utf-8")
    return name


def synth_case(args) -> str:
    out, wt, counts, mismatch, seed = args
    os.environ["TSUMUGIN_GPX_DIR"] = "none"
    from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation
    from tsumugin.autorietveld.engine import run_auto_rietveld
    from tsumugin.autorietveld.model import RefinementStage, StabilityOptions
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern

    stem = f"synth_w{round(wt * 1e4):04d}_c{int(counts)}_{mismatch or 'clean'}_s{seed}"
    names = [f"{stem}_FeS2"] + ([f"{stem}_MgO"] if wt in (0.0, 0.02, 0.05, 0.20) else [])
    if all((out / f"{n}.json").exists() for n in names):
        return stem
    zno, fes2, mgo = (str(out / "cif" / f) for f in ("zno.cif", "fes2.cif", "mgo.cif"))
    phases = [SimPhase(zno, "ZnO", 1.0 - wt)] + ([SimPhase(fes2, "FeS2", wt)] if wt else [])
    sim = simulate_pattern(phases, instrument="sync_ds", out_dir=str(out / "sim"), stem=stem, max_counts=1e5,
                           seed=seed, mismatches=(mismatch,) if mismatch else ())
    expected = counts * sim.ycalc / sim.ycalc.max() + counts * 1e-3 + 20.0
    y = np.random.default_rng(seed).poisson(expected).astype(float)
    xye = out / "sim" / f"{stem}.noisy.xye"
    np.savetxt(xye, np.column_stack([sim.x, y, np.sqrt(np.maximum(y, 1.0))]), fmt="%.6f")
    hist = HistogramSpec(data_path=str(xye), instrument_path=sim.instprm_path, radiation=Radiation.XRAY_SYNCHROTRON,
                         geometry=Geometry.DEBYE_SCHERRER, data_format="XYE")
    recipe = (
        RefinementStage("S0", {"scale": True, "background": {"coeffs": 6}, "phase_fraction_sum": True}),
        RefinementStage("S1", {"cell": True}),
        RefinementStage("S2", {"profile": ["U", "V", "W"]}),
        RefinementStage("S3", {"size_strain": True}),
    )
    def fit(model):
        return run_auto_rietveld([hist], model, recipe=recipe, stability=StabilityOptions(bound_size_strain=True))
    base = [PhaseSpec(zno, "ZnO")]
    before = fit(base)
    for name, path in zip(names, (fes2, mgo)):
        cand = name.rsplit("_", 1)[1]
        meta = {"family": "synth", "true_wt": wt, "counts": counts, "mismatch": mismatch or "clean", "seed": seed,
                "candidate": cand, "present": bool(wt > 0 and cand == "FeS2")}
        _save(out, name, meta, before, fit([*base, PhaseSpec(path, cand)]), cand)
    return stem


def synth2_case(args) -> str:
    out, wt, counts, mismatch, seed = args
    os.environ["TSUMUGIN_GPX_DIR"] = "none"
    from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation
    from tsumugin.autorietveld.engine import run_auto_rietveld
    from tsumugin.autorietveld.model import StabilityOptions
    from tsumugin.autorietveld.recipe import build_recipe
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern

    stem = f"synth2_w{round(wt * 1e4):04d}_c{int(counts)}_{mismatch}_s{seed}"
    cifs = {c: str(out / "cif" / f"{c.lower()}.cif") for c in ("CaO", "FeS2", "MgO")}
    if all((out / f"{stem}_{c}.json").exists() for c in cifs):
        return stem
    zno = str(out / "cif" / "zno.cif")
    phases = [SimPhase(zno, "ZnO", 1.0 - wt)] + ([SimPhase(cifs["CaO"], "CaO", wt)] if wt else [])
    sim = simulate_pattern(phases, instrument="lab_bb", out_dir=str(out / "sim"), stem=stem, max_counts=1e5,
                           seed=seed, mismatches=(mismatch,))
    expected = counts * sim.ycalc / sim.ycalc.max() + counts * 5e-3 + 20.0
    y = np.random.default_rng(seed).poisson(expected).astype(float)
    xye = out / "sim" / f"{stem}.noisy.xye"
    np.savetxt(xye, np.column_stack([sim.x, y, np.sqrt(np.maximum(y, 1.0))]), fmt="%.6f")
    hist = HistogramSpec(data_path=str(xye), instrument_path=sim.instprm_path, radiation=Radiation.XRAY_LAB,
                         geometry=Geometry.BRAGG_BRENTANO, data_format="XYE")

    def fit(model):
        return run_auto_rietveld([hist], model, recipe=build_recipe([hist], model, background_coeffs=8),
                                 stability=StabilityOptions(bound_size_strain=True))
    base = [PhaseSpec(zno, "ZnO")]
    before = fit(base)
    for cand, path in cifs.items():
        meta = {"family": "synth2", "true_wt": wt, "counts": counts, "mismatch": mismatch, "seed": seed,
                "candidate": cand, "present": bool(wt > 0 and cand == "CaO")}
        _save(out, f"{stem}_{cand}", meta, before, fit([*base, PhaseSpec(path, cand)]), cand)
    return stem


def cucr2o4_case(args) -> str:
    out, frame, data_dir, freeze = args
    os.environ["TSUMUGIN_GPX_DIR"] = "none"
    from tsumugin.autorietveld.model import Geometry, PhaseSpec, Radiation
    from tsumugin.insitu import FrameSpec, make_gsas_runner

    here = REPO / "docs/benchmark/testdata/m9/cucr2o4"
    stem = f"cucr2o4_{frame}" + ("_freeze" if freeze else "")
    cands = {"CuO": here / "CuO.cif", "MgO": out / "cif" / "mgo.cif", "CaO": out / "cif" / "cao.cif"}
    cands.update({p.stem: p for p in sorted((out / "cif").glob("mpcu_*.cif"))})
    fs = FrameSpec(str(data_dir / f"OH_{frame}.fxye"), axis_value=float(frame), data_format="FXYE")
    runner = make_gsas_runner(instrument_path=str(here / "OH_00.prm"), radiation=Radiation.XRAY_SYNCHROTRON,
                              geometry=Geometry.DEBYE_SCHERRER, background_coeffs=12,
                              auto_freeze_minor_cells=0.2 if freeze else None)
    main_phase = PhaseSpec(str(here / "CuCr2O4.cif"), "CuCr2O4", format_hint="CIF")
    before = runner(fs, (main_phase,), None)
    cells = {k: tuple(v) for k, v in before.refined_cells.items()}
    for cand, path in cands.items():
        meta = {"family": "cucr2o4", "frame": frame, "freeze": freeze, "candidate": cand, "present": cand == "CuO"}
        try:
            after = runner(fs, (main_phase, PhaseSpec(str(path), cand, format_hint="CIF")), cells)
        except Exception as exc:  # noqa: BLE001
            print(stem, cand, "FAILED", repr(exc)[:200], flush=True)
            continue
        _save(out, f"{stem}_{cand}", meta, before, after, cand)
    return stem


def _spiked(out: Path, spike: float, seed: int) -> str:
    """030 の実測の計数へ delta の計算パターンを Poisson で足した xye を書く。"""
    from GSASII import GSASIIscriptable as G2sc

    from tsumugin.reference.io import load_pattern

    x, y = load_pattern(str(M9 / "NB-LM01MO_030.XRDML"), "XRDML")
    x, y = np.asarray(x, float), np.asarray(y, float)
    gpx = G2sc.G2Project(newgpx=str(out / "sim" / f"delta_{spike}_{seed}.gpx"))
    ph = gpx.add_phase(str(M9 / "delta_CaTeO3.cif"), phasename="delta", fmthint="CIF")
    hist = gpx.add_simulated_powder_histogram("d", str(M9 / "cateo3_CuKa.instprm"), 11.0, 71.0, Tstep=0.01, phases=[ph])
    gpx.do_refinements([{}])
    xc = np.asarray(hist.getdata("x"), float)
    yc = np.asarray(hist.getdata("ycalc"), float) - np.asarray(hist.getdata("background"), float)
    inside = (x >= 12.0) & (x <= 70.0)
    height = float(y[inside].max() - np.median(y[inside]))
    add = np.interp(x, xc, np.maximum(yc, 0.0), left=0.0, right=0.0) * (spike * height / yc.max())
    y = y + np.random.default_rng(seed).poisson(add)
    path = out / "sim" / f"spike_{spike}_{seed}.xye"
    np.savetxt(path, np.column_stack([x, y, np.sqrt(np.maximum(y, 1.0))]), fmt="%.6f")
    return str(path)


def cateo3_case(args) -> str:
    out, frame, spike, seed, freeze = args
    os.environ["TSUMUGIN_GPX_DIR"] = "none"
    from tsumugin.autorietveld.model import Geometry, PhaseSpec, Radiation
    from tsumugin.insitu import FrameSpec, make_gsas_runner

    stem = f"cateo3_{frame:03d}" + (f"_spike{spike}_s{seed}" if spike else "") + ("_freeze" if freeze else "")
    cands = {"delta": M9 / "delta_CaTeO3.cif", "CaO": out / "cif" / "cao.cif"}
    if frame == 180:
        cands["delta_dftcell"] = out / "cif" / "delta_dftcell.cif"
    cands.update({p.stem: p for p in sorted((out / "cif").glob("mp_*.cif"))})
    todo = {c: p for c, p in cands.items() if not (out / f"{stem}_{c}.json").exists()}
    if not todo:
        return stem
    data, fmt = (_spiked(out, spike, seed), "XYE") if spike else (str(M9 / f"NB-LM01MO_{frame:03d}.XRDML"), "XRDML")
    fs = FrameSpec(data, axis_value=float(frame), data_format=fmt, two_theta_limits=(12.0, 70.0))
    runner = make_gsas_runner(instrument_path=str(M9 / "cateo3_CuKa.instprm"), radiation=Radiation.XRAY_LAB,
                              geometry=Geometry.BRAGG_BRENTANO, max_cyc=20, background_coeffs=24,
                              auto_freeze_minor_cells=0.2 if freeze else None)
    alpha = PhaseSpec(str(M9 / "alpha_CaTeO3_H2O.cif"), "alpha", format_hint="CIF")
    before = runner(fs, (alpha,), None)
    cells = {k: tuple(v) for k, v in before.refined_cells.items()}
    for cand, path in todo.items():
        meta = {"family": "cateo3", "frame": frame, "spike": spike, "seed": seed, "freeze": freeze, "candidate": cand,
                "present": cand.startswith("delta") and (frame == 180 or spike > 0)}
        try:
            after = runner(fs, (alpha, PhaseSpec(str(path), cand, format_hint="CIF")), cells)
        except Exception as exc:  # noqa: BLE001 — 1 候補の失敗で残りを捨てない
            print(stem, cand, "FAILED", repr(exc)[:200], flush=True)
            continue
        _save(out, f"{stem}_{cand}", meta, before, after, cand)
    return stem


def _fetch_false_phases(cif: Path, prefix: str, elements: list[str], formulas: tuple[str, ...]) -> None:
    """Materials Project から組成ごとに最も安定な構造を取り、偽相の CIF にする。"""
    todo = [f for f in formulas if not (cif / f"{prefix}{f}.cif").exists()]
    if not todo:
        return
    from tsumugin.insitu.phaseid import MPMaterializer
    from tsumugin.mp.client import MPRestClient

    client = MPRestClient()
    entries = client.search(elements)
    for formula in todo:
        best = min((e for e in entries if e.formula == formula), key=lambda e: e.energy_above_hull or 0.0)
        path = MPMaterializer(client).materialize(best.material_id, elements, str(cif / f"{prefix}{formula}.cif"))
        print(formula, best.material_id, path)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--family", nargs="*", choices=("synth", "cateo3", "synth2", "cucr2o4"),
                    default=["synth", "cateo3", "synth2"])
    ap.add_argument("--cucr2o4", type=Path)
    ap.add_argument("--workers", type=int, default=6)
    ns = ap.parse_args()
    out = ns.out.resolve()
    for d in ("cif", "sim"):
        (out / d).mkdir(parents=True, exist_ok=True)
    for name, text in (("zno", _zno()), ("fes2", FES2), ("mgo", MGO), ("cao", CAO)):
        (out / "cif" / f"{name}.cif").write_text(text, encoding="utf-8")
    (out / "cif" / "delta_dftcell.cif").write_text(_dft_cell(M9 / "delta_CaTeO3.cif"), encoding="utf-8")
    jobs = []
    if "cateo3" in ns.family:
        try:
            _fetch_false_phases(out / "cif", "mp_", ["Ca", "Te", "O"], ("Ca3TeO6", "CaTe3O8"))
        except Exception as exc:  # noqa: BLE001
            print("Materials Project の偽相を飛ばす:", repr(exc)[:200], file=sys.stderr)
        jobs += [(cateo3_case, (out, f, 0.0, 0, False)) for f in (30, 180)]
        # 少数相の格子を CIF の値に止める (`auto_freeze_minor_cells`)。止めないと 030 の試行は「格子+変位+プロファイル」
        # の段ごと失敗し (SVD / Invalid metric tensor)、追加前より悪い別の解に落ちて判定の対象にならない
        jobs += [(cateo3_case, (out, 30, sp, s, fz)) for fz in (True, False) for sp in (0.0, *SPIKES)
                 for s in (SEEDS if sp else (0,)) if fz or sp]
    if "cucr2o4" in ns.family:
        _fetch_false_phases(out / "cif", "mpcu_", ["Cu", "Cr", "O"], ("Cr2O3", "Cu2O", "CrCuO2"))
        jobs += [(cucr2o4_case, (out, f, ns.cucr2o4.resolve(), fz)) for f in ("00", "26", "53") for fz in (False, True)]
    if "synth2" in ns.family:
        jobs += [(synth2_case, (out, w, c, m, s)) for w in (0.0, 0.02, 0.05, 0.10, 0.20) for c in (3e3, 3e4)
                 for m in ("kalpha2_ratio", "impurity_peak") for s in (11, 12)]
    if "synth" in ns.family:
        jobs += [(synth_case, (out, w, c, m, s)) for w in SYNTH_WT for c in SYNTH_COUNTS for m in SYNTH_MISMATCH
                 for s in SEEDS]
    with ProcessPoolExecutor(ns.workers) as pool:
        for fut in [pool.submit(fn, a) for fn, a in jobs]:
            try:
                print(fut.result(), flush=True)
            except Exception as exc:  # noqa: BLE001
                print("FAILED", repr(exc)[:300], flush=True)


if __name__ == "__main__":
    main()
