"""計算が成り立たずに捨てられた段が ② の戻り値に出ること (#190)。"""

from __future__ import annotations

import json

from tsumugin.autorietveld.model import AutoRietveldResult, StageResult, ValidityReport
from tsumugin.mcp.rietveld_tools import auto_rietveld


def _stage(label: str, reason: "str | None") -> StageResult:
    return StageResult(label=label, rwp=10.0, gof=1.0, n_params=3, converged=True,
                       reverted=reason is not None, revert_reason=reason)


def test_auto_rietveld_names_the_stages_whose_calculation_broke(tmp_path):
    def runner(*_args, **_kwargs) -> AutoRietveldResult:
        return AutoRietveldResult(
            stage_results=(_stage("S0", None), _stage("S1", "error"), _stage("S2", "worse")),
            final_rwp=10.0, final_gof=1.0, refined_cells={}, validity=ValidityReport(passed=True),
        )

    out = auto_rietveld(
        histograms=[{"data_path": "d.xra", "instrument_path": "i.prm", "radiation": "xray_lab",
                     "geometry": "bragg_brentano", "data_format": "GSAS"}],
        phases=[{"structure_path": "a.cif", "phase_name": "a"}],
        runner=runner,
    )
    assert out["failed_stages"] == ["S1"]
    json.dumps(out, allow_nan=False)
