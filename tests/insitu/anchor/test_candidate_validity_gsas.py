"""相の無いフレームへ相を足した候補の発散が、選定の記録に残ること (#210, 実 GSAS・公開データ)。

CaTeO3 の 30 °C には delta が無い。180 °C (alpha + delta) のアンカーから後方へ伸ばすと、delta の Uiso は
10² Å² を超えて発散する (実測で 10¹¹ 台まで)。その候補が落ちた検査を、採られなくても記録する。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tsumugin.autorietveld.model import Geometry, PhaseSpec, Radiation, RefinementStage

pytestmark = pytest.mark.gsas
pytest.importorskip("GSASII")

_DATA = Path("docs/benchmark/testdata/m9/cateo3")


@pytest.mark.skipif(not (_DATA / "NB-LM01MO_180.XRDML").exists(), reason="M9 CaTeO3 データが未配置")
def test_a_candidate_with_an_absent_phase_is_recorded_as_diverged(monkeypatch):
    from tsumugin.insitu import FrameSpec, make_gsas_runner
    from tsumugin.insitu.anchor import AnchorConfig, run_anchored_sequential

    monkeypatch.setenv("OMP_NUM_THREADS", "1")
    runner = make_gsas_runner(
        instrument_path=str(_DATA / "cateo3_CuKa.instprm"), radiation=Radiation.XRAY_LAB,
        geometry=Geometry.BRAGG_BRENTANO,
        recipe=(
            RefinementStage("bg", {"scale": True, "background": {"coeffs": 24}}, ""),
            RefinementStage("fractions", {"phase_fraction_sum": True}, ""),
            RefinementStage("cell", {"cell": True, "displacement": {0: ["Shift"]},
                                     "profile": ["U", "V", "W"]}, ""),
            RefinementStage("uiso", {"uiso": True}, ""),
        ),
    )
    alpha = PhaseSpec(str(_DATA / "alpha_CaTeO3_H2O.cif"), "alpha", format_hint="CIF")
    delta = PhaseSpec(str(_DATA / "delta_CaTeO3.cif"), "delta", format_hint="CIF")
    names = ("030", "030", "180")
    frames = [
        FrameSpec(str(_DATA / f"NB-LM01MO_{n}.XRDML"), axis_value=float(i), data_format="XRDML",
                  two_theta_limits=(12.0, 70.0))
        for i, n in enumerate(names)
    ]
    table = {0: (alpha,), 2: (alpha, delta)}
    result = run_anchored_sequential(
        frames, [alpha, delta], runner=runner,
        identifier=lambda f: (1.0, table[int(f.axis_value)]) if int(f.axis_value) in table else None,
        cfg=AnchorConfig(anchor_rwp_max=40.0, equalize_starts=False, admissibility=True),
        save_gpx=False,
    )
    choice = next(e.payload for e in result.ledger.entries if e.kind == "m10_segment_choice")
    (row,) = [r for r in choice["validity_failures"] if r["direction"] == "backward"]
    assert row["frame"] == 1 and row["adopted"] is False
    assert any(text.startswith("uiso_delta_") for text in row["failed"])
    (rejected,) = [r for r in choice["rejected"] if r["direction"] == "backward"]
    assert any(reason.startswith("uiso_diverged:delta.") for reason in rejected["reasons"])
    assert result.frames[1].phase_names == ("alpha",) and result.frames[1].inadmissible == ()
    # 正しい二相のアンカーは、軽元素の Uiso が範囲を外れていても発散とは扱わない
    assert result.frames[2].validity_failures and result.frames[2].inadmissible == ()
    assert result.ledger.verify()
