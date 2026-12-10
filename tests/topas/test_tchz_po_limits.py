"""#291 (TCHZ のガウス幅² の符号) と #292 (選択配向の次数の上限) — tc.exe を呼ばない側。

#291: TOPAS の ``TCHZ_Peak_Type`` はガウス幅を ``Sqrt(Abs(u tan²θ + v tanθ + w + z/cos²θ))`` で
計算する (``topas.inc``)。``Abs`` があるので **幅² が負の解でも数値的には当てはまり**、精密化は
受理される (実 CeO2 で測定範囲の全域が負)。係数は Caglioti の意味を失い、範囲内で符号が変わる
解は幅が 0 を通る折れ曲がった (非物理な) 分解能関数になる。対処は ``w`` の下限を「測定範囲
``[X1, X2]`` で幅² ≥ 0」になる式で張ること (厳密: 二次式の区間最小は端点か頂点)。

#292: tc.exe は ``PO_Spherical_Harmonics`` の次数 10 以上で異常終了する (実測, TOPAS 7 —
立方晶だけでなく 4/mmm・6/mmm・-1 でも)。段は rwp=inf → revert に吸われ、呼び手からは
「選択配向を入れたが効かなかった」としか見えなかった。
"""

from __future__ import annotations

import math
import re

import pytest

from tsumugin.autorietveld.model import Geometry, HistogramSpec, PhaseSpec, Radiation, RefinementStage
from tsumugin.errors import TopasRunError
from tsumugin.topas import engine as eng
from tsumugin.topas import flags as fl
from tsumugin.topas.flags import UnsupportedStageFlagError, check_stage_flags
from tsumugin.topas.inp import PhaseHistogramTerms, TopasHistogram, _apply_carried_values
from tsumugin.topas.instrument import (
    repair_tchz_seed,
    tchz_gaussian_width_sq_min,
    tchz_line,
    tchz_values,
)


# --------------------------------------------------------------------------- #291


def _w_argument(line: str) -> str:
    """TCHZ 行の ``pkw…`` の値の引数 (次の ``, !?pkz`` の手前まで)。"""
    match = re.search(r"pkw\w*,\s*(.*?),\s*!?pkz", line)
    assert match, line
    return match.group(1)


def test_tchz_w_has_a_floor_from_the_measured_range():
    """``w`` の値に ``min = …`` の下限式が付き、測定範囲の端 ``X1``/``X2`` と u, v, z を参照する。"""
    line = tchz_line(0, phase_key="Cu", refine=True)
    w_arg = _w_argument(line)
    assert "min =" in w_arg and "max =" in w_arg, w_arg
    for token in ("X1", "X2", "pku0_Cu", "pkv0_Cu", "pkz0_Cu"):
        assert token in w_arg, (token, w_arg)
    # 【マクロの移動箱と微分刻みを保つ】: 値を複数語にすると TCHZ マクロ自身の
    #   ``min = Max(-1, Val-.1); max = Min(2, Val+.1); del 1.0e-4`` が落ちる (If_Prm_Eqn_Rpt)。
    assert "Val-.1" in w_arg and "Val+.1" in w_arg and "del 1.0e-4" in w_arg


def test_tchz_u_v_keep_the_macro_box():
    """u, v は従来どおり ``名前, 値`` (マクロ側の移動箱) のまま — 下限を張るのは w だけ。"""
    line = tchz_line(0, {"u": 0.004, "v": -0.002, "w": 0.003}, phase_key="Cu")
    assert "!pku0_Cu, 0.004, !pkv0_Cu, -0.002, !pkw0_Cu, 0.003 min =" in line


def _hist_with(line: str) -> TopasHistogram:
    return TopasHistogram(
        data_path="h.xye", phase_terms={"Cu": PhaseHistogramTerms(peak_type=line)}
    )


def _declared_bangs(line: str) -> "dict[str, bool]":
    """引数位置 (``(`` か ``,`` の直後で ``,`` が続く) の名前 → ``!`` 付きか。"""
    return {
        m.group(2): bool(m.group(1))
        for m in re.finditer(r"(?<=[(,])\s*(!?)(pk[uvwzxy]\w*)(?=\s*,)", line)
    }


def test_toggle_touches_only_declarations_not_the_floor_expression():
    """★解放/凍結の ``!`` は**宣言だけ**に付け外しする — 下限式の中の参照に ``!`` を付けない。

    旧実装は ``line.replace("pku", "!pku")`` で行の全出現を置換していたので、下限式の
    ``(pku0_Cu + pkz0_Cu)`` が ``(!pku0_Cu + …)`` に化けて INP が壊れる。
    """
    fixed = tchz_line(0, phase_key="Cu")
    expression = fixed.split("min =", 1)[1]

    released = fl._toggle_profile_names(_hist_with(fixed), ("u", "v", "w"), True)
    line = released.phase_terms["Cu"].peak_type
    assert _declared_bangs(line) == {
        "pku0_Cu": False, "pkv0_Cu": False, "pkw0_Cu": False,
        "pkz0_Cu": True, "pkx0_Cu": True, "pky0_Cu": True,
    }
    assert line.split("min =", 1)[1] == expression  # 式は一字も変わらない
    assert "!" not in _w_argument(line)

    frozen = fl._toggle_profile_names(released, ("u", "v", "w"), False)
    line = frozen.phase_terms["Cu"].peak_type
    assert line == fixed  # 往復で元に戻る (二重の ! も付かない)


def test_toggle_freezes_twice_without_double_bang():
    line = tchz_line(0, phase_key="Cu", refine=True)
    once = fl._toggle_profile_names(_hist_with(line), ("u",), False)
    twice = fl._toggle_profile_names(once, ("u",), False)
    assert twice.phase_terms["Cu"].peak_type == once.phase_terms["Cu"].peak_type
    assert "!!" not in twice.phase_terms["Cu"].peak_type


def test_carry_rewrites_the_w_value_but_keeps_its_floor():
    """持ち越し (#218) は ``w`` の値だけを差し替え、下限式はそのまま残る。"""
    line = tchz_line(0, phase_key="Cu", refine=True)
    text, placed = _apply_carried_values(line, {"pkw0_Cu": 0.0025, "pku0_Cu": -0.001})
    assert placed == {"pkw0_Cu", "pku0_Cu"}
    assert "pkw0_Cu, 0.0025 min =" in text
    assert "pku0_Cu, -0.001," in text
    assert text.split("min =", 1)[1] == line.split("min =", 1)[1]


def test_tchz_values_reads_the_declared_values_and_carried_overrides():
    line = tchz_line(0, {"u": 0.004, "v": -0.002, "w": 0.003}, phase_key="Cu")
    assert tchz_values(line) == {
        "u": 0.004, "v": -0.002, "w": 0.003, "z": 0.0, "x": 0.0, "y": 0.03,
    }
    assert tchz_values(line, {"pkw0_Cu": -0.5})["w"] == -0.5
    assert tchz_values("PV_Peak_Type(…)") is None


@pytest.mark.parametrize(
    ("uvwz", "expected"),
    [
        # 実 CeO2 (#291): 3–60° の全域で負
        ((-0.00501756531, 0.00245266447, -0.000222112365, 0.0), "negative"),
        ((0.004, -0.002, 0.003, 0.0), "positive"),
        # 範囲の中だけで負 (頂点が範囲内に落ちる): 端点だけを見ると見逃す
        ((1.0, -0.6, 0.08, 0.0), "negative"),
    ],
)
def test_gaussian_width_sq_min_over_range(uvwz, expected):
    u, v, w, z = uvwz
    minimum = tchz_gaussian_width_sq_min(u, v, w, z, (3.0, 60.0))
    grid = [math.tan(math.radians(t / 2)) for t in [3.0 + 0.01 * i for i in range(5701)]]
    brute = min(u * t * t + v * t + w + z * (1 + t * t) for t in grid)
    assert minimum == pytest.approx(brute, abs=1e-6)
    assert (minimum < 0) == (expected == "negative")


def test_engine_validity_fails_on_negative_gaussian_width(monkeypatch, synthetic_cif, synthetic_data):
    """★採用した TCHZ の幅² が測定範囲で負なら validity を落とす (下限を張れない部分解放の保険)。

    ``profile: ['U']`` のように w を凍結したまま u だけ動かすと、w の下限式は効かない
    (固定パラメータには min/max が掛からない)。そこで最後に採用した値を Python 側でも検める。
    """
    xye, prm = synthetic_data

    class _Run:
        def __init__(self, out_text):
            self.out_text = out_text
            self.results_text = "r_wp\t10.0\ngof\t1.5\n"
            self.stdout = ""

    def fake_run_tc(inp_text, **kwargs):
        # tc.exe の代わりに u を負へ動かした .out を返す (全域で幅² < 0)。
        out = re.sub(r"(pku\w*), [^,]+", r"\1, -0.5`_0.01", inp_text)
        return _Run(out)

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = eng.run_topas_rietveld(
        [HistogramSpec(data_path=str(xye), instrument_path=str(prm), radiation=Radiation.XRAY_LAB,
                       geometry=Geometry.BRAGG_BRENTANO, data_format="XYE")],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=(RefinementStage(label="u", flags={"profile": ["U"]}),),
        save_gpx=False,
    )
    failed = [c for c in result.validity.checks if not c[1]]
    assert any("ガウス幅" in c[0] for c in failed), result.validity.checks
    assert result.validity.passed is False


def test_engine_validity_passes_on_default_profile(monkeypatch, synthetic_cif, synthetic_data):
    """既定のプロファイル (u=v=0, w>0) では検査は合格 (偽陽性で全結果を落とさない)。"""
    xye, prm = synthetic_data

    class _Run:
        out_text = "r_wp 10.0\n"
        results_text = "r_wp\t10.0\ngof\t1.5\n"
        stdout = ""

    monkeypatch.setattr(eng, "run_tc", lambda inp_text, **kw: _Run())
    result = eng.run_topas_rietveld(
        [HistogramSpec(data_path=str(xye), instrument_path=str(prm), radiation=Radiation.XRAY_LAB,
                       geometry=Geometry.BRAGG_BRENTANO, data_format="XYE")],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=(RefinementStage(label="s", flags={"scale": True}),),
        save_gpx=False,
    )
    gauss = [c for c in result.validity.checks if "ガウス幅" in c[0]]
    assert gauss and all(c[1] for c in gauss), result.validity.checks


def _run_with_out(monkeypatch, synthetic_cif, histogram, rewrite, flags=None):
    """tc.exe の代わりに ``rewrite(inp_text)`` を .out として返して engine を 1 段回す。"""
    seen: list[str] = []

    class _Run:
        def __init__(self, out_text):
            self.out_text = out_text
            self.results_text = "r_wp\t10.0\ngof\t1.5\n"
            self.stdout = ""

    def fake_run_tc(inp_text, **kwargs):
        seen.append(inp_text)
        return _Run(rewrite(inp_text))

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = eng.run_topas_rietveld(
        [histogram],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=(RefinementStage(label="p", flags=flags or {"profile": True}),),
        save_gpx=False,
    )
    return result, seen


def _set_uvw(text: str, u: float, v: float, w: float) -> str:
    for key, value in (("u", u), ("v", v), ("w", w)):
        text = re.sub(rf"(pk{key}\w*), [-+0-9.eE]+", rf"\g<1>, {value!r}`_0.0001", text)
    return text


@pytest.mark.parametrize(("shortfall", "ok"), [(1e-10, True), (1e-5, False)])
def test_solution_pinned_on_the_floor_is_not_failed_by_rounding(
    monkeypatch, synthetic_cif, synthetic_data, shortfall, ok
):
    """★下限に張り付いた解 (真の最小 0) を、.out の丸めの端数で落とさない (相対の許容)。

    u=0.01, v=-0.004 の頂点は tanθ=0.2 (2θ≈22.6°, 観測範囲 20–40° の中)、そこでの幅² は
    w - v²/4u。w を床から 1e-10 だけ下げた値 (丸めの桁) は合格、1e-5 下げた値は不合格。
    """
    xye, prm = synthetic_data
    hist = HistogramSpec(data_path=str(xye), instrument_path=str(prm), radiation=Radiation.XRAY_LAB,
                         geometry=Geometry.BRAGG_BRENTANO, data_format="XYE")
    floor = 0.004**2 / (4 * 0.01)
    result, _ = _run_with_out(
        monkeypatch, synthetic_cif, hist, lambda t: _set_uvw(t, 0.01, -0.004, floor - shortfall)
    )
    gauss = [c for c in result.validity.checks if "ガウス幅" in c[0]]
    assert len(gauss) == 1 and gauss[0][1] is ok, gauss


@pytest.mark.parametrize(
    ("seed", "expected"),
    [
        ({"u": 0.004, "v": -0.002, "w": 0.003}, None),
        # 全域で負 → 符号反転 (Abs の下で同じピーク形)
        ({"u": -0.004, "v": 0.002, "w": -0.003},
         {"u": 0.004, "v": -0.002, "w": 0.003, "z": 0.0}),
        # 種に無い項 (w) も既定値 (0.003) ごと反転する — 種にある項だけ反転すると別の形になる
        ({"u": -1.0, "v": -0.5}, {"u": 1.0, "v": 0.5, "w": -0.003, "z": 0.0}),
    ],
)
def test_repair_tchz_seed_flips_an_all_negative_seed(seed, expected):
    repaired, note = repair_tchz_seed(seed, (8.0, 45.0))
    if expected is None:
        assert repaired == seed and note is None
    else:
        assert repaired == pytest.approx(expected) and note and "符号を反転" in note


def test_repair_tchz_seed_ignores_rounding_below_zero():
    """真の最小が 0 の種 (丸めで -1e-15 程度) を直さない・警告しない (毎フレームの空警告を防ぐ)。"""
    u, v = 0.01, -0.004
    seed = {"u": u, "v": v, "w": v * v / (4 * u) - 1e-15}
    repaired, note = repair_tchz_seed(seed, (20.0, 40.0))
    assert note is None and repaired == seed


def test_repair_tchz_seed_lifts_w_for_a_partly_negative_seed():
    seed = {"u": 1.0, "v": -0.6, "w": 0.08}  # 2θ 3–60° の中だけで負 (頂点 t=0.3)
    repaired, note = repair_tchz_seed(seed, (3.0, 60.0))
    assert note and "持ち上げ" in note
    assert repaired["u"] == 1.0 and repaired["v"] == -0.6 and repaired["w"] > 0.08
    assert tchz_gaussian_width_sq_min(
        repaired["u"], repaired["v"], repaired["w"], 0.0, (3.0, 60.0)
    ) == pytest.approx(0.0, abs=1e-12)


def test_negative_instrument_seed_is_repaired_and_reported(monkeypatch, synthetic_cif, synthetic_data, tmp_path):
    """★装置ファイルの U,V,W が範囲の全域で負なら、種を物理側へ直して validity の警告に載せる (#291)。

    直さないと、負の種は Abs のせいで物理的な解と同じだけ当てはまり、``profile`` 段の幅² ≥ 0 の
    解は出発点より悪くなって revert される (実 tc.exe で実測) — 負の値が残る。
    """
    xye, _ = synthetic_data
    prm = tmp_path / "neg.instprm"
    prm.write_text(
        "#GSAS-II instrument parameter file\nType:PXC\nBank:1.0\nLam:1.540600\nZero:0.0\n"
        "Polariz.:0.5\nU:-7.0\nV:3.5\nW:-5.0\nX:0\nY:0\n",
        encoding="ascii",
    )
    hist = HistogramSpec(data_path=str(xye), instrument_path=str(prm), radiation=Radiation.XRAY_LAB,
                         geometry=Geometry.BRAGG_BRENTANO, data_format="XYE")
    result, seen = _run_with_out(monkeypatch, synthetic_cif, hist, lambda t: t, {"scale": True})
    values = tchz_values(next(line for line in seen[0].splitlines() if "TCHZ_Peak_Type(" in line))
    assert values["u"] > 0 and values["v"] < 0 and values["w"] > 0, values
    assert any("種付け" in w and "符号を反転" in w for w in result.validity.warnings), (
        result.validity.warnings
    )
    gauss = [c for c in result.validity.checks if "ガウス幅" in c[0]]
    assert gauss and all(c[1] for c in gauss), gauss


# --------------------------------------------------------------------------- #292


@pytest.mark.parametrize("order", [10, 12, 16])
def test_preferred_orientation_order_above_8_is_refused_before_tc(order):
    """★tc.exe が異常終了する次数 (> 8) は段のフラグ検査で止める (段の revert に吸わせない)。"""
    with pytest.raises(UnsupportedStageFlagError, match="次数") as info:
        check_stage_flags(RefinementStage(label="po", flags={"preferred_orientation": order}), 1)
    assert "8" in str(info.value)


@pytest.mark.parametrize("order", [True, 2, 4, 6, 8])
def test_preferred_orientation_order_up_to_8_is_accepted(order):
    check_stage_flags(RefinementStage(label="po", flags={"preferred_orientation": order}), 1)


def test_order_limit_is_raised_before_tc_runs(monkeypatch, synthetic_cif, synthetic_data):
    """engine の入口で止まり、tc.exe (run_tc) は一度も呼ばれない。"""
    xye, prm = synthetic_data
    calls: list[str] = []
    monkeypatch.setattr(eng, "run_tc", lambda inp_text, **kw: calls.append(inp_text))
    with pytest.raises(UnsupportedStageFlagError):
        eng.run_topas_rietveld(
            [HistogramSpec(data_path=str(xye), instrument_path=str(prm),
                           radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
                           data_format="XYE")],
            [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
            recipe=(
                RefinementStage(label="s", flags={"scale": True}),
                RefinementStage(label="po", flags={"preferred_orientation": 10}),
            ),
            save_gpx=False,
        )
    assert calls == []


def test_failed_stage_is_reported_in_validity_warnings(monkeypatch, synthetic_cif, synthetic_data):
    """★tc.exe の失敗で revert した段を validity の警告に載せる (#292: 無言の revert)。

    以前は ``StageResult.revert_reason == "error"`` と note にしか残らず、系列 (insitu) や
    ③ が見る警告には何も出なかった。
    """
    xye, prm = synthetic_data

    class _Run:
        out_text = "r_wp 30.0\n"
        results_text = "r_wp\t30.0\ngof\t1.5\n"
        stdout = ""

    runs = iter([_Run(), TopasRunError("tc.exe が異常終了しました: Abnormal program termination.")])

    def fake_run_tc(inp_text, **kwargs):
        value = next(runs)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = eng.run_topas_rietveld(
        [HistogramSpec(data_path=str(xye), instrument_path=str(prm), radiation=Radiation.XRAY_LAB,
                       geometry=Geometry.BRAGG_BRENTANO, data_format="XYE")],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=(
            RefinementStage(label="S0", flags={"scale": True}),
            RefinementStage(label="S1", flags={"background": {"coeffs": 6}}),
        ),
        save_gpx=False,
    )
    assert result.stage_results[1].revert_reason == "error"
    joined = "\n".join(result.validity.warnings)
    assert "S1" in joined and "Abnormal program termination" in joined, result.validity.warnings


def test_non_finite_stage_is_reported_in_validity_warnings(
    monkeypatch, synthetic_cif, synthetic_data
):
    """tc.exe は完走したが Rwp が有限でない (例外にならない) 段も、警告に載せる (#292)。"""
    xye, prm = synthetic_data

    class _Run:
        def __init__(self, rwp):
            self.out_text = f"r_wp {rwp}\n"
            self.results_text = f"r_wp\t{rwp}\ngof\t1.5\n"
            self.stdout = ""

    runs = iter([_Run("30.0"), _Run("nan")])
    monkeypatch.setattr(eng, "run_tc", lambda inp_text, **kw: next(runs))
    result = eng.run_topas_rietveld(
        [HistogramSpec(data_path=str(xye), instrument_path=str(prm), radiation=Radiation.XRAY_LAB,
                       geometry=Geometry.BRAGG_BRENTANO, data_format="XYE")],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=(
            RefinementStage(label="S0", flags={"scale": True}),
            RefinementStage(label="S1", flags={"background": {"coeffs": 6}}),
        ),
        save_gpx=False,
    )
    assert result.stage_results[1].revert_reason == "non_finite", result.stage_results
    assert any("S1" in w and "non_finite" in w for w in result.validity.warnings), (
        result.validity.warnings
    )
