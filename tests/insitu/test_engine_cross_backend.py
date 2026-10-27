"""逐次 Rietveld を GSAS-II と TOPAS の両エンジンで回す実データ検証 (#249)。

公開データ CaTeO3 cyclic (Jana2020 Cookbook 02.6, `docs/benchmark/testdata/m9/cateo3`) の代表
2 フレーム (030 = alpha 単相域, 180 = alpha+delta 共存域)。データ未配置・エンジン未導入なら skip。

**何を比べるか** (2026-10-27 実測):

- alpha 単相の 030 では両エンジンの格子が 0.1% 以内で一致する (GSAS 8.0552/6.7840/14.7730 vs
  TOPAS 8.0604/6.7883/14.7827, Rwp 12.2 / 11.5%)。
- alpha+delta の 2 相は **GSAS が #33 (転移域 2 相の SVD 近特異) で格子を動かせず** Rwp 32.9 / 20.5%
  に留まり 1 系列 10 分かかる — テストにしない。TOPAS は 23 秒で Rwp 11.1 / 8.5% に収束し、
  180 の Scale 分率は GSAS と 0.01 以内で一致した (alpha/delta = 0.316/0.684 vs 0.325/0.675)。
"""

from __future__ import annotations

from pathlib import Path

import pytest

_CATEO3 = Path("docs/benchmark/testdata/m9/cateo3")
_INSTR = _CATEO3 / "cateo3_CuKa.instprm"

requires_cateo3 = pytest.mark.skipif(
    not all(
        p.exists()
        for p in (
            _CATEO3 / "NB-LM01MO_030.XRDML",
            _CATEO3 / "NB-LM01MO_180.XRDML",
            _CATEO3 / "alpha_CaTeO3_H2O.cif",
            _CATEO3 / "delta_CaTeO3.cif",
            _INSTR,
        )
    ),
    reason="M9 CaTeO3 検証データが未配置 (docs/benchmark/testdata/m9/README.md 参照)",
)


def _frames():
    from tsumugin.insitu import FrameSpec

    return [
        FrameSpec(str(_CATEO3 / "NB-LM01MO_030.XRDML"), axis_value=30.0,
                  data_format="XRDML", two_theta_limits=(12.0, 70.0)),
        FrameSpec(str(_CATEO3 / "NB-LM01MO_180.XRDML"), axis_value=180.0,
                  data_format="XRDML", two_theta_limits=(12.0, 70.0)),
    ]


def _run(backend: str, phase_names: "tuple[str, ...]", **runner_kw):
    from tsumugin.autorietveld.model import Geometry, PhaseSpec, Radiation
    from tsumugin.insitu import SequentialConfig, make_runner, run_sequential_rietveld

    cifs = {"alpha": "alpha_CaTeO3_H2O.cif", "delta": "delta_CaTeO3.cif"}
    phases = [PhaseSpec(str(_CATEO3 / cifs[n]), n, format_hint="CIF") for n in phase_names]
    runner = make_runner(
        backend=backend, instrument_path=str(_INSTR), radiation=Radiation.XRAY_LAB,
        geometry=Geometry.BRAGG_BRENTANO, max_cyc=20, background_coeffs=24, **runner_kw,
    )
    return run_sequential_rietveld(
        _frames(), phases, runner=runner,
        config=SequentialConfig(warm_start=True, warm_start_fractions=True), save_gpx=False,
    )


@requires_cateo3
@pytest.mark.gsas
@pytest.mark.topas
def test_single_phase_frame_gives_the_same_lattice_on_both_engines():
    """同じ系列・同じ相・同じ装置ファイルで、alpha 単相域の格子が両エンジンで一致する。

    食い違ったらどちらかが間違っている (エンジンを独立確認に使う根拠)。
    """
    gsas = _run("gsasii", ("alpha",))
    topas = _run("topas", ("alpha",))

    assert [f.backend for f in gsas.frames] == ["gsasii", "gsasii"]
    assert [f.backend for f in topas.frames] == ["topas", "topas"]
    g, t = gsas.frames[0], topas.frames[0]
    assert g.rwp < 15.0 and t.rwp < 15.0
    for axis in range(3):
        rel = abs(g.refined_cells["alpha"][axis] - t.refined_cells["alpha"][axis])
        assert rel / g.refined_cells["alpha"][axis] < 2e-3, (axis, g.refined_cells, t.refined_cells)


@requires_cateo3
@pytest.mark.topas
def test_topas_series_follows_the_dehydration_into_delta():
    """TOPAS の逐次 (ウォームスタート + 分率連動凍結) が alpha→delta の転移を追う。

    030 は alpha 支配、180 は delta 支配 (チュートリアルの相列)。030 の delta は分率 ~0.09 で、
    閾値 0.2 の自動凍結が無いと格子が CIF から 2.5% 流れる (実測 a 8.17→7.96)。
    """
    result = _run("topas", ("alpha", "delta"), auto_freeze_minor_cells=0.2)

    first, last = result.frames
    assert first.phase_fractions["alpha"] > 0.8
    assert last.phase_fractions["delta"] > 0.6
    assert last.rwp < 10.0
    assert [f.backend for f in result.frames] == ["topas", "topas"]
