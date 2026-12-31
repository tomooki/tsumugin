"""上下限に達した段で、報告する Rwp・格子と保存 gpx が一致すること (実 GSAS・合成 R-3 相)。

GSAS の `dropOOBvars` は箱の外へ出た変数を Rvals を計算した**後**に境界値へ丸め、再評価しない。
修正前の実測 (この合成データ): 格子を箱で止めた最後の段は Rwp 7.57% を報告するが、保存 gpx を評価し
直すと 20.29% (#263)。Size と Mustrain が箱に当たった段は 16.78% を報告して保存状態は 26.16%、
その後の段は revert された (#265)。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
    StabilityOptions,
)

pytestmark = pytest.mark.gsas
pytest.importorskip("GSASII")

_CIF = """data_x
_cell_length_a {a}
_cell_length_b {a}
_cell_length_c 17.0
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 120
_symmetry_space_group_name_H-M 'R -3'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_U_iso_or_equiv
Fe1 Fe 0 0 0 1 0.005
Mn1 Mn 0 0 0.5 1 0.005
"""
_BG = RefinementStage("bg", {"scale": True, "background": {"coeffs": 3}}, "")
_CELL = RefinementStage("cell", {"cell": True}, "")
_SIZE_STRAIN = RefinementStage("size_strain", {"size_strain": True}, "")
_UISO = RefinementStage("uiso", {"uiso": True}, "")


def _run(tmp_path: Path, start_a: float, recipe, stability, *, broad_instrument=False,
         start_mn: str = "Mn", phase_kw=None):
    from tsumugin.autorietveld.engine import run_auto_rietveld
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern
    from tsumugin.store import Ledger

    truth, start = tmp_path / "truth.cif", tmp_path / "start.cif"
    truth.write_text(_CIF.format(a=7.0), encoding="utf-8")
    start.write_text(
        _CIF.format(a=start_a).replace("Mn1 Mn", f"Mn1 {start_mn}"), encoding="utf-8"
    )
    sim = simulate_pattern(
        [SimPhase(str(truth), "x", 1.0)], instrument="sync_ds", out_dir=str(tmp_path),
        stem="p", max_counts=1e4, seed=1,
    )
    if broad_instrument:  # 装置の Lorentz 幅を実際より広くする → Size は +∞、Mustrain は 0 へ向かう
        prm = Path(sim.instprm_path)
        lines = [
            f"{ln[0]}:4.0" if ln.startswith(("X:", "Y:")) else ln
            for ln in prm.read_text(encoding="utf-8").splitlines()
        ]
        assert {"X:4.0", "Y:4.0"} <= set(lines)
        prm.write_text("\n".join(lines) + "\n", encoding="utf-8")
    hist = HistogramSpec(
        data_path=sim.xye_path, instrument_path=sim.instprm_path,
        radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
        data_format="XYE", two_theta_limits=(4.0, 45.0),
    )
    ledger = Ledger()
    result = run_auto_rietveld(
        [hist], [PhaseSpec(str(start), "x", format_hint="CIF", **(phase_kw or {}))], recipe=recipe,
        stability=stability, max_cyc=8, ledger=ledger, keep_gpx=str(tmp_path / "final.gpx"),
        blas_threads=1,
    )
    return result, ledger


def _saved_state_rwp(gpx_path: str, work: Path) -> float:
    """保存 gpx を開き直し、1 サイクルの**開始点**の χ² (GOF0) から保存状態の Rwp を出す。"""
    from GSASII import GSASIIscriptable as G2sc  # noqa: N813

    copy = work / "reeval.gpx"
    shutil.copyfile(gpx_path, copy)
    gpx = G2sc.G2Project(gpxfile=str(copy))
    recorded = dict(gpx.data["Covariance"]["data"]["Rvals"])
    gpx.data["Controls"]["data"]["max cyc"] = 1
    gpx.refine()
    cov = gpx.data["Covariance"]["data"]
    chisq = cov["Rvals"]["GOF0"] ** 2 * (cov["Rvals"]["Nobs"] - len(cov["varyList"]))
    return float(recorded["Rwp"] * (chisq / recorded["chisq"]) ** 0.5)


def test_cell_stopped_by_its_box_is_the_cell_the_rwp_was_computed_with(tmp_path):
    result, ledger = _run(tmp_path, 6.98, (_BG, _CELL), StabilityOptions(bound_cell=0.002))
    cell_stage = result.stage_results[-1]
    assert not cell_stage.reverted and "bound_hits=1" in cell_stage.note
    assert result.refined_cells["x"][0] == pytest.approx(6.98 * 1.002, abs=1e-6)
    assert _saved_state_rwp(result.gpx_path, tmp_path) == pytest.approx(result.final_rwp, abs=0.01)
    assert result.clamped_parameters == ("0::A0", "0::A1")
    # 独立に止まったのは A0 だけ (A1 は対称性で従う)
    assert (dict(result.phase_n_params), dict(result.phase_n_clamped)) == ({"x": 1}, {"x": 1})
    assert result.cell_esd["x"][:2] == (None, None) and result.cell_esd["x"][2] > 0.0
    # 境界のどちら側へ出たかは、回し直した後も丸める前の値から判る
    hit = next(e for e in ledger.entries if e.kind == "m7_stage_bound_hit").payload["hits"][0]
    assert (hit["variable"], hit["side"]) == ("0::A0", "min")
    refit = next(e for e in ledger.entries if e.kind == "m7_stage_bound_refit").payload
    assert refit["variables"][0]["raw"] < hit["lo"]
    assert refit["rwp_before_clamp"][0] < result.final_rwp - 5.0


def test_stages_after_a_size_strain_bound_hit_are_not_all_reverted(tmp_path):
    result, ledger = _run(
        tmp_path, 6.999, (_BG, _CELL, _SIZE_STRAIN, _UISO),
        StabilityOptions(bound_size_strain=True), broad_instrument=True,
    )
    by_label = {r.label: r for r in result.stage_results}
    assert any(e.kind == "m7_stage_bound_hit" for e in ledger.entries)
    assert not by_label["size_strain"].reverted
    assert not by_label["uiso"].reverted
    assert _saved_state_rwp(result.gpx_path, tmp_path) == pytest.approx(result.final_rwp, abs=0.01)


def test_a_pinned_size_is_released_again_by_a_later_size_strain_stage(tmp_path):
    again = RefinementStage("size_strain again", {"size_strain": True}, "")
    result, ledger = _run(tmp_path, 6.999, (_BG, _CELL, _SIZE_STRAIN, again), None,
                          broad_instrument=True)
    clamps = [e.payload["stage"] for e in ledger.entries if e.kind == "m7_stage_size_clamp"]
    assert clamps == ["size_strain", "size_strain again"]  # 2 回目も Size を実際に動かした
    assert "0:0:Size;i" in result.clamped_parameters


def test_an_occupancy_stopped_at_one_keeps_the_esd_the_data_gave_it(tmp_path):
    """上限を超えた占有率は 1.0 で止まる。esd を落とすと、アルカリ量の誤差伝播がその寄与を 0 にする。"""
    phase_kw = {"free_occupancy_labels": ("Mn1",)}
    occ = RefinementStage("occ", {"occupancy": True}, "")
    result, _ = _run(tmp_path, 6.999, (_BG, _CELL, occ), None, start_mn="Cr", phase_kw=phase_kw)
    assert result.atom_occupancy["x"]["Mn1"] == 1.0
    assert "0::Afrac:1" in result.clamped_parameters
    assert 0.0 < result.atom_occupancy_esd["x"]["Mn1"] < 0.2
    assert result.atom_occupancy_esd["x"]["Fe1"] is None  # 解放していない
    assert _saved_state_rwp(result.gpx_path, tmp_path) == pytest.approx(result.final_rwp, abs=0.01)


def test_without_a_bound_hit_the_box_changes_nothing(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    free, _ = _run(tmp_path / "a", 6.999, (_BG, _CELL), None)
    boxed, ledger = _run(tmp_path / "b", 6.999, (_BG, _CELL), StabilityOptions(bound_cell=0.05))
    assert not [e for e in ledger.entries if e.kind.startswith("m7_stage_bound")]
    assert boxed.final_rwp == free.final_rwp
    assert boxed.refined_cells == free.refined_cells


def test_the_probe_keeps_a_stopped_axis_where_it_stopped_and_says_so(tmp_path):
    """上下限の凍結は gpx に残る。止まった軸を振ると、振った値のまま最終値になり偽の「割れ」になる。"""
    from tsumugin.autorietveld.probe import ProbeConfig, run_initial_value_probe

    result, _ = _run(tmp_path, 6.98, (_BG, _CELL), StabilityOptions(bound_cell=0.002))
    outcome = run_initial_value_probe(
        result.gpx_path, ProbeConfig(cell_frac=0.001, coord_jitter_ang=0.0),
        clamped=result.clamped_parameters,
    )
    assert outcome.complete, outcome.errors
    for probe in outcome.probes:
        assert probe.refined_cells["x"][0] == pytest.approx(result.refined_cells["x"][0], abs=1e-9)
        assert probe.refined_cells["x"][2] == pytest.approx(result.refined_cells["x"][2], abs=1e-3)
        assert probe.clamped_parameters == result.clamped_parameters
        assert probe.cell_esd["x"][:2] == (None, None) and probe.cell_esd["x"][2] > 0.0


def test_a_size_pruned_after_its_release_is_not_released_again(tmp_path, monkeypatch):
    """置き直した Size は次の size_strain 段で解くが、その後に剪定で凍結した Size は解かない。"""
    from tsumugin.autorietveld import engine as eng
    from tsumugin.autorietveld.diagnostics import WeakVariable

    size, varied = "0:0:Size;i", []
    refine = eng._refine_once

    def refine_and_pin_the_first_size(gpx, dlg=None, clamps=None, **kw):
        refine(gpx, dlg, clamps, **kw)
        vary = gpx.data["Covariance"]["data"]["varyList"]
        varied.append(size in vary)
        if size in vary and varied.count(True) == 1:
            gpx.set_Frozen(size, mode="add")
            clamps.size_pinned.append(size)

    def prune_the_released_size(weak, frozen, exempt):
        again = varied.count(True) == 2 and size not in frozen
        return (WeakVariable(size, 1.0, 2.0, 2.0),) if again else ()

    monkeypatch.setattr(eng, "_refine_once", refine_and_pin_the_first_size)
    monkeypatch.setattr(eng, "_prune_candidates", prune_the_released_size)
    stages = tuple(RefinementStage(f"size {i}", {"size_strain": True}, "") for i in range(3))
    result, _ = _run(tmp_path, 6.999, (_BG, _CELL, *stages),
                     StabilityOptions(prune_weak_vars_each_stage=True))
    assert varied == [False, False, True, True, False]
    assert not any(r.reverted for r in result.stage_results)
    assert size in result.frozen_parameters and size not in result.clamped_parameters


def test_a_minority_cell_stopped_in_an_early_stage_does_not_stay_at_the_edge(tmp_path):
    """#321: 少数相 (5 wt%) の格子は、幅が未熟な cell 段で主相のピークへ走って箱の端に当たる。

    修正前の実測: 後の 2 段は格子を解放しても動かず revert され、7.049 Å・Rwp 10.3% で終わる。
    凍結を解くだけだと反対側の端 (7.191 Å・10.1%) へ走る。止まる前の値から始めると真値に着く。
    """
    from tsumugin.autorietveld.engine import run_auto_rietveld
    from tsumugin.prereg_eval.synth_gsas import SimPhase, simulate_pattern
    from tsumugin.store import Ledger

    for name, a in (("tA", 7.0), ("tB", 7.11), ("A", 7.02), ("B", 7.12)):
        (tmp_path / f"{name}.cif").write_text(_CIF.format(a=a), encoding="utf-8")
    sim = simulate_pattern(
        [SimPhase(str(tmp_path / "tA.cif"), "A", 0.95), SimPhase(str(tmp_path / "tB.cif"), "B", 0.05)],
        instrument="sync_ds", out_dir=str(tmp_path), stem="p", max_counts=1e4, seed=1,
    )
    hist = HistogramSpec(
        data_path=sim.xye_path, instrument_path=sim.instprm_path,
        radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
        data_format="XYE", two_theta_limits=(4.0, 45.0),
    )
    both = {"cell": True, "size_strain": True}
    ledger = Ledger()
    result = run_auto_rietveld(
        [hist], [PhaseSpec(str(tmp_path / f"{n}.cif"), n, format_hint="CIF") for n in "AB"],
        recipe=(
            _BG, RefinementStage("fractions", {"phase_fraction_sum": True}, ""), _CELL,
            RefinementStage("open", {**both, "phase_fraction_sum": True}, ""),
            RefinementStage("open again", both, ""),
        ),
        stability=StabilityOptions(bound_cell=0.01), max_cyc=8, ledger=ledger,
        keep_gpx=str(tmp_path / "final.gpx"), blas_threads=1,
    )
    by_label = {r.label: r for r in result.stage_results}
    assert "bound_hits" in by_label["cell"].note and not by_label["cell"].reverted
    assert "cell_restarted=1" in by_label["open"].note and not by_label["open"].reverted
    restart = [e.payload for e in ledger.entries if e.kind == "m7_stage_cell_restart"]
    assert [(p["stage"], p["phases"]) for p in restart] == [("open", ["B"])]
    assert result.refined_cells["B"][0] == pytest.approx(7.11, abs=0.005)
    assert result.final_rwp < 8.0
    assert not [v for v in result.clamped_parameters if "::A" in v]
    assert _saved_state_rwp(result.gpx_path, tmp_path) == pytest.approx(result.final_rwp, abs=0.01)


def test_a_cell_that_stops_again_is_reported_again_and_not_left_unfrozen(tmp_path):
    # 母数を足して段の Rwp を確実に下げる。格子だけだと同じ解へ戻り、採否が丸めの揺れで決まる
    again = RefinementStage("cell again", {"cell": True, "size_strain": True}, "")
    result, _ = _run(tmp_path, 6.98, (_BG, _CELL, again), StabilityOptions(bound_cell=0.002))
    note = result.stage_results[-1].note
    assert "cell_restarted=1" in note and "bound_hits=1" in note
    assert result.refined_cells["x"][0] == pytest.approx(6.98 * 1.002, abs=1e-6)
    assert result.stage_results[-1].rwp < result.stage_results[-2].rwp - 0.1
    assert {"0::A0", "0::A1"} <= set(result.clamped_parameters)


def test_a_cell_that_left_the_edge_restarts_from_where_it_was_before_the_next_stop(tmp_path, monkeypatch):
    from tsumugin.autorietveld import engine as eng

    starts, refine = [], eng._refine_once

    def refine_and_stop_the_cell_twice(gpx, dlg=None, clamps=None, **kw):
        starts.append(gpx.phases()[0].data["General"]["Cell"][1])
        refine(gpx, dlg, clamps, **kw)
        if len(starts) in (2, 4):  # 1 回目と 3 回目の cell 段で止まったことにする
            gpx.set_Frozen("0::A0", mode="add")
            clamps.bound_raw["0::A0"] = 0.0

    monkeypatch.setattr(eng, "_refine_once", refine_and_stop_the_cell_twice)
    # 段ごとに母数を足して、収束済みの状態の丸めの揺れで revert されないようにする
    extra = ({}, {}, {"size_strain": True}, {"uiso": True})
    stages = tuple(RefinementStage(f"cell {i}", {"cell": True, **f}, "") for i, f in enumerate(extra))
    result, _ = _run(tmp_path, 6.999, (_BG, *stages), None)
    assert not any(r.reverted for r in result.stage_results[:4])  # 止まった段は受理されている
    assert starts[2] == pytest.approx(6.999, abs=1e-6)  # 1 回目に止まる前
    assert starts[4] == pytest.approx(starts[3], abs=1e-9)  # 2 回目に止まる前 (精密化済みの値)
    assert starts[3] == pytest.approx(7.0, abs=5e-4)


def test_a_failed_cell_restart_does_not_lose_the_rest_of_the_stage(tmp_path, monkeypatch):
    """やり直しで段が revert されたら、格子を端に置いたまま同じ段を回し直す。"""
    from tsumugin.autorietveld import engine as eng

    restart, refine, fail = eng._restart_stopped_cells, eng._refine_once, []

    def restart_and_fail(*args):
        out = restart(*args)
        fail.extend(out[1])
        return out

    def refine_or_fail(gpx, dlg=None, clamps=None, **kw):
        if fail:
            fail.clear()
            raise eng.RefinementFailedError("restart went wrong")
        refine(gpx, dlg, clamps, **kw)

    monkeypatch.setattr(eng, "_restart_stopped_cells", restart_and_fail)
    monkeypatch.setattr(eng, "_refine_once", refine_or_fail)
    both = RefinementStage("cell+size", {"cell": True, "size_strain": True}, "")
    result, ledger = _run(tmp_path, 6.98, (_BG, _CELL, both), StabilityOptions(bound_cell=0.002))
    assert [r.label for r in result.stage_results] == ["bg", "cell", "cell+size"]
    before, last = result.stage_results[-2:]
    assert not last.reverted and "cell_restart_reverted" in last.note
    assert last.rwp < before.rwp - 0.1
    assert result.refined_cells["x"][0] == pytest.approx(6.98 * 1.002, abs=1e-6)
    assert {"0::A0", "0::A1"} <= set(result.clamped_parameters)
    restarts = [e.payload for e in ledger.entries if e.kind == "m7_stage_cell_restart"]
    assert [(p["reverted"], p["revert_reason"], p["trial_rwp"]) for p in restarts] == [
        (True, "error", None)
    ]
    assert _saved_state_rwp(result.gpx_path, tmp_path) == pytest.approx(result.final_rwp, abs=0.01)
