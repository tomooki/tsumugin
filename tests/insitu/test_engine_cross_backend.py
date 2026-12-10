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
    # 【値ではなく「alpha 支配」を縛る】 (#291, 2026-11-22 実測): 旧閾値 0.8 を main (alpha 0.854) が
    #   超えていたのは、採用段で**主相 alpha のガウス幅² が測定範囲全体で負** (U,V,W = -0.0126, 0.0024,
    #   -0.0021; 最小 -0.0066) という #291 が禁じる非物理なプロファイルの上でだった。幅² を非負にすると
    #   0.795 (Rwp は 11.33–11.37 で同じ)。030 の delta の TCHZ はデータで決まらない (esd 20–70・箱の端)
    #   ので分率は揺れ、どの版も期待 (~0.91) より delta を過大に取る — 少数相のプロファイルの扱いは別件。
    assert first.phase_fractions["alpha"] > 0.75
    assert first.phase_fractions["alpha"] > 2 * first.phase_fractions["delta"]
    assert last.phase_fractions["delta"] > 0.6
    assert last.rwp < 10.0
    assert [f.backend for f in result.frames] == ["topas", "topas"]


@requires_cateo3
@pytest.mark.topas
def test_topas_anchored_series_in_parallel_matches_serial_and_is_faster(tmp_path):
    """実 tc.exe: アンカー双方向解析を並列に回しても**逐次とビット同一**で、壁時計は短くなる (#249)。

    030 を 3 枚・180 を 3 枚並べ、両端をアンカーにする (030 = alpha、180 = alpha+delta)。並列になるのは
    アンカー 2 本の確定と区間の前方/後方パス 2 本。tc.exe は 1 スレッドで決定論的なので、並列の
    結果は逐次と同じでなければならない。成果物は系列の run ディレクトリにフレーム・方向ごとに残る
    (worker スレッドに文脈が届かないと run ディレクトリの外へ散るか、名前が衝突する)。
    """
    import time

    from tsumugin.autorietveld.model import Geometry, PhaseSpec, Radiation
    from tsumugin.gpxstore import read_manifest
    from tsumugin.insitu import FrameSpec, make_runner
    from tsumugin.insitu.anchor import run_anchored_sequential
    from tsumugin.insitu.anchor.model import AnchorConfig

    alpha = PhaseSpec(str(_CATEO3 / "alpha_CaTeO3_H2O.cif"), "alpha", format_hint="CIF")
    delta = PhaseSpec(str(_CATEO3 / "delta_CaTeO3.cif"), "delta", format_hint="CIF")
    files = ["030"] * 3 + ["180"] * 3
    frames = [
        FrameSpec(str(_CATEO3 / f"NB-LM01MO_{name}.XRDML"), axis_value=float(i),
                  data_format="XRDML", two_theta_limits=(12.0, 70.0))
        for i, name in enumerate(files)
    ]

    def identifier(frame):
        i = int(frame.axis_value)
        if i == 0:
            return (1.0, (alpha,))
        if i == len(files) - 1:
            return (1.0, (alpha, delta))
        return (0.0, (alpha,))

    def run(workers: int, gpx_dir):
        runner = make_runner(
            backend="topas", instrument_path=str(_INSTR), radiation=Radiation.XRAY_LAB,
            geometry=Geometry.BRAGG_BRENTANO, max_cyc=20, background_coeffs=24,
        )
        start = time.perf_counter()
        result = run_anchored_sequential(
            frames, [alpha], runner=runner, identifier=identifier,
            cfg=AnchorConfig(max_workers=workers), gpx_dir=str(gpx_dir),
        )
        return result, time.perf_counter() - start

    serial, t_serial = run(1, tmp_path / "serial")
    parallel, t_parallel = run(4, tmp_path / "parallel")

    def digest(result):
        return [(f.frame_index, f.rwp, f.phase_names, f.refined_cells, f.phase_fractions)
                for f in result.frames]

    assert digest(parallel) == digest(serial)
    assert parallel.warnings == serial.warnings
    assert all(not f.refine_failed for f in parallel.frames)
    assert t_parallel < 0.8 * t_serial, (t_serial, t_parallel)

    def artifacts(root):
        """系列の run ディレクトリ (1 つだけのはず) の索引に載った成果物の名前 (run ディレクトリ相対)。"""
        manifests = list(root.rglob("manifest.jsonl"))
        assert len(manifests) == 1, manifests
        run_dir = manifests[0].parent
        names = [str(Path(e["path"]).relative_to(run_dir)) for e in read_manifest(str(run_dir))]
        assert all((run_dir / n).exists() for n in names)
        return sorted(names)

    serial_names, parallel_names = artifacts(tmp_path / "serial"), artifacts(tmp_path / "parallel")
    assert parallel_names == serial_names, "並列の成果物の名前が逐次と違う (文脈が worker に届いていない)"
    assert len(set(parallel_names)) == len(parallel_names)
    print(f"serial {t_serial:.1f}s / parallel {t_parallel:.1f}s")
