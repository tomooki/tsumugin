"""TOPAS 経路の相集合の完全性の証人の入力 (2026-12-02)。

以前の TOPAS 経路は残差・反射位置・幅のどれも結果に載せず、``phase_set_completeness`` が
常に ``unevaluated`` = **出版値が常に空**だった。採用状態を ``iters 0`` で評価し直す別の INP で
点ごとの (x, Yobs, Ycalc, σ) と反射位置を書き出し、Rwp が報告値と一致したときだけ使う。
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from tsumugin.claims.model import Check
from tsumugin.claims.witness import residual_window_witness
from tsumugin.topas.inp import (
    WITNESS_FIT_FILE,
    Param,
    PhaseHistogramTerms,
    TopasDocument,
    TopasHistogram,
    TopasPhase,
    TopasSite,
    witness_reflection_file,
)
from tsumugin.topas.witness import (
    parse_witness_fit,
    parse_witness_reflections,
    tchz_fwhm_deg,
    weighted_rwp,
    witness_inputs_from_files,
)

_TCHZ = (
    "TCHZ_Peak_Type(!pku0_A, 0.01, !pkv0_A, -0.005, !pkw0_A, 0.003, !pkz0_A, 0.0, "
    "!pkx0_A, 0.02, !pky0_A, 0.01)"
)


def _phase(name: str = "A") -> TopasPhase:
    return TopasPhase(
        phase_name=name,
        space_group="P_n_m_a",
        cell={"a": Param(8.48), "b": Param(5.40), "c": Param(6.96)},
        sites=(TopasSite("Pb", "Pb", Param(0.19), Param(0.25), Param(0.17), beq=Param(1.0)),),
    )


def _doc(phases=("A",), n_hist: int = 1, **kw) -> TopasDocument:
    hist = TopasHistogram(
        data_path="h.xye",
        preamble=("LP_Factor(0)",),
        background=Param(0.0, refine=True),
        background_coeffs=3,
        phase_terms={p: PhaseHistogramTerms(peak_type=_TCHZ.replace("_A", f"_{p}")) for p in phases},
    )
    return TopasDocument(
        histograms=(hist,) * n_hist,
        phases=tuple(_phase(p) for p in phases),
        results_path="results.txt",
        **kw,
    )


# ---------------- INP ----------------


def test_stage_documents_carry_no_witness_output():
    """**段の INP には何も足さない** — ``phase_out`` は以降の Out の書き先を奪う (実測)。"""
    text = _doc().render()
    assert "xdd_out" not in text and "phase_out" not in text


def test_witness_dump_writes_points_and_reflections_for_the_first_histogram_only():
    text = _doc(phases=("A", "B"), n_hist=2, witness_dump=True).render()
    assert text.count("xdd_out") == 1 and WITNESS_FIT_FILE in text
    assert text.count("phase_out") == 2
    assert witness_reflection_file(0) in text and witness_reflection_file(1) in text
    # phase_out は各 str の最後 (その相の Out を先に済ませる)
    first_str = text.split("\n   str\n")[1]
    assert first_str.rstrip().splitlines()[-1].strip().startswith("phase_out")
    # 2 本目のヒストグラムには付けない
    second_xdd = text.split('xdd "h.xye"')[2]
    assert "xdd_out" not in second_xdd and "phase_out" not in second_xdd


# ---------------- 読み取り ----------------


def test_parsers_keep_only_tagged_rows():
    """後続の ``Out(...)`` が同じファイルへ流れてきても印の無い行は拾わない。"""
    fit = "fit\t10.0\t100\t90\t10\t0.01\nwt_frac\tA\t100.0\t0.0\nfit\t10.02\t110\t100\t10.5\t0\n"
    x, yo, yc, s, w = parse_witness_fit(fit)
    assert x.tolist() == [10.0, 10.02] and yc.tolist() == [90.0, 100.0]
    assert w.tolist() == [0.01, 0.0]
    assert parse_witness_reflections("refl\t12.5\nscale_val\tA\t1.0\t0.0\nrefl\t20.0\n") == [12.5, 20.0]


def test_weighted_rwp_matches_the_definition():
    """重みは TOPAS が書いた ``Get(weighting)`` そのもの (重み 0 の点 = 除外点は効かない)。"""
    yo, yc, w = np.array([100.0, 200.0]), np.array([90.0, 0.0]), np.array([0.01, 0.0])
    assert weighted_rwp(yo, yc, w) == pytest.approx(10.0)


def test_tchz_fwhm_follows_topas_abs_of_the_gaussian_variance():
    """TOPAS はガウス分散に ``Abs()`` を掛ける (GSAS の式は下限で切る — だから幅そのものを運ぶ)。"""
    tchz = {"u": 0.0, "v": 0.0, "w": -0.04, "z": 0.0, "x": 0.0, "y": 0.0}
    assert tchz_fwhm_deg(np.array([30.0]), tchz)[0] == pytest.approx(0.2)
    lor = {"u": 0.0, "v": 0.0, "w": 0.0, "z": 0.0, "x": 0.0, "y": 0.1}
    expected = 0.1 / math.cos(math.radians(15.0))
    assert tchz_fwhm_deg(np.array([30.0]), lor)[0] == pytest.approx(expected)


def _write_dump(work: Path, x, yo, yc, s, reflections=((25.0, 40.0),), w=None) -> None:
    weights = [1.0 / v**2 for v in s] if w is None else w
    rows = [f"fit\t{a}\t{b}\t{c}\t{d}\t{e}" for a, b, c, d, e in zip(x, yo, yc, s, weights)]
    (work / WITNESS_FIT_FILE).write_text("\n".join(rows) + "\n", encoding="utf-8")
    for k, refl in enumerate(reflections):
        (work / witness_reflection_file(k)).write_text(
            "".join(f"refl\t{p}\n" for p in refl), encoding="utf-8"
        )


def test_inputs_are_dropped_when_the_evaluation_does_not_reproduce_the_reported_rwp(tmp_path):
    """**別の状態の残差で判定しない** — Rwp が一致しなければ捨てて理由を返す。"""
    x = np.linspace(20, 50, 31)
    _write_dump(tmp_path, x, np.full(31, 100.0), np.full(31, 90.0), np.full(31, 10.0))
    out = witness_inputs_from_files(
        tmp_path, _doc(), reported_rwp=5.0, two_theta_limits=None, excluded_regions=(),
        lam1=1.5406, lam2=None,
    )
    assert out.residual == () and out.reflections is None and "Rwp" in out.warning


def test_print_rounding_of_the_reported_rwp_is_tolerated(tmp_path):
    """``.out`` は精密化値の桁を落として書くので完全一致はしない (T2 garnet で 0.17%)。
    相対 1% 以内なら採用状態の残差として使い、それを超えれば捨てる。"""
    x = np.linspace(20, 50, 31)
    yo, yc, s = np.full(31, 100.0), np.full(31, 90.0), np.full(31, 10.0)
    _write_dump(tmp_path, x, yo, yc, s)
    rwp = weighted_rwp(yo, yc, 1.0 / s**2)
    kwargs = dict(two_theta_limits=None, excluded_regions=(), lam1=1.5406, lam2=None)
    near = witness_inputs_from_files(tmp_path, _doc(), reported_rwp=rwp * 1.002, **kwargs)
    assert near.warning == "" and near.residual
    far = witness_inputs_from_files(tmp_path, _doc(), reported_rwp=rwp * 1.02, **kwargs)
    assert far.residual == () and "Rwp" in far.warning


def test_points_topas_weighted_zero_are_neither_in_the_rwp_nor_in_the_residual(tmp_path):
    """``exclude`` の点も ``xdd_out`` に書かれる (Ycalc = 0)。**TOPAS の除外は指定より半ステップ
    広い** (実測: ``exclude 60 62`` で 59.95 と 62.05 も重み 0) ので、指定範囲で切ると端の点が
    Ycalc = 0 のまま Rwp に入り報告値と一致しなくなる (garnet で 5.19 対 4.57)。TOPAS が書いた
    重みをそのまま使う。"""
    x = np.round(np.arange(20.0, 50.0001, 0.05), 4)
    yo = np.full(x.size, 100.0)
    yc = np.full(x.size, 95.0)
    s = np.full(x.size, 10.0)
    w = 1.0 / s**2
    topas_excluded = (x >= 29.95) & (x <= 31.05)  # 指定 (30, 31) より半ステップ広い
    yc[topas_excluded] = 0.0
    w[topas_excluded] = 0.0
    _write_dump(tmp_path, x, yo, yc, s, w=w)
    reported = weighted_rwp(yo[~topas_excluded], yc[~topas_excluded], w[~topas_excluded])
    out = witness_inputs_from_files(
        tmp_path, _doc(), reported_rwp=reported, two_theta_limits=None,
        excluded_regions=((30.0, 31.0),), lam1=1.5406, lam2=None,
    )
    assert out.warning == "" and out.residual
    weightless = [s for t, s in zip(out.two_theta, out.sigma) if 29.94 <= t <= 31.06]
    assert weightless and all(math.isinf(v) for v in weightless)
    assert all(math.isfinite(v) for t, v in zip(out.two_theta, out.sigma) if t < 29.94)


def test_witness_dump_writes_topas_own_weights():
    """重みは TOPAS 自身の ``Get(weighting)`` — 除外の境界を Python 側で再現しない。"""
    text = _doc(witness_dump=True).render()
    dump = next(line for line in text.splitlines() if "xdd_out" in line)
    assert "Get(weighting)" in dump and "SigmaYobs" in dump


def test_inputs_carry_residual_reflections_kalpha2_and_widths(tmp_path):
    x = np.linspace(20, 50, 31)
    yo, yc, s = np.full(31, 100.0), np.full(31, 90.0), np.full(31, 10.0)
    _write_dump(tmp_path, x, yo, yc, s)
    out = witness_inputs_from_files(
        tmp_path, _doc(), reported_rwp=weighted_rwp(yo, yc, 1.0 / s**2),
        two_theta_limits=(21.0, 49.0), excluded_regions=((30.0, 31.0),),
        lam1=1.540593, lam2=1.544414,
    )
    assert out.warning == ""
    assert min(out.two_theta) >= 21.0 and max(out.two_theta) <= 49.0
    assert out.residual[0] == pytest.approx(10.0)
    excluded = [s for t, s in zip(out.two_theta, out.sigma) if 30.0 <= t <= 31.0]
    assert excluded and all(math.isinf(v) for v in excluded)
    # Kα1 の 25° と 40° に Kα2 が足される (範囲内のみ)
    assert out.reflections is not None and len(out.reflections) == 4
    assert len(out.fwhm) == len(out.two_theta) and all(f > 0 for f in out.fwhm)


def test_widths_are_read_through_the_gaussian_floor_expressions(tmp_path):
    """#291 以降 ``w`` には ``min = …; max = …`` の式 (カンマを含む) が付く。素朴にカンマで
    分けると引数が 12 個にならず幅が丸ごと空になっていた (実 tc.exe の garnet で検出)。"""
    floor = (
        "pkw0_A, 0.25 min = Max(Max(-1, Val-.1), (Max(-(pku0_A Tan(1)^2), 0) - pkz0_A)); "
        "max = Max(Min(2, Val+.1), 1); del 1.0e-4"
    )
    peak = (
        f"TCHZ_Peak_Type(pku0_A, 0.1, pkv0_A, -0.2, {floor}, "
        "!pkz0_A, 0.0, !pkx0_A, 0.0, !pky0_A, 0.03)"
    )
    hist = _doc().histograms[0]
    doc = _doc().with_updates(histograms=(hist.with_updates(
        phase_terms={"A": PhaseHistogramTerms(peak_type=peak)}
    ),))
    x = np.linspace(20, 50, 31)
    yo, yc, s = np.full(31, 100.0), np.full(31, 90.0), np.full(31, 10.0)
    _write_dump(tmp_path, x, yo, yc, s)
    out = witness_inputs_from_files(
        tmp_path, doc, reported_rwp=weighted_rwp(yo, yc, 1.0 / s**2), two_theta_limits=None,
        excluded_regions=(), lam1=1.5406, lam2=None,
    )
    tchz = {"u": 0.1, "v": -0.2, "w": 0.25, "z": 0.0, "x": 0.0, "y": 0.03}
    assert list(out.fwhm) == pytest.approx(list(tchz_fwhm_deg(x, tchz)))


def test_reflections_are_shifted_by_the_zero_point(tmp_path):
    """``Xo`` は素の Bragg 角 (実測) — 計算ピークは ``Xo + ze`` に立つので反射位置へ足す。
    Kα2 は素の Bragg 角から計算してから同じだけずらす。"""
    x = np.linspace(20, 50, 31)
    yo, yc, s = np.full(31, 100.0), np.full(31, 90.0), np.full(31, 10.0)
    _write_dump(tmp_path, x, yo, yc, s, reflections=((25.0,),))
    common = dict(
        reported_rwp=weighted_rwp(yo, yc, 1.0 / s**2), two_theta_limits=None, excluded_regions=(),
        lam1=1.540593, lam2=1.544414,
    )
    bare = witness_inputs_from_files(tmp_path, _doc(), **common)
    shifted = witness_inputs_from_files(tmp_path, _doc(), zero_shift=0.05, **common)
    assert bare.reflections is not None and shifted.reflections is not None
    assert [b + 0.05 for b in bare.reflections] == pytest.approx(list(shifted.reflections))


def test_the_claims_witness_uses_the_carried_widths():
    """幅を運べば ``hist_profile`` (GSAS の U,V,W) が無くても評価できる。"""
    tt = np.arange(10.0, 60.0, 0.02)
    rng = np.random.default_rng(0)
    resid = rng.normal(0.0, 1.0, tt.size)
    sigma = np.ones(tt.size)
    without, _ = residual_window_witness(tt, resid, sigma, (20.0, 35.0), {"Zero": 0.0})
    assert without is Check.UNEVALUATED
    with_fwhm, _ = residual_window_witness(
        tt, resid, sigma, (20.0, 35.0), {"Zero": 0.0}, fwhm=np.full(tt.size, 0.1)
    )
    assert with_fwhm is Check.PASS
    # 長さが合わない幅は使わない (黙って別の点に当てない)
    mismatch, _ = residual_window_witness(
        tt, resid, sigma, (20.0, 35.0), {"Zero": 0.0}, fwhm=np.full(5, 0.1)
    )
    assert mismatch is Check.UNEVALUATED


def test_other_position_corrections_leave_the_witness_unevaluated(tmp_path, monkeypatch):
    """ゼロ点以外の ``th2_offset`` (電池セル層の入射面変位など) は反射ごとの位置を再現できない
    — tc.exe を回さずに理由付きで未評価にする。"""
    from tsumugin.autorietveld.model import Geometry, HistogramSpec, Radiation
    from tsumugin.topas import engine as eng

    prm = tmp_path / "i.instprm"
    prm.write_text("Type:PXC\nLam:1.5406\nPolariz.:0.5\n", encoding="utf-8")
    spec = HistogramSpec(data_path="d.xye", instrument_path=str(prm),
                         radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO)
    doc = _doc()
    doc = doc.with_updates(histograms=(doc.histograms[0].with_updates(
        preamble=("LP_Factor(0)", "th2_offset = ze0;"),
        extras=("th2_offset = -2 (cl_h0_sd / 217.5) Cos(Th) Rad;",),
    ),))
    called = []
    monkeypatch.setattr(eng, "run_tc", lambda *a, **k: called.append(1))
    out = eng._witness_evaluation(doc, tmp_path, [spec], 5.0, timeout=10.0)
    assert called == [] and out.residual == () and "th2_offset" in out.warning


# ---------------- 実 tc.exe ----------------

#: hold-out 外の公開データ (T2 garnet, CW 中性子)。T1/T3 の実験室 X 線は fit-then-judge の
#: (準) hold-out なので証人 (P1-1A の部品) のテストには使わない (`tests/test_holdout_guard.py`)。
_GARNET = Path("docs/benchmark/testdata/m7/cwneutron")


@pytest.mark.topas
@pytest.mark.skipif(
    not (_GARNET / "garnet.raw").is_file(), reason="M7 実データが無い (gitignore 対象)"
)
@pytest.mark.parametrize(
    ("limits", "excluded"),
    [(None, ()), ((30.0, 140.0), ((60.0, 62.0),))],
    ids=["full-range", "limits-and-exclusion"],
)
def test_topas_result_lets_the_phase_set_witness_evaluate(tmp_path, limits, excluded):
    """実 tc.exe で: 残差・反射・幅が埋まり、証人が ``unevaluated`` 以外を返す。

    ``limits-and-exclusion``: ``exclude`` の点も ``xdd_out`` に Ycalc = 0 で書かれ、除外は
    指定より半ステップ広い (実測)。重みを TOPAS から取らないと Rwp が一致せず (5.19 対 4.57)
    残差が捨てられていた。

    再評価の Rwp が報告値と一致しなければ engine は残差を捨てて警告するので、
    残差が埋まっていること自体が「採用状態の残差である」ことの検算になっている。
    段の INP に証人用の出力が混ざっていないことも保存したプロジェクトで確かめる。
    """
    from tsumugin.autorietveld.model import Geometry, HistogramSpec, PhaseSpec, Radiation
    from tsumugin.claims.requests import _phase_set_witness
    from tsumugin.topas import engine as eng

    project = tmp_path / "proj"
    result = eng.run_topas_rietveld(
        [HistogramSpec(
            data_path=str(_GARNET / "garnet.raw"), instrument_path=str(_GARNET / "inst_d1a.prm"),
            radiation=Radiation.NEUTRON_CW, geometry=Geometry.DEBYE_SCHERRER,
            two_theta_limits=limits, excluded_regions=excluded,
        )],
        [PhaseSpec(
            structure_path=str(_GARNET / "garnet_YFeAlO.cif"), phase_name="garnet",
            mixed_occupancy_groups=(("Fe1", "Al1"), ("Al2", "Fe2")),
        )],
        keep_project=str(project),
    )
    assert not any("証人" in w for w in result.validity.warnings), result.validity.warnings
    assert len(result.residual_intensity) > 1000
    assert len(result.residual_fwhm) == len(result.residual_two_theta)
    assert result.reflection_two_theta
    if limits is not None:
        tt = result.residual_two_theta
        assert limits[0] <= min(tt) and max(tt) <= limits[1]
    for low, high in excluded:
        inside = [
            s for t, s in zip(result.residual_two_theta, result.residual_sigma) if low <= t <= high
        ]
        assert inside and all(math.isinf(s) for s in inside)
    check, witness = _phase_set_witness(result)
    assert check is not Check.UNEVALUATED, witness
    for inp in Path(result.project_path).glob("stage*.inp"):
        text = inp.read_text(encoding="utf-8")
        # 段の計算パターン出力 (``phase_out_X``, main #305) は別物 — 証人の書き先だけを見る
        assert WITNESS_FIT_FILE not in text and "witness_refl_" not in text, inp.name
