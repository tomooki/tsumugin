"""段列の後の最終検査 (`topas.finalize`) — 再試験・偽極小・格子の移動・占有率と ADP の相関。"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.model import RefinementStage, StageResult
from tsumugin.topas import engine as eng
from tsumugin.topas.finalize import (
    FALSE_MINIMUM_LABEL,
    RETEST_PREFIX,
    cell_drift_warnings,
    occupancy_adp_correlations,
    reset_peak_shape,
    retest_stages,
    size_strain_warnings,
)
from tsumugin.topas.inp import Param

from .test_flags import _apply, _tchz_doc


def _stage(label, **flags) -> RefinementStage:
    return RefinementStage(label=label, flags=flags or {"coords": True})


def _result(label, reverted=False, noop=False) -> StageResult:
    return StageResult(label=label, rwp=10.0, gof=1.0, n_params=1, converged=True, reverted=reverted, is_noop=noop)


# ---------------- 再試験する段の選び方 ----------------


def test_a_reverted_stage_is_retested_after_a_later_acceptance():
    stages = (_stage("A"), _stage("B"), _stage("C"))
    out = retest_stages(stages, (_result("A"), _result("B", reverted=True), _result("C")))
    assert [s.label for s in out] == [f"{RETEST_PREFIX}B"]
    assert out[0].flags == stages[1].flags


@pytest.mark.parametrize("later", [{"reverted": True}, {"noop": True}])
def test_nothing_is_retested_when_the_model_did_not_change_since(later):
    """戻した後に何も受理されていなければ、同じ計算を繰り返すだけ。"""
    stages = (_stage("A"), _stage("B"), _stage("C"))
    results = (_result("A"), _result("B", reverted=True), _result("C", **later))
    assert retest_stages(stages, results) == ()


def test_an_adopted_reset_makes_the_last_stage_worth_retesting():
    """偽の極小から抜けた後なら、最後に戻した段も結果が変わりうる (garnet −2% の実例)。"""
    stages = (_stage("A"), _stage("B"))
    results = (_result("A"), _result("B", reverted=True))
    assert retest_stages(stages, results) == ()
    assert len(retest_stages(stages, (*results, _result(FALSE_MINIMUM_LABEL)))) == 1


@pytest.mark.parametrize("flags", [{"uiso": "shared"}, {"freeze_others": True, "coords": True}])
def test_stages_that_remove_freedom_are_not_retested(flags):
    stages = (_stage("A"), _stage("B", **flags), _stage("C"))
    assert retest_stages(stages, (_result("A"), _result("B", True), _result("C"))) == ()


# ---------------- 偽極小のリセット ----------------


def test_reset_touches_only_released_terms():
    doc = _apply({"profile": {0: ["W"]}}, _tchz_doc(2)).with_updates(carried_values={"P_a": 8.0})
    out, names = reset_peak_shape(doc)
    assert names and all(name.startswith("pkw0") for name in names)
    assert out.carried_values["P_a"] == 8.0
    assert out.carried_values[names[0]] == pytest.approx(5e-3)


def test_synchrotron_reset_is_narrower():
    """幅が約 1/10 なので幅² は 1/100。"""
    doc = _apply({"profile": {0: ["W"]}}, _tchz_doc(1))
    out, names = reset_peak_shape(doc, fine_histograms=frozenset({0}))
    assert out.carried_values[names[0]] == pytest.approx(5e-5)


def test_fixed_resolution_has_nothing_to_reset_but_its_size_does():
    doc = _tchz_doc(1)
    doc = doc.with_updates(histograms=(doc.histograms[0].with_updates(fixed_profile=True),))
    assert reset_peak_shape(doc) == (doc, ())
    out, names = reset_peak_shape(_apply({"size_strain": True}, doc))
    assert sorted(names) == ["csl_P_h0", "strl_P_h0"]
    assert out.carried_values["csl_P_h0"] == 9999.0


def test_a_size_fixed_for_the_series_is_not_reset():
    doc = _apply({"size_strain": True}, _tchz_doc(1))
    terms = doc.histograms[0].phase_terms["P"]
    fixed = terms.with_updates(size_lorentzian=Param(50.0, refine=False, name="csl_P_h0"))
    doc = doc.with_updates(
        histograms=(doc.histograms[0].with_updates(phase_terms={"P": fixed}),)
    )
    assert "csl_P_h0" not in reset_peak_shape(doc)[1]


# ---------------- 警告 ----------------


def test_cell_drift_is_reported_per_axis():
    start = {"P": (8.0, 5.0, 7.0, 90.0, 100.0, 90.0)}
    assert cell_drift_warnings(start, {"P": (8.07, 5.0, 7.0, 90.0, 100.9, 90.0)}) == ()
    (text,) = cell_drift_warnings(start, {"P": (8.0, 5.1, 7.0, 90.0, 101.5, 90.0)})
    assert "b +2.00%" in text and "β +1.50°" in text and " a " not in text


def test_only_strong_occupancy_adp_pairs_are_reported():
    pairs = (
        ("P_O_beq", "P_O_occ", -92), ("P_O_occ", "P_O_beq", 40), ("P_occ_g0", "P_beq_g1", 85),
        ("P_a", "ze0", 99), ("P_O_occ", "sc_P_h0", 99), ("P_occsum_g0_1", "P_beq_all", 88),
    )
    assert occupancy_adp_correlations(pairs) == (
        ("P_O_occ", "P_O_beq", -92), ("P_occ_g0", "P_beq_g1", 85),
        ("P_occsum_g0_1", "P_beq_all", 88),
    )


def test_size_without_a_measured_resolution_is_not_quotable():
    doc = _apply({"size_strain": True}, _tchz_doc(1))
    (text,) = size_strain_warnings(doc)
    assert "instrument_profile" in text
    assert size_strain_warnings(_tchz_doc(1)) == ()


@pytest.mark.parametrize("together", [True, False])
def test_size_released_with_the_same_shaped_tchz_term_is_reported(together):
    """段の中でも後の段でも、``y/cosθ`` とサイズを同時に解けば値は決まらない。"""
    if together:
        doc = _apply({"size_strain": True, "profile_lorentzian": True}, _tchz_doc(1))
    else:
        doc = _apply({"profile_lorentzian": True}, _apply({"size_strain": True}, _tchz_doc(1)))
    assert any("X, Y" in text for text in size_strain_warnings(doc))
    frozen = _apply({"size_strain": True}, _apply({"profile_lorentzian": True}, _tchz_doc(1)))
    assert not any("X, Y" in text for text in size_strain_warnings(frozen))


def test_saturated_size_and_strain_are_reported_as_unseen():
    doc = _tchz_doc(1)
    doc = doc.with_updates(histograms=(doc.histograms[0].with_updates(fixed_profile=True),))
    doc = _apply({"size_strain": True}, doc)
    assert size_strain_warnings(doc) == ()
    seen = size_strain_warnings(
        doc.with_updates(carried_values={"csl_P_h0": 7142.0, "strl_P_h0": 1e-4})
    )
    assert len(seen) == 2 and "7142" in seen[0] and "下限" in seen[1]


# ---------------- 実行経路 ----------------


class _Run:
    stdout = ""

    def __init__(self, rwp):
        self.out_text = f"r_p 1.0 r_wp {rwp} r_exp 5.0 gof 1.5\np0 1.0`_0.01\n"
        self.results_text = f"r_wp\t{rwp}\ngof\t1.5\nwt_frac\tPbSO4\t100.0\t0.0\n"


@pytest.fixture()
def run(monkeypatch, synthetic_cif, synthetic_data):
    from tsumugin.autorietveld.model import Geometry, HistogramSpec, PhaseSpec, Radiation

    data, prm = synthetic_data

    def go(rwps, pawley=11.0, sent=None, **kw):
        """``rwps`` = 段と検査の Rwp の列、``pawley`` = Pawley フィットの Rwp (例外なら送出)。"""
        values = iter(rwps)

        def fake(inp_text, **kwargs):
            if kwargs.get("basename") != "pawley":
                return _Run(next(values))
            if sent is not None:
                sent.append(inp_text)
            if isinstance(pawley, Exception):
                raise pawley
            return _Run(pawley)

        monkeypatch.setattr(eng, "run_tc", fake)
        return eng.run_topas_rietveld(
            [HistogramSpec(str(data), str(prm), Radiation.XRAY_LAB, Geometry.BRAGG_BRENTANO,
                           data_format="XYE")],
            [PhaseSpec(str(synthetic_cif), "PbSO4")],
            recipe=(
                RefinementStage("S0", {"background": {"coeffs": 6}}),
                RefinementStage("S1", {"profile": True}),
                RefinementStage("S2", {"coords": True}),
                RefinementStage("S3", {"uiso": True}),
            ),
            save_gpx=False, **kw,
        )

    return go


def test_an_explicit_recipe_runs_only_its_own_stages(run):
    result = run([30.0, 20.0, 25.0, 15.0])
    assert len(result.stage_results) == 4 and result.final_checks == {}


def test_final_checks_retest_the_reverted_stage_and_look_for_a_better_minimum(run):
    result = run([30.0, 20.0, 25.0, 15.0, 14.0, 12.0], final_checks=True)
    assert [s.label for s in result.stage_results[4:]] == [
        FALSE_MINIMUM_LABEL, f"{RETEST_PREFIX}S2",
    ]
    assert result.final_rwp == pytest.approx(12.0)
    checks = result.final_checks
    assert checks["retested"] == [{"stage": "S2", "adopted": True, "rwp": 12.0}]
    assert checks["false_minimum"]["adopted"] is True
    assert (checks["false_minimum"]["rwp_before"], checks["false_minimum"]["rwp_after"]) == (15, 14)


def test_a_reset_that_does_not_lower_rwp_is_not_adopted_but_is_recorded(run):
    """許容幅 (`worsen_eps`) の内側の悪化でも採らない。"""
    result = run([30.0, 20.0, 18.0, 15.0, 15.0001], final_checks=True)
    assert result.final_rwp == pytest.approx(15.0)
    assert result.final_checks["false_minimum"]["performed"] is True
    assert result.final_checks["false_minimum"]["adopted"] is False


def test_the_attainable_rwp_is_measured_without_changing_the_solution(run):
    """構造を外し、格子・形状を固定して強度だけを自由にする。採用した解の Rwp は変わらない。"""
    sent: list[str] = []
    result = run([30.0, 20.0, 18.0, 15.0, 16.0], sent=sent, final_checks=True)
    pawley = result.final_checks["pawley"]
    assert pawley["performed"] is True
    assert pawley["rwp"] == pytest.approx(11.0) and pawley["gap"] == pytest.approx(4.0)
    assert result.final_rwp == pytest.approx(15.0)
    (text,) = sent
    assert "hkl_Is" in text and "\n   str" not in text and " site " not in text
    assert "MVW(" not in text and "scale " not in text
    assert "TCHZ_Peak_Type(!pku" in text, "ピーク形状が動くと構造の不足を形状で埋めてしまう"
    assert "PbSO4_a " not in text.replace("!PbSO4_a ", ""), "格子を解放している"


def test_a_failed_attainable_rwp_does_not_fail_the_refinement(run):
    result = run([30.0, 20.0, 18.0, 15.0, 16.0], pawley=RuntimeError("boom"), final_checks=True)
    assert result.final_rwp == pytest.approx(15.0)
    assert result.final_checks["pawley"]["performed"] is False
    assert "boom" in result.final_checks["pawley"]["reason"]


def test_the_per_histogram_cell_offsets_are_fixed_too(monkeypatch, tmp_path):
    """joint の格子のずれ ε は ``freeze_others`` が残す — 動けば格子の不足を形状で埋める。"""
    from tsumugin.topas.flags import apply_stage

    doc = apply_stage(_tchz_doc(2), RefinementStage("S", {"cell": True, "hydrostatic_strain": True}))
    names = [
        eps.name for hist in doc.histograms for terms in hist.phase_terms.values()
        for eps in (terms.cell_strain or {}).values()
    ]
    assert names, "前提: ε が張られている"
    sent = []

    def fake(inp_text, **kwargs):
        sent.append(inp_text)
        return _Run(9.0)

    monkeypatch.setattr(eng, "run_tc", fake)

    class _Spec:
        cell_layers = None

    out = eng._pawley_comparison(doc, tmp_path, [_Spec(), _Spec()], 10.0, timeout=1.0)
    assert out["performed"] is True, out
    assert all(f"prm !{name} " in sent[0] for name in names)
