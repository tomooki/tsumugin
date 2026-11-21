"""#294: TOPAS 経路の結果に GSAS 経路なら入る値を載せる。

- ``exported_cifs``: 精密化値 (結果に載せた格子・座標・占有率・Uiso) から相ごとの CIF を書く
- ``hist_profile``: TCHZ の u,v,w,x,y を **GSAS の U,V,W,X,Y (GSAS の単位)** へ戻し、軸発散
  (``Simple_Axial_Model``) も載せる。TOPAS の x/y と GSAS の X/Y は**名前が入れ替わる**
- ``fit_pattern_paths``: Ycalc と相ごとの寄与を書いたファイル (ヒストグラム順)

スタブ経路は tc.exe を呼ばず、INP から ``.out``・``results.txt``・出力ファイルを模す。
実 tc.exe の検算は ``-m topas`` (実データが無ければ skip)。
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from tsumugin.autorietveld.cif_normalize import read_structure_cif
from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)
from tsumugin.topas import engine as eng
from tsumugin.topas.instrument import (
    GSAS_SIGMA_TO_TCHZ,
    gsas_cw_profile_to_tchz,
    tchz_to_gsas_cw_profile,
)
from tsumugin.topas.parse import named_refined_esds_from_out
from tsumugin.topas.result_export import _FIT_COLUMNS, OWN_CIF_MARK

# ---------------------------------------------------------------- 換算と読み取り (純関数)


def test_tchz_to_gsas_inverts_the_seed_conversion_and_swaps_x_and_y():
    """GSAS → TCHZ の換算の逆。**X/Y は入れ替わる** (GSAS の X = TOPAS の y)。"""
    gsas = {"U": 2.0, "V": -1.5, "W": 3.0, "X": 1.2, "Y": 4.5}
    back = tchz_to_gsas_cw_profile(gsas_cw_profile_to_tchz(gsas))
    assert back == pytest.approx(gsas)
    # 入れ替わりの向きを固定する (往復だけでは両方向の取り違えを見逃す)
    assert tchz_to_gsas_cw_profile({"x": 0.03}) == pytest.approx({"Y": 3.0})
    assert tchz_to_gsas_cw_profile({"y": 0.02}) == pytest.approx({"X": 2.0})
    assert tchz_to_gsas_cw_profile({"w": GSAS_SIGMA_TO_TCHZ}) == pytest.approx({"W": 1.0})


def test_tchz_to_gsas_drops_z_which_has_no_gsas_counterpart():
    """TOPAS の z (ガウスの 1/cos²θ 項) は GSAS の Z (ローレンツの定数項) と別物 — 写さない。"""
    assert tchz_to_gsas_cw_profile({"z": 0.5, "u": 0.0}) == {"U": 0.0}


def test_named_refined_esds_reads_the_esd_of_refined_values_only():
    out = (
        "r_wp 8.1\n"
        "   prm ze0 -0.0124`_0.00041 min -0.5 max 0.5\n"
        "   Simple_Axial_Model(axial_h0, 9.62`_0.054)\n"
        "   TCHZ_Peak_Type(pku0_P, 0.0012`_0.0008, pkv0_P,-0.0022`_0.0015, !pkz0_P, 0.0, "
        "pkx0_P, 0.08`, pky0_P, 0.006`_0.01)\n"
        "   MVW( 1213.0, 318.8`_0.005, mvw_wt_P  100.000`_0.000)\n"
        "C_matrix_normalized\n{\n pku0_P 1.0`_9\n}\n"
    )
    esds = named_refined_esds_from_out(out)
    assert esds["ze0"] == pytest.approx(0.00041)
    assert esds["axial_h0"] == pytest.approx(0.054)
    assert esds["pku0_P"] == pytest.approx(0.0008)
    assert esds["pkv0_P"] == pytest.approx(0.0015)
    assert esds["pkx0_P"] is None, "do_errors 無しの値 (esd 無し) に esd を捏造した"
    assert "pkz0_P" not in esds, "固定値 (!) を精密化値と読んだ"
    assert "mvw_wt_P" not in esds, "MVW の報告値をパラメータと読んだ"


def test_an_msvc_non_finite_esd_is_not_read_as_one():
    """tc.exe (MSVC) の ``1.#QNAN`` / ``1.#INF`` の先頭 ``1`` を esd 1.0 と読まない (`_LIMIT_` は従来どおり)。"""
    esds = named_refined_esds_from_out(
        "r_wp 8\n pku0_P 0.0123`_1.#QNAN0 pkv0_P 0.5`_0.01 ze0 -0.012`_0.0004_LIMIT_MIN_-0.5\n"
    )
    assert esds == {"pku0_P": None, "pkv0_P": 0.01, "ze0": 0.0004}


def test_an_exactly_zero_esd_is_not_a_determined_value():
    """``value`_0`` (境界張り付き・縮退) を「誤差 0 で決まった」と読まない (esd は >0 / None)。"""
    esds = named_refined_esds_from_out("r_wp 8\n pkw0_P 0.0021`_0 pku0_P 0.001`_0.0\n")
    assert esds == {"pkw0_P": None, "pku0_P": None}


# ---------------------------------------------------------------- 偽の tc.exe


#: 前の run がこの書き手で書いたファイルの中身 (先頭行の印で自分のファイルと分かる)
_OWN_CIF = OWN_CIF_MARK + "\ndata_PbSO4\n"
_OWN_FIT = "#" + "\t".join(_FIT_COLUMNS) + "\tycalc[PbSO4]\n"


def _previous(name: str) -> str:
    """前の run が書いた ``name`` の中身 (この書き手の印付き)。印の形でない名前は利用者のメモ。"""
    if name.endswith(".cif"):
        return _OWN_CIF
    if name.startswith("fit_h"):
        return _OWN_FIT
    return "user notes"


def _hist(data: "tuple[Path, Path]") -> HistogramSpec:
    return HistogramSpec(
        data_path=str(data[0]), instrument_path=str(data[1]),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="XYE",
    )


def _fake_out(inp_text: str, rwp: float, refined: "dict[str, float]") -> str:
    """``.out`` = 精密化値を ``value`_esd`` で埋めた INP (`test_engine._topas_like_out` と同じ)。"""
    text = inp_text
    for name, value in refined.items():
        text = re.sub(
            rf"(?<![\w!])({re.escape(name)})([ \t]*,[ \t]*|[ \t]+)"
            r"([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)",
            lambda m, v=value: f"{m.group(1)}{m.group(2)}{v!r}`_0.001",
            text,
        )
    return f"r_p 1.0 r_wp {rwp} r_exp 5.0 gof 1.5\n" + text


_OUT_CALL = re.compile(r'Out\(\s*([A-Za-z_]\w*)\s*,\s*"([^"]*)"\s*(?:,\s*"([^"]*)"\s*)?\)')
_NUM = r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?"


def _fake_results(out_text: str, rwp: float) -> str:
    """``Out()`` を ``.out`` の宣言値で評価する (`test_engine._topas_like_results` と同じ)。"""
    lines = [f"r_wp\t{rwp}", "gof\t1.5"]
    for name, fmt, esd_fmt in _OUT_CALL.findall(out_text):
        if name.startswith("mvw_"):
            continue
        found = re.search(
            rf"(?<![\w!.])!?{re.escape(name)}(?:[ \t]*,[ \t]*|[ \t]+)({_NUM})(?:`_({_NUM}))?",
            out_text,
        )
        if found is None:
            continue
        record = fmt.replace("%.8f", f"{float(found.group(1)):.8f}", 1)
        if esd_fmt:
            esd = float(found.group(2)) if found.group(2) else 0.0
            record += esd_fmt.replace("%.8f", f"{esd:.8f}", 1)
        lines.append(record.replace("\\t", "\t").replace("\\n", "\n").rstrip("\n"))
    lines.append("wt_frac\tPbSO4\t100.0\t0.0")
    return "\n".join(lines) + "\n"


_XDD_OUT = re.compile(r'xdd_out\s+"([^"]+)"')
_PHASE_OUT = re.compile(r'phase_out_X\s+"([^"]+)"')


def _write_pattern_outputs(inp_text: str, workdir: Path, scale: float) -> None:
    """INP が要求した ``xdd_out`` / ``phase_out_X`` のファイルを、実 tc.exe の書式で書く。

    相の寄与は全点を覆わない (実 tc.exe も相の x 範囲だけを書く) — 先頭 2 点を欠く。
    ``scale`` は段ごとに値を変え、どの段のファイルが残ったかを見分ける印にする。
    """
    points = [(i, 20.0 + 0.5 * i) for i in range(6)]
    for name in _XDD_OUT.findall(inp_text):
        rows = [
            f"{i}\t{x:.6f}\t{100.0 + i:.6f}\t{scale * (90.0 + i):.6f}\t{0.01:.10g} "
            for i, x in points
        ]
        (workdir / name).write_text("\n".join(rows) + "\n", encoding="ascii")
    for name in _PHASE_OUT.findall(inp_text):
        rows = [f"{i}\t{x:.6f}\t{scale * (40.0 + i):.6f} " for i, x in points[2:]]
        (workdir / name).write_text("\n".join(rows) + "\n", encoding="ascii")


@pytest.fixture()
def fake_tc(monkeypatch):
    """段ごとに (rwp, 精密化値) を仕込み、受け取った INP と作業ディレクトリを記録する偽 tc.exe。"""
    seen: list[str] = []

    def make(script):
        it = iter(script)

        def fake_run_tc(inp_text, *, workdir, basename="refine", **kwargs):
            rwp, refined = next(it)
            seen.append(inp_text)
            if rwp is None:
                from tsumugin.errors import TopasRunError

                raise TopasRunError("Abnormal program termination.")
            _write_pattern_outputs(inp_text, Path(workdir), scale=float(len(seen)))
            out_text = _fake_out(inp_text, rwp, refined)

            class R:
                pass

            run = R()
            run.out_text = out_text
            run.results_text = _fake_results(out_text, rwp)
            run.stdout = ""
            return run

        monkeypatch.setattr(eng, "run_tc", fake_run_tc)
        return seen

    return make


_PROFILE_STAGES = (
    RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
    RefinementStage(label="S1", flags={"profile": True, "profile_lorentzian": True}),
    RefinementStage(label="S2", flags={"profile_asymmetry": True, "displacement": True}),
)

_PROFILE_REFINED = {
    "pku0_PbSO4": 0.0012, "pkv0_PbSO4": -0.0022, "pkw0_PbSO4": 0.0031,
    "pkx0_PbSO4": 0.0838, "pky0_PbSO4": 0.0064,
}


def _run(data, cif, tmp_path, **kwargs):
    return eng.run_topas_rietveld(
        [_hist(data)],
        [PhaseSpec(structure_path=str(cif), phase_name="PbSO4")],
        keep_project=str(tmp_path / "proj"),
        **kwargs,
    )


# ---------------------------------------------------------------- hist_profile


def test_hist_profile_reports_tchz_in_gsas_vocabulary_and_units(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    fake_tc([
        (30.0, {}),
        (20.0, dict(_PROFILE_REFINED)),
        # 解放したままの TCHZ は S2 でも精密化される (実 tc.exe は値に印を付けて書き直す)
        (15.0, {**_PROFILE_REFINED, "axial_h0": 9.62, "ze0": -0.0124}),
    ])
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_PROFILE_STAGES)

    profile = result.hist_profile[0]
    expected = tchz_to_gsas_cw_profile({k: _PROFILE_REFINED[f"pk{k}0_PbSO4"] for k in "uvwxy"})
    for key in ("U", "V", "W", "X", "Y"):
        assert profile[key] == pytest.approx(expected[key]), key
    # 入れ替わりの向き: GSAS の X は TOPAS の y (1/cosθ 項)
    assert profile["X"] == pytest.approx(_PROFILE_REFINED["pky0_PbSO4"] * 100.0)
    assert profile["Y"] == pytest.approx(_PROFILE_REFINED["pkx0_PbSO4"] * 100.0)
    assert profile["Simple_Axial_Model"] == pytest.approx(9.62)
    assert profile["Zero"] == pytest.approx(-0.0124)
    assert "SH/L" not in profile, "TOPAS の軸発散 (mm) を GSAS の SH/L (無次元) と名乗った"


def test_hist_profile_refined_and_esd_follow_the_final_document(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """解放フラグは最終文書、esd は最後に受理した run の ``.out`` から (GSAS と同じ 2 状態)。"""
    fake_tc([
        (30.0, {}),
        (20.0, dict(_PROFILE_REFINED)),
        # 解放したままの TCHZ は S2 でも精密化される (実 tc.exe は esd を書き直す)
        (15.0, {**_PROFILE_REFINED, "axial_h0": 9.62, "ze0": -0.0124}),
    ])
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_PROFILE_STAGES)

    refined, esd = result.hist_profile_refined[0], result.hist_profile_esd[0]
    assert refined["U"] and refined["Y"] and refined["Zero"] and refined["Simple_Axial_Model"]
    assert esd["Zero"] == pytest.approx(0.001)
    assert esd["Simple_Axial_Model"] == pytest.approx(0.001)
    # 換算は線形なので esd も同じ係数で戻る (偽 .out は esd 0.001 を書く)
    assert esd["U"] == pytest.approx(0.001 / GSAS_SIGMA_TO_TCHZ)
    assert esd["X"] == pytest.approx(0.1)


def test_a_released_value_topas_did_not_report_finitely_is_nan_not_the_seed(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """解放した TCHZ の値が .out に有限で書かれていない (TOPAS が nan を書いた) とき、文書に残る
    種を「精密化値」と名乗らない — NaN (② では null)。"""
    fake_tc([(30.0, {}), (20.0, {k: v for k, v in _PROFILE_REFINED.items() if k != "pkw0_PbSO4"})])
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_PROFILE_STAGES[:2])
    profile = result.hist_profile[0]
    assert math.isnan(profile["W"])
    assert result.hist_profile_refined[0]["W"] is True
    # ② では null — 固定値へ渡すと「固定しない」と読まれるので警告でも知らせる
    assert any("h0.W" in w and "fixed_zero_deg" in w for w in result.validity.warnings)
    assert profile["U"] == pytest.approx(_PROFILE_REFINED["pku0_PbSO4"] / GSAS_SIGMA_TO_TCHZ)


def test_per_phase_profiles_carry_their_release_flags_and_esds(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """相で値が違うと相ごとの値は phase_profile にしか無い — 解放の印と esd も同じ配置で返す。"""
    fake_tc([(30.0, {}), (20.0, {"pku0_A": 0.001, "pku0_B": 0.004})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="A"),
         PhaseSpec(structure_path=str(synthetic_cif), phase_name="B")],
        recipe=_PROFILE_STAGES[:2], keep_project=str(tmp_path / "proj"),
    )
    assert result.phase_profile_refined["A"]["h0"]["U"] is True
    assert result.phase_profile_esd["A"]["h0"]["U"] == pytest.approx(0.001 / GSAS_SIGMA_TO_TCHZ)
    # claims にも相ごとの値として載る (hist_profile に U が無い多相で、値が claims から消えない)
    from tsumugin.claims.build import base_claims

    claims = base_claims(result)
    assert "profile:A.h0.U" in claims and "profile:B.h0.U" in claims
    assert "profile:hist0.U" not in claims


def test_exported_cifs_are_readable_by_others_not_owner_only(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """一時ファイルを mkstemp (0600) で作ると移した CIF も 0600 になる — 普通に作って umask に従う。"""
    import os
    import stat

    fake_tc([(30.0, {})])
    out_dir = tmp_path / "cifs"
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES[:1],
                  export_cif_dir=str(out_dir))
    probe = out_dir / "probe.txt"
    probe.write_text("x", encoding="ascii")  # この環境で普通に作ったファイルの権限
    mode = stat.S_IMODE(os.stat(result.exported_cifs["PbSO4"]).st_mode)
    assert mode == stat.S_IMODE(os.stat(probe).st_mode)


def test_a_diverged_crystallite_size_is_nan_not_the_seed(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """結晶子サイズも同じ: 解放したのに .out に有限値が無ければ、残った種を系列の固定値として渡さない。"""
    fake_tc([(30.0, {}), (20.0, {"strl_PbSO4_h0": 0.01})])  # csl は有限値が書かれていない
    result = _run(
        synthetic_data, synthetic_cif, tmp_path,
        recipe=(_STRUCTURE_STAGES[0], RefinementStage(label="S1", flags={"size_strain": True})),
    )
    assert math.isnan(result.crystallite_size_nm["PbSO4"]["h0"])


def test_multi_phase_profiles_go_per_phase_whatever_their_values():
    """置き場所は相の数で決まる: 多相は値が一致していても (発散で NaN でも) phase_profile に載る —
    値で置き場所を変えると、同じモデルの 2 つの fit で同じ量が別のキーに入り組にできない。"""
    from tsumugin.topas.inp import (
        Param,
        PhaseHistogramTerms,
        TopasDocument,
        TopasHistogram,
        TopasPhase,
    )
    from tsumugin.topas.instrument import tchz_line
    from tsumugin.topas.result_export import profile_maps

    cell = {"a": Param(5.0)}
    line = tchz_line(0, {"u": 0.01}, refine=True, phase_key="S")  # 同じ名前 = 共有の形
    doc = TopasDocument(
        histograms=(TopasHistogram(
            data_path="d.xye",
            phase_terms={"A": PhaseHistogramTerms(peak_type=line),
                         "B": PhaseHistogramTerms(peak_type=line)},
        ),),
        phases=(
            TopasPhase(phase_name="A", space_group="Pm-3m", cell=cell),
            TopasPhase(phase_name="B", space_group="Pm-3m", cell=cell),
        ),
        carried_values={"pku0_S": 0.02},  # 受理した段の .out から持ち越した値 (`topas.carry`)
    )
    # u だけ有限の精密化値、他の解放した項は .out に有限値が無い (nan)
    profiles = profile_maps(doc, named_refined_esds_from_out("r_wp 5\n pku0_S 0.02`_0.001\n"))
    assert "U" not in profiles.hist_profile[0]
    for phase in ("A", "B"):
        assert profiles.phase_profile[phase]["h0"]["U"] == pytest.approx(0.02 / GSAS_SIGMA_TO_TCHZ)
        assert math.isnan(profiles.phase_profile[phase]["h0"]["W"])


def test_diverged_orientation_coefficients_are_warned_too():
    """選択配向の係数が発散 (nan) しても、ゼロ点・サイズと同じく固定値へ渡さないよう警告する。"""
    from tsumugin.topas.result_export import ProfileMaps

    empty = ProfileMaps((), (), (), {}, {}, {})
    warnings = eng._diverged_value_warnings(
        empty, {}, {"P": {"h0": {"order": 4, "coefficients": {"y20": float("nan"), "y40": 0.1}}}}
    )
    assert warnings and "P.h0.preferred_orientation.y20" in warnings[0]
    assert "fixed_preferred_orientation" in warnings[0]


def test_a_value_that_diverged_and_was_frozen_later_is_still_nan(
    synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """発散した値は、後の段で凍結 (``!``) されても「固定した値」ではない — NaN と警告のまま。
    (凍結すると「解放していない」に見えるので、最後の run だけを見ると種が固定値として渡る)"""
    calls: list[str] = []

    def fake_run_tc(inp_text, *, workdir, basename="refine", **kwargs):
        calls.append(inp_text)
        out_text = _fake_out(inp_text, 30.0 - len(calls), {})
        if len(calls) == 2:  # displacement 段: ze0 が発散
            out_text = re.sub(r"prm ze0 \S+", "prm ze0 -nan(ind)`", out_text)

        class R:
            pass

        run = R()
        run.out_text, run.results_text, run.stdout = out_text, _fake_results(out_text, 20.0), ""
        return run

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = _run(
        synthetic_data, synthetic_cif, tmp_path,
        recipe=(
            RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
            RefinementStage(label="S1", flags={"displacement": True}),
            RefinementStage(label="S2", flags={"cell": True, "freeze_others": ["cell"]}),
        ),
    )
    assert not any(s.reverted for s in result.stage_results)
    assert result.hist_profile_refined[0]["Zero"] is False  # 最後は凍結されている
    assert math.isnan(result.hist_profile[0]["Zero"]), "発散した後に凍結した値を固定値と名乗った"
    assert any("h0.Zero" in w for w in result.validity.warnings)


def test_a_phase_with_a_diverged_structure_value_gets_no_refined_cif(
    synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """座標が発散した相の CIF を、出発値のまま「精密化後」と名乗って書かない (警告と ledger に理由)。"""
    from tsumugin.store import Ledger

    calls: list[str] = []

    def fake_run_tc(inp_text, *, workdir, basename="refine", **kwargs):
        calls.append(inp_text)
        out_text = _fake_out(inp_text, 30.0 - len(calls), {"PbSO4_Pb_x": 0.19})
        if len(calls) == 2:  # 座標段: Pb の x が発散
            out_text = out_text.replace("PbSO4_Pb_x 0.19`_0.001", "PbSO4_Pb_x -nan(ind)`")

        class R:
            pass

        run = R()
        run.out_text, run.results_text, run.stdout = out_text, _fake_results(out_text, 20.0), ""
        return run

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    ledger = Ledger()
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES, ledger=ledger)
    assert "PbSO4" not in result.exported_cifs
    assert any("PbSO4_Pb_x" in w for w in result.validity.warnings)
    # 理由: 発散した値は NaN (有限でない) か、最後の run で記録ごと落ちて揃わない — どちらも台帳に残る
    assert any(
        e.kind == "m12_cif_export_error" and e.payload["phase"] == "PbSO4"
        and ("発散" in e.payload["error"] or "揃わない" in e.payload["error"])
        for e in ledger.entries
    )


def test_a_coordinate_that_diverged_and_was_frozen_is_nan_and_the_old_cif_is_removed(
    synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """座標が発散し後の段で凍結されても、結果の座標は NaN (凍結した記録の値を精密化値と名乗らない)。
    同じ成果物の前の run の refined_<相>.cif も、新しい INP/.out の横に残さない。"""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "refined_PbSO4.cif").write_text(_OWN_CIF, encoding="utf-8")
    calls: list[str] = []

    def fake_run_tc(inp_text, *, workdir, basename="refine", **kwargs):
        calls.append(inp_text)
        out_text = _fake_out(inp_text, 30.0 - len(calls), {"PbSO4_Pb_x": 0.19})
        if len(calls) == 2:
            out_text = out_text.replace("PbSO4_Pb_x 0.19`_0.001", "PbSO4_Pb_x -nan(ind)`")

        class R:
            pass

        run = R()
        run.out_text, run.results_text, run.stdout = out_text, _fake_results(out_text, 20.0), ""
        return run

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=(
            *_STRUCTURE_STAGES,
            RefinementStage(label="S2", flags={"cell": True, "freeze_others": ["cell"]}),
        ),
        keep_project=str(project),
    )
    assert not any(s.reverted for s in result.stage_results)
    assert math.isnan(result.atom_coords["PbSO4"]["Pb"][0])
    assert not math.isnan(result.atom_coords["PbSO4"]["Pb"][2])
    assert "PbSO4" not in result.exported_cifs
    assert not (project / "refined_PbSO4.cif").exists(), "前の run の CIF が残った"


def test_values_that_depend_on_a_diverged_group_tie_or_reference_are_nan():
    """発散した名前に**依存する**値も NaN: 混合占有の組の全員・結束した座標の従属軸・参照の格子軸。"""
    from tsumugin.site_symmetry import CoordTie
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase, TopasSite

    phase = TopasPhase(
        phase_name="P", space_group="Pm-3m",
        cell={"a": Param(5.0), "b": Param.reference("Get(a)"), "c": Param.reference("Get(a)")},
        sites=(
            TopasSite("A1", "Fe", Param(0.1), Param(0.1), Param(0.3),
                      coord_ties=(CoordTie("y", "x", 1.0, 0.0),)),
            TopasSite("A2", "Al", Param(0.1), Param(0.1), Param(0.3)),
        ),
        mixed_occupancy_groups=(("A1", "A2"),),
    )
    doc = TopasDocument(histograms=(TopasHistogram(data_path="d.xye"),), phases=(phase,))
    cells = {"P": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}
    coords = {"P": {"A1": (0.1, 0.1, 0.3), "A2": (0.1, 0.1, 0.3)}}
    occupancy = {"P": {"A1": 0.6, "A2": 0.4}}
    uiso = {"P": {"A1": 0.01, "A2": 0.01}}
    eng._blank_diverged_structure(
        doc, {"P_a", "P_occ_g0", "P_A1_x"}, cells, coords, occupancy, uiso
    )
    assert all(math.isnan(v) for v in cells["P"][:3]) and cells["P"][3] == 90.0
    assert all(math.isnan(v) for v in occupancy["P"].values()), "組の全員が発散した変数で決まる"
    assert math.isnan(coords["P"]["A1"][0]) and math.isnan(coords["P"]["A1"][1]), "従属軸 y = x"
    assert coords["P"]["A1"][2] == 0.3 and coords["P"]["A2"] == (0.1, 0.1, 0.3)
    assert uiso == {"P": {"A1": 0.01, "A2": 0.01}}


def test_a_run_with_no_accepted_stage_removes_its_stale_project_files(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """受理した段が無い run は、同じ成果物の前の run の refined_<相>.cif / fit_h<i>.txt を消す。"""
    project = tmp_path / "proj"
    project.mkdir()
    for name in ("refined_PbSO4.cif", "fit_h0.txt"):
        (project / name).write_text(_previous(name), encoding="utf-8")
    fake_tc([(None, {})])
    eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert not (project / "refined_PbSO4.cif").exists()
    assert not (project / "fit_h0.txt").exists()


def test_a_rerun_removes_stale_extra_histograms_and_cifs_it_did_not_write_into_the_project(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """joint → 単一の回し直しの fit_h1.txt と、CIF を export_cif_dir へ書いた run の成果物内 CIF を消す。"""
    project = tmp_path / "proj"
    project.mkdir()
    for name in ("refined_PbSO4.cif", "refined_PbSO4-1.cif", "fit_h1.txt", "user_notes.txt"):
        (project / name).write_text(_previous(name), encoding="utf-8")
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4"),
         PhaseSpec(structure_path=str(synthetic_cif), phase_name="pbso4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
        export_cif_dir=str(tmp_path / "cifs"),
    )
    assert not (project / "fit_h1.txt").exists()
    assert (project / "fit_h0.txt").exists()
    assert not (project / "refined_PbSO4.cif").exists()
    assert not (project / "refined_PbSO4-1.cif").exists()
    assert (project / "user_notes.txt").exists()
    assert result.exported_cifs


def test_an_in_project_rerun_removes_stale_collision_names_of_its_phases(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """前の run の相どうしの衝突名 (refined_<相>-1.cif) は、この run が書かなければ消す。"""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "refined_PbSO4-1.cif").write_text(_OWN_CIF, encoding="utf-8")
    (project / "refined_Other.cif").write_text("not this run", encoding="ascii")
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert (project / "refined_PbSO4.cif").exists() and "PbSO4" in result.exported_cifs
    assert not (project / "refined_PbSO4-1.cif").exists()
    assert (project / "refined_Other.cif").exists(), "この run の相でない名前は消さない"


def test_a_diverged_scale_does_not_block_the_structure_cif(
    synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """尺度の発散は構造を変えない — 格子・座標が有限なら CIF は書く (警告は出す)。"""
    calls: list[str] = []

    def fake_run_tc(inp_text, *, workdir, basename="refine", **kwargs):
        calls.append(inp_text)
        out_text = _fake_out(inp_text, 30.0 - len(calls), {"PbSO4_scale_h0": 0.0002})
        if len(calls) == 2:
            out_text = out_text.replace("PbSO4_scale_h0 0.0002`_0.001", "PbSO4_scale_h0 -nan(ind)`")

        class R:
            pass

        run = R()
        run.out_text, run.results_text, run.stdout = out_text, _fake_results(out_text, 20.0), ""
        return run

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES)
    assert "PbSO4" in result.exported_cifs
    assert any("PbSO4_scale_h0" in w for w in result.validity.warnings)
    # 相分率は Scale の和で割った値・wt% も Scale から — 尺度が発散したら決まらない (null)
    assert all(math.isnan(v) for v in result.phase_fractions.values()) and result.phase_fractions
    assert all(math.isnan(v) for v in result.phase_weight_fractions.values())
    assert any("phase_fractions" in w for w in result.validity.warnings)


def test_a_phase_tc_wrote_no_file_for_is_warned_in_validity_too(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """相の寄与を 0 としてまとめた (強度が ycalc_nonphase に入る) ことを、図を読む人に見える所へ。"""
    fake_tc([(30.0, {})])
    monkeypatch.setattr(eng, "run_tc", _without_outputs(eng.run_tc, pattern="ycalc_*_p1.txt"))
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="Major"),
         PhaseSpec(structure_path=str(synthetic_cif), phase_name="Minor")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    assert any("計算パターン" in w and "Minor" in w for w in result.validity.warnings)


def test_a_po_block_that_diverges_on_first_expansion_is_warned(
    synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """係数が一度も展開されていない相で発散すると preferred_orientation に載らない — 黙らず警告する。"""
    def fake_run_tc(inp_text, *, workdir, basename="refine", **kwargs):
        out_text = _fake_out(inp_text, 20.0, {})
        out_text = re.sub(
            r"PO_Spherical_Harmonics\((\w+), 4\)",
            lambda m: f"PO_Spherical_Harmonics({m.group(1)}, 4 load sh_Cij_prm {{ "
            f"y00 !{m.group(1)}_c00 1.0 y20 {m.group(1)}_c20 -nan(ind)` }} )",
            out_text,
        )

        class R:
            pass

        run = R()
        run.out_text, run.results_text, run.stdout = out_text, _fake_results(out_text, 20.0), ""
        return run

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = _run(
        synthetic_data, synthetic_cif, tmp_path,
        recipe=(RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True,
                                                   "preferred_orientation": 4}),),
    )
    # 結果の欄には載らない (一度も展開されていない) が、発散したパラメータ名として警告に出る
    assert any("po_PbSO4_h0_c20" in w for w in result.validity.warnings)


def test_mcp_dict_turns_a_diverged_po_coefficient_into_null_not_a_json_error():
    import json

    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict
    from tsumugin.refine_loop.action import AnalysisInput

    result = AutoRietveldResult(
        stage_results=(), final_rwp=10.0, final_gof=1.0, refined_cells={},
        validity=ValidityReport(passed=True),
        preferred_orientation={"P": {"h0": {"order": 4, "coefficients": {"y20": float("nan")}}}},
    )
    payload = _result_to_dict(result, AnalysisInput(histograms=(), phases=()))
    json.dumps(payload, allow_nan=False)
    assert payload["preferred_orientation"]["P"]["h0"] == {"order": 4, "coefficients": {"y20": None}}


def test_cif_cells_come_only_from_this_fit_not_the_fallbacks():
    """`refined_cells` は記録の無い相・発散した軸を参照格子/出発値で埋める — CIF にはこの fit で
    TOPAS が返した格子の相だけを渡す。"""
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase
    from tsumugin.topas.parse import parse_records

    cubic = {"a": Param(5.0, name="A_a"), "b": Param(0.0, expression="Get(A_a)"),
             "c": Param(0.0, expression="Get(A_a)")}
    doc = TopasDocument(
        histograms=(TopasHistogram(data_path="d.xye"),),
        phases=(
            TopasPhase(phase_name="A", space_group="Pm-3m", cell=cubic),
            TopasPhase(phase_name="B", space_group="Pm-3m", cell={"a": Param(4.0, name="B_a")}),
        ),
    )
    records = parse_records("cell\tA\ta\t5.01\t0.001\ncell\tB\ta\tnan\t0.001\n")  # B は発散
    fallback = {"A": (5.01,) * 3 + (90.0,) * 3, "B": (4.0,) * 3 + (90.0,) * 3}
    assert set(eng._cells_from_this_fit(records, doc, fallback)) == {"A"}


def test_no_cif_when_no_stage_was_accepted(fake_tc, synthetic_cif, synthetic_data, tmp_path):
    fake_tc([(None, {})])
    result = _run(
        synthetic_data, synthetic_cif, tmp_path,
        recipe=(RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),),
    )
    assert dict(result.exported_cifs) == {}


def test_unrefined_profile_has_no_esd(fake_tc, synthetic_cif, synthetic_data, tmp_path):
    """プロファイルを解放しなかった解析: 値は種 (装置ファイル換算) のまま、esd は None。"""
    fake_tc([(30.0, {})])
    result = _run(
        synthetic_data, synthetic_cif, tmp_path,
        recipe=(RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),),
    )
    profile = result.hist_profile[0]
    assert {"U", "V", "W", "Y"} <= set(profile)
    assert result.hist_profile_refined[0]["U"] is False
    assert result.hist_profile_esd[0]["U"] is None


def test_multi_phase_profiles_that_differ_are_reported_per_phase_not_merged(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """TOPAS は相ごとに TCHZ を持つ (GSAS はヒストグラムに 1 つ)。相で値が違えば
    ``hist_profile`` に U..Y を載せない (どちらかを黙って選ばない) — 相ごとは ``phase_profile``。
    """
    fake_tc([
        (30.0, {}),
        (20.0, {"pku0_A": 0.001, "pku0_B": 0.004}),
    ])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [
            PhaseSpec(structure_path=str(synthetic_cif), phase_name="A"),
            PhaseSpec(structure_path=str(synthetic_cif), phase_name="B"),
        ],
        recipe=_PROFILE_STAGES[:2],
        keep_project=str(tmp_path / "proj"),
    )
    assert "U" not in result.hist_profile[0]
    assert "Zero" in result.hist_profile[0]
    per_phase = result.phase_profile
    assert per_phase["A"]["h0"]["U"] == pytest.approx(0.001 / GSAS_SIGMA_TO_TCHZ)
    assert per_phase["B"]["h0"]["U"] == pytest.approx(0.004 / GSAS_SIGMA_TO_TCHZ)


# ---------------------------------------------------------------- exported_cifs


_STRUCTURE_STAGES = (
    RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
    RefinementStage(label="S1", flags={"cell": True, "coords": True, "uiso": True}),
)


def test_refined_structure_is_exported_as_cif_in_the_project(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    fake_tc([
        (30.0, {}),
        (20.0, {"PbSO4_a": 8.4821, "PbSO4_Pb_x": 0.18790, "PbSO4_O1_z": 0.80123,
                "PbSO4_Pb_beq": 1.4958}),
    ])
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES)

    path = Path(result.exported_cifs["PbSO4"])
    assert path.is_file()
    assert path.parent == Path(result.project_path), "成果物 (プロジェクト) の外に書いた"
    structure = read_structure_cif(path)
    # 結果に載せた値と同じものが CIF に入る (結果と CIF が食い違わない)
    # 値は esd の桁に丸めて書かれる (偽 .out の esd = 0.001 → 小数 4 桁)
    assert structure.a == pytest.approx(result.refined_cells["PbSO4"][0], abs=1e-4)
    atoms = {atom.label: atom for atom in structure.atoms}
    assert atoms["Pb"].x == pytest.approx(0.18790, abs=1e-4)
    assert atoms["O1"].z == pytest.approx(0.80123, abs=1e-4)
    assert atoms["Pb"].uiso == pytest.approx(result.atom_uiso["PbSO4"]["Pb"], abs=1e-5)
    assert atoms["Pb"].type_symbol == "Pb"
    # 対称は入力 CIF のまま (P1 に展開しない)
    assert structure.spacegroup_hm.replace(" ", "") == "Pnma"
    assert len(structure.symops) == 4


def test_exported_cif_carries_the_standard_uncertainties(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """esd を伴わない精密化値は出版できない — 結果の esd を ``value(su)`` で CIF にも書く。"""
    fake_tc([(30.0, {}), (20.0, {"PbSO4_a": 8.4821, "PbSO4_Pb_x": 0.18790})])
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES)
    text = Path(result.exported_cifs["PbSO4"]).read_text(encoding="utf-8")
    # 偽 .out の esd は 0.001 → 先頭が 1 なので 2 桁の su
    assert "_cell_length_a 8.482100(1000)" in text  # 格子は従来の 6 桁以上 (su は同じ単位)
    pb = next(line for line in text.splitlines() if line.startswith("Pb "))
    assert "0.18790(100)" in pb  # 座標は常に 5 桁以上 (su は同じ単位)
    # 読み手は括弧を捨てて読む (往復できる)
    assert read_structure_cif(result.exported_cifs["PbSO4"]).a == pytest.approx(8.4821)
    # 決まりの悪い値も従来の桁で書く (占有率 0.04(30) を 0.0(3) = 原子なしにしない)
    from tsumugin.autorietveld.cif_normalize import _su_token

    assert _su_token(0.04, 0.3, min_decimals=4) == "0.0400(3000)"


def test_su_notation_follows_the_crystallographic_rule():
    from tsumugin.autorietveld.cif_normalize import _su_token

    assert _su_token(8.482064, 0.000074) == "8.48206(7)"   # 先頭 7 → 1 桁
    assert _su_token(8.482064, 0.00012) == "8.48206(12)"   # 先頭 1 → 2 桁
    assert _su_token(0.18790, 0.0004) == "0.1879(4)"
    assert _su_token(12.3, 2.5) == "12(3)"  # 四捨五入 (偶数丸めで不確かさを過小に書かない)
    assert _su_token(1.0, 6.5e-05) == "1.00000(7)"  # 2 進の floor(x+0.5) は (6) にする
    assert _su_token(1.0, 0.0195) == "1.00(2)"  # 丸めで 20 になったら 1 桁減らす
    assert _su_token(123.4, 25.0) == "123(25)"  # su ≥ 10 は整数の位
    assert _su_token(0.33337, 0.0003, min_decimals=5) == "0.33337(30)"  # 1/3 の近くは 5 桁
    assert _su_token(0.12345, 0.003, min_decimals=5) == "0.12345(300)"  # 座標は常に 5 桁以上
    assert _su_token(0.12345, 0.000195, min_decimals=5) == "0.12345(20)"
    assert _su_token(0.2512, 0.02, min_decimals=5) == "0.25120(2000)"  # 0.25(2) も 1/4 と読まれる
    assert _su_token(0.12502, 0.0003, min_decimals=5) == "0.12502(30)"  # 1/8 (Fd-3m の 32e 等)
    assert _su_token(0.4812, 0.3, min_decimals=5) == "0.48120(30000)"  # 0.5(3) と書かない
    assert _su_token(0.2502, 0.002, min_decimals=5) == "0.25020(200)"  # 0.250 は 1/4 と読まれる
    # 桁を足すのは**丸めた** su (正確な su から数え直して丸めの規則を消さない)
    assert _su_token(1.0, 0.0195, min_decimals=4) == "1.0000(200)"
    assert _su_token(1.0, 0.0125, min_decimals=4) == "1.0000(130)"
    # 1/3 の近くは su が大きくても 5 桁 (0.333(2) は SytSym が 1/3 と読み多重度が変わる)
    assert _su_token(0.3331, 0.002, min_decimals=5) == "0.33310(200)"
    assert _su_token(0.25, 0.0) is None  # 対称で厳密に固定 — 括弧を付けない
    assert _su_token(0.25, None) is None


def test_a_diverged_parameter_still_counts_as_a_varied_parameter():
    """発散した値は有限の値として読まないが、解放した母数の数 (BIC の罰) からは抜かない。"""
    out = (
        "r_p 1 r_wp 5 r_exp 4 gof 1.2\n"
        " prm ze0 -nan(ind)` min -1\n a P_a 8.48`_0.0001\n"
        " TCHZ_Peak_Type(pku0_P, 1.#QNAN0`, pkv0_P, 0.01`_0.001)\n"
        " bkg @  1.0`_0.1 -nan(ind)` 1.#QNAN0`\n"  # 名前の無い発散した係数も数える
    )
    _, _, n_params = eng._metrics(out, "")
    assert n_params == 7


def test_truncated_crt_spellings_and_macro_arguments_are_counted():
    """古い CRT の切り詰めた綴り (``-1.#IO``・``1.#J``) も非有限、``CS_L(-nan(ind)``` もマクロ名ごと
    1 字句と読まずに数える。"""
    from tsumugin.topas.parse import is_nonfinite_token, nonfinite_refined_count

    assert all(map(is_nonfinite_token, ["1.#QNB", "-1.#IO", "1.#J", "1.#R"]))
    assert not any(map(is_nonfinite_token, ["1.5", "info", "abc#x"]))
    assert nonfinite_refined_count("CS_L(-nan(ind)`) bkg @ 1` -1.#IO` 1.#J` x 0.1`") == 3


def test_msvc_non_finite_values_do_not_become_parameters():
    """``1.#QNAN0``` / ``-1.#IND00``` の一部を名前 (QNAN/IND0) や値 0.0・esd 1.0 と読まない。"""
    from tsumugin.topas.parse import named_refined_values_from_out, refined_values_from_out

    out = (
        "r_wp 5\n prm ze0 1.#QNAN0` min -1\n"
        " TCHZ_Peak_Type(pku0_P, -1.#IND00`_0.001, pkv0_P,-0.002`_0.0015)\n"
    )
    assert named_refined_values_from_out(out) == {"pkv0_P": -0.002}
    assert named_refined_esds_from_out(out) == {"pkv0_P": 0.0015}
    assert refined_values_from_out(out) == [(-0.002, 0.0015)]
    assert refined_values_from_out("pkv0_P, 0.002`_1.#QNAN0") == [(0.002, None)]


def test_an_accepted_run_with_an_empty_out_reports_released_values_as_diverged(
    synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """受理した run の .out が空 (書きかけ等) でも、解放した項を種の値のまま「精密化値」と名乗らない。"""
    def fake_run_tc(inp_text, *, workdir, basename="refine", **kwargs):
        class R:
            pass

        run = R()
        run.out_text = ""
        run.results_text = "r_wp\t20.0\ngof\t1.5\n"
        run.stdout = ""
        return run

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_PROFILE_STAGES[:2])
    assert math.isnan(result.hist_profile[0]["U"])


def test_publish_written_reports_the_move_failure_even_if_cleanup_cannot_remove_files(
    tmp_path, monkeypatch
):
    """移動も確保したファイル・一時ファイルの削除も掴まれて失敗するとき、元の (移動の) 例外を上げる。"""
    from tsumugin import gpxstore

    def locked_replace(source, target, attempts=5):
        raise PermissionError("move locked")

    def locked_unlink(self, missing_ok=False):
        raise PermissionError("unlink locked")

    monkeypatch.setattr(gpxstore, "replace_with_retry", locked_replace)
    monkeypatch.setattr(Path, "unlink", locked_unlink)
    with pytest.raises(PermissionError, match="move locked"):
        gpxstore.publish_written(
            lambda p: p.write_text("mine", encoding="ascii"), tmp_path, "X", ".cif"
        )


def test_export_cif_dir_writes_there_like_the_gsas_path(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """GSAS 経路と同じ引数名 ``export_cif_dir`` (消費側がバックエンドで呼び分けずに済む)。"""
    fake_tc([(30.0, {}), (20.0, {"PbSO4_a": 8.4821})])
    out_dir = tmp_path / "cifs"
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES,
                  export_cif_dir=str(out_dir))
    assert Path(result.exported_cifs["PbSO4"]).parent == out_dir
    assert Path(result.exported_cifs["PbSO4"]).is_file()


def test_nothing_is_exported_when_nothing_is_saved(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """保存しない解析 (opt-out) は消える一時ディレクトリを指すパスを返さない。"""
    fake_tc([(30.0, {}), (20.0, {"PbSO4_a": 8.4821})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES, save_gpx=False,
    )
    assert result.project_path == ""
    assert dict(result.exported_cifs) == {}
    assert result.fit_pattern_paths == ()


# ---------------------------------------------------------------- Ycalc (fit_pattern_paths)


def _read_fit(path: str) -> "tuple[list[str], list[list[float]]]":
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    header = lines[0].lstrip("#").split("\t")
    return header, [[float(v) for v in line.split("\t")] for line in lines[1:]]


def test_fit_pattern_has_obs_calc_and_each_phase(fake_tc, synthetic_cif, synthetic_data, tmp_path):
    fake_tc([(30.0, {}), (20.0, {"PbSO4_a": 8.4821})])
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES)

    (path,) = result.fit_pattern_paths
    assert Path(path).parent == Path(result.project_path)
    header, rows = _read_fit(path)
    assert header == ["x", "yobs", "ycalc", "ydiff", "weight", "ycalc_nonphase", "ycalc[PbSO4]"]
    assert len(rows) == 6
    x, yobs, ycalc, ydiff, weight, other, phase = rows[3]
    # 偽 tc は段の通し番号を倍率にする — 受理した最後の段 (2 回目の run) の値が残る
    assert ycalc == pytest.approx(2.0 * 93.0)
    assert ydiff == pytest.approx(yobs - ycalc)
    assert phase == pytest.approx(2.0 * 43.0)
    assert other == pytest.approx(ycalc - phase)
    # 相の x 範囲の外は寄与 0 (TOPAS は範囲外を書かない)
    assert rows[0][6] == 0.0


def test_fit_pattern_comes_from_the_last_accepted_stage_not_a_reverted_one(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    fake_tc([(30.0, {}), (20.0, {"PbSO4_a": 8.4821}), (25.0, {"PbSO4_a": 8.49})])
    stages = (*_STRUCTURE_STAGES, RefinementStage(label="S2", flags={"cell": True}))
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=stages)
    assert result.stage_results[-1].reverted
    _, rows = _read_fit(result.fit_pattern_paths[0])
    assert rows[3][2] == pytest.approx(2.0 * 93.0), "revert した段の Ycalc が残った"
    # 段ごとの生ファイルは成果物に残さない (系列 × 段 × 相でディスクを埋めない)
    leftovers = [p.name for p in Path(result.project_path).iterdir() if p.name.startswith("ycalc_")]
    assert leftovers == []


def test_pattern_outputs_do_not_capture_the_result_records(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """``phase_out_X`` / ``xdd_out`` の後ろの ``Out()`` はその出力のレコードとして**点ごとに**
    実行される (実 tc.exe で実測) — 出力の後で ``out "results.txt" append`` に戻す。"""
    seen = fake_tc([(30.0, {})])
    _run(
        synthetic_data, synthetic_cif, tmp_path,
        recipe=(RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),),
    )
    inp = seen[0]
    for match in _PHASE_OUT.finditer(inp):
        tail = inp[match.end():]
        next_out = re.search(r"\bOut\(|\bout\s+\"", tail)
        assert next_out is None or tail[next_out.start():].startswith('out "results.txt" append'), (
            "phase_out_X の後に results への切り替えなしで Out が続く"
        )


def test_a_file_error_on_the_patterns_does_not_drop_the_fit(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """ウイルス対策が生の出力を掴んでいる等の ``OSError`` で精密化を捨てない (CIF と同じ規律)。"""
    from tsumugin.store import Ledger

    from tsumugin.topas import result_export

    def locked(*_args):
        raise PermissionError("locked by another process")

    # 実際のまとめ処理の途中で落とす (後始末はまとめ処理自身の責務 — ここで残骸が無いことを見る)
    monkeypatch.setattr(result_export, "_read_rows", locked)
    fake_tc([(30.0, {}), (20.0, {"PbSO4_a": 8.4821})])
    ledger = Ledger()
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES, ledger=ledger)
    assert result.final_rwp == pytest.approx(20.0)
    assert result.fit_pattern_paths == (), "まとめられなかったのに Ycalc を名乗った"
    assert "PbSO4" in result.exported_cifs
    assert any(e.kind == "m12_fit_pattern_error" for e in ledger.entries)
    # 途中のファイルを成果物に残さない (別々の段のファイルが空の fit_pattern_paths の横に並ぶ)
    leftovers = [
        p.name for p in Path(result.project_path).iterdir()
        if p.name.startswith(("ycalc_", "fit_h"))
    ]
    assert leftovers == []


def test_rerunning_into_the_same_project_overwrites_the_cif_and_reports_only_this_run(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """同じ ``keep_project`` を回し直す: CIF は同じ名前で上書き (``-1`` を作らない)。結果の欄は
    この run のファイルだけを指す (前の run の ``fit_h1.txt`` は利用者のフォルダから消さないが、
    結果には載らない)。"""
    project = tmp_path / "proj"
    spec = PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")
    fake_tc([(30.0, {}), (30.0, {})])
    first = eng.run_topas_rietveld(
        [_hist(synthetic_data), _hist(synthetic_data)], [spec],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert len(first.fit_pattern_paths) == 2
    second = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [spec], recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert second.exported_cifs["PbSO4"] == first.exported_cifs["PbSO4"]
    assert sorted(p.name for p in project.glob("refined_*")) == ["refined_PbSO4.cif"]
    assert second.fit_pattern_paths == (str(project / "fit_h0.txt"),)


def test_phases_whose_names_fold_together_do_not_overwrite_each_other(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """大文字小文字だけが違う相名 (Windows は区別しない) でも、別の相の CIF を上書きしない。"""
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [
            PhaseSpec(structure_path=str(synthetic_cif), phase_name="Abc"),
            PhaseSpec(structure_path=str(synthetic_cif), phase_name="abc"),
        ],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    paths = {name: Path(path).name for name, path in result.exported_cifs.items()}
    assert paths == {"Abc": "refined_Abc.cif", "abc": "refined_abc-1.cif"}
    assert all(Path(path).is_file() for path in result.exported_cifs.values())


def test_a_failed_move_does_not_leave_an_empty_cif_under_the_real_name(tmp_path, monkeypatch):
    from tsumugin.gpxstore import publish_written

    def locked(self, target):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "replace", locked)
    with pytest.raises(PermissionError):
        publish_written(lambda p: p.write_text("mine", encoding="ascii"), tmp_path, "X", ".cif")
    assert not list(tmp_path.iterdir()), "確保した空ファイル・一時ファイルを残した"


def test_export_cif_dir_claims_a_name_another_writer_took_in_between(tmp_path):
    """名前は排他作成で原子的に確保する: 既に取られた名前 (並行する fit が先に確保した・壊れた
    シンボリックリンクのように存在確認では見えない名前) は上書きせず次の番号へ。"""
    from tsumugin.gpxstore import publish_written

    (tmp_path / "X.cif").write_text("other writer", encoding="ascii")
    (tmp_path / "X-1.cif").write_text("third writer", encoding="ascii")
    path = publish_written(lambda p: p.write_text("mine", encoding="ascii"), tmp_path, "X", ".cif")
    assert path.name == "X-2.cif"
    assert path.read_text(encoding="ascii") == "mine"
    assert (tmp_path / "X.cif").read_text(encoding="ascii") == "other writer"


def test_claim_unique_path_does_not_spin_on_a_name_exists_cannot_see(tmp_path, monkeypatch):
    """``exists()`` が偽でも作成が失敗する名前 (壊れたシンボリックリンク) で無限に回らない。"""
    from tsumugin.gpxstore import claim_unique_path

    blocked = tmp_path / "X.cif"
    real_open = open

    def guarded_open(path, mode="r", *args, **kwargs):
        if Path(path) == blocked and "x" in mode:
            raise FileExistsError(path)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", guarded_open)
    assert claim_unique_path(tmp_path, "X", ".cif").name == "X-1.cif"


def test_claim_skips_a_name_pending_deletion_but_gives_up_on_an_unwritable_folder(
    tmp_path, monkeypatch
):
    """Windows の削除待ちの名前 (PermissionError) は次の番号へ。全ての名前が拒まれる (書けない
    置き場所) なら際限なく回らずに上げる。"""
    from tsumugin import gpxstore

    pending = tmp_path / "X.cif"
    real_open = open

    def pending_open(path, mode="r", *args, **kwargs):
        if Path(path) == pending and "x" in mode:
            raise PermissionError(path)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", pending_open)
    assert gpxstore.claim_unique_path(tmp_path, "X", ".cif").name == "X-1.cif"

    def refused(path, mode="r", *args, **kwargs):
        if "x" in mode:
            raise PermissionError(path)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refused)
    with pytest.raises(PermissionError):
        gpxstore.claim_unique_path(tmp_path, "Y", ".cif")


def test_a_stage_whose_patterns_tc_did_not_write_is_recorded_not_silent(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """受理した段の出力が無い (tc.exe が書かなかった) とき、空の fit_pattern_paths の理由を残す。"""
    from tsumugin.store import Ledger

    seen = fake_tc([(30.0, {})])
    monkeypatch.setattr(eng, "run_tc", _without_outputs(eng.run_tc))
    ledger = Ledger()
    result = _run(synthetic_data, synthetic_cif, tmp_path,
                  recipe=_STRUCTURE_STAGES[:1], ledger=ledger)
    assert seen, "偽 tc.exe が呼ばれていない"
    assert result.fit_pattern_paths == ()
    errors = [e.payload for e in ledger.entries if e.kind == "m12_fit_pattern_error"]
    assert errors and "書いていません" in errors[0]["error"]


def test_a_phase_tc_wrote_no_file_for_contributes_zero_and_is_noted(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """範囲に計算点の無い少数相は tc.exe が相のファイルを書かないことがある — 1 相のために
    ヒストグラムの図を捨てず、その相の寄与 0 でまとめて事実を ledger に残す。"""
    from tsumugin.store import Ledger

    fake_tc([(30.0, {})])
    monkeypatch.setattr(eng, "run_tc", _without_outputs(eng.run_tc, pattern="ycalc_*_p1.txt"))
    ledger = Ledger()
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="Major"),
         PhaseSpec(structure_path=str(synthetic_cif), phase_name="Minor")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"), ledger=ledger,
    )
    (path,) = result.fit_pattern_paths
    header, rows = _read_fit(path)
    assert all(row[header.index("ycalc[Minor]")] == 0.0 for row in rows)
    assert any(row[header.index("ycalc[Major]")] > 0.0 for row in rows)
    notes = [e.payload for e in ledger.entries if e.kind == "m12_fit_pattern_note"]
    assert notes and "Minor" in notes[0]["notes"][0]


def test_no_zero_contribution_note_when_the_patterns_could_not_be_assembled(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """h0 の相ファイルが無く (寄与 0 の note)、h1 の xdd が無くてまとめに失敗 — 消えた図についての
    「寄与 0 でまとめました」を警告に残さない。"""
    def drop(run_tc):
        def wrapped(inp_text, *, workdir, **kwargs):
            run = run_tc(inp_text, workdir=workdir, **kwargs)
            for pattern in ("ycalc_*_h0_p0.txt", "ycalc_*_h1.txt"):
                for path in Path(workdir).glob(pattern):
                    path.unlink()
            return run
        return wrapped

    fake_tc([(30.0, {})])
    monkeypatch.setattr(eng, "run_tc", drop(eng.run_tc))
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data), _hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    assert result.fit_pattern_paths == ()
    assert not any("寄与 0" in w for w in result.validity.warnings)
    # まとめられなかった理由は出す (空の fit_pattern_paths を「保存しない解析」と取り違えさせない)
    assert any("計算パターンをまとめられません" in w for w in result.validity.warnings)


def test_an_export_cif_dir_left_empty_says_why(fake_tc, synthetic_cif, synthetic_data, tmp_path):
    """頼まれた export_cif_dir を受理した段が無いせいで空にしたら、理由を ledger に残す。"""
    from tsumugin.store import Ledger

    fake_tc([(None, {})])
    ledger = Ledger()
    result = _run(
        synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES[:1],
        export_cif_dir=str(tmp_path / "cifs"), ledger=ledger,
    )
    assert dict(result.exported_cifs) == {}
    assert any(e.kind == "m12_cif_export_error" for e in ledger.entries)


def _without_outputs(run_tc, pattern: str = "ycalc_*"):
    """偽 tc.exe の後で、書かれた計算パターンを消す (tc.exe が書かなかった状況を作る)。"""

    def wrapped(inp_text, *, workdir, **kwargs):
        run = run_tc(inp_text, workdir=workdir, **kwargs)
        for path in Path(workdir).glob(pattern):
            path.unlink()
        return run

    return wrapped


def test_phase_rows_on_another_grid_are_not_joined_to_the_observed_points(tmp_path):
    """相の寄与は点の番号で繋ぐ — 相の出力が別の格子を歩いていたら (X が合わない) 繋がずに上げる。"""
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase
    from tsumugin.topas.result_export import collect_pattern_outputs

    (tmp_path / "ycalc_s0_h0.txt").write_text("0\t20.0\t100\t90\t0.01\n", encoding="ascii")
    (tmp_path / "ycalc_s0_h0_p0.txt").write_text("0\t20.01\t40\n", encoding="ascii")
    doc = TopasDocument(
        histograms=(TopasHistogram(data_path="d.xye"),),
        phases=(TopasPhase(phase_name="A", space_group="P1", cell={"a": Param(5.0)}),),
    )
    with pytest.raises(ValueError, match="合いません"):
        collect_pattern_outputs(tmp_path, doc, 0)
    assert not list(tmp_path.glob("*.txt")), "途中の出力を残した"


def test_an_empty_phase_file_is_noted_like_a_missing_one(tmp_path):
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase
    from tsumugin.topas.result_export import collect_pattern_outputs

    (tmp_path / "ycalc_s0_h0.txt").write_text("0\t20.0\t100\t90\t0.01\n", encoding="ascii")
    (tmp_path / "ycalc_s0_h0_p0.txt").write_text("", encoding="ascii")
    doc = TopasDocument(
        histograms=(TopasHistogram(data_path="d.xye"),),
        phases=(TopasPhase(phase_name="A", space_group="P1", cell={"a": Param(5.0)}),),
    )
    notes: list[str] = []
    (path,) = collect_pattern_outputs(tmp_path, doc, 0, notes)
    assert notes and "'A'" in notes[0]


def test_an_unreadable_pattern_file_is_an_error_not_an_empty_figure(tmp_path):
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase
    from tsumugin.topas.result_export import collect_pattern_outputs

    (tmp_path / "ycalc_s0_h0.txt").write_text("garbled\n", encoding="ascii")
    doc = TopasDocument(
        histograms=(TopasHistogram(data_path="d.xye"),),
        phases=(TopasPhase(phase_name="A", space_group="P1", cell={"a": Param(5.0)}),),
    )
    with pytest.raises(ValueError, match="読める行"):
        collect_pattern_outputs(tmp_path, doc, 0)


def test_msvc_spellings_of_nan_are_read_as_nan(tmp_path):
    """tc.exe (MSVC printf) の ``-nan(ind)`` / ``1.#QNAN`` を読めない行として捨てない。"""
    from tsumugin.topas.result_export import _read_rows

    path = tmp_path / "p.txt"
    path.write_text(
        "0\t-nan(ind)\n1\t1.#QNAN\n2\t3.5\n3\tabc\n4\tinfo\n5\t1.#INF\n", encoding="ascii"
    )
    rows = _read_rows(path, 1)
    assert sorted(rows) == [0, 1, 2, 5], "'inf' を含むだけの壊れた字句 (info) を NaN と読んだ"
    assert math.isnan(rows[0][0]) and math.isnan(rows[1][0]) and rows[2][0] == 3.5


def test_non_finite_phase_values_stay_visible_not_moved_to_the_background(tmp_path):
    """発散した相の値 (nan) を「範囲外 = 0」と読んで背景の列へ移さない。"""
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase
    from tsumugin.topas.result_export import collect_pattern_outputs

    (tmp_path / "ycalc_s3_h0.txt").write_text(
        "0\t20.0\t100\t90\t0.01\n1\t20.5\t101\t91\t0.01\ninf\t21\t1\t1\t1\n", encoding="ascii"
    )
    (tmp_path / "ycalc_s3_h0_p0.txt").write_text("0\t20.0\tnan\n", encoding="ascii")
    (tmp_path / "ycalc_s1_h0.txt").write_text("0\t1\t1\t1\t1\n", encoding="ascii")  # 別の段
    doc = TopasDocument(
        histograms=(TopasHistogram(data_path="d.xye"),),
        phases=(TopasPhase(phase_name="A", space_group="P1", cell={"a": Param(5.0)}),),
    )
    (path,) = collect_pattern_outputs(tmp_path, doc, 3)
    assert not list(tmp_path.glob("ycalc_*")), "段の生の出力を残した (成果物の複製に乗る)"
    header, rows = _read_fit(path)
    assert len(rows) == 2, "点の番号が読めない行 (inf) で全体を落とした/拾った"
    assert math.isnan(rows[0][header.index("ycalc[A]")])
    assert math.isnan(rows[0][header.index("ycalc_nonphase")])
    assert rows[1][header.index("ycalc[A]")] == 0.0  # 範囲外は本当に 0


def test_joint_inp_returns_to_the_results_file_after_every_pattern_output(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """描画順の歯止め: どの出力行 (``xdd_out`` / ``phase_out_X``) の後でも、次の ``Out()`` より前に
    results への宣言 (``out "results.txt"`` か ``… append``) がある — 描画の順序が変わって記録が
    出力ファイルへ吸われたら、ここで落ちる (joint の第 2 ヒストグラムを含む)。"""
    seen = fake_tc([(30.0, {})])
    eng.run_topas_rietveld(
        [_hist(synthetic_data), _hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    inp = seen[0]
    assert inp.count("xdd_out") == 2 and inp.count("phase_out_X") == 2
    for match in re.finditer(r"\b(xdd_out|phase_out_X)\s+\"", inp):
        tail = inp[match.end():]
        next_out = re.search(r"\bOut\(", tail)
        if next_out is None:
            continue
        assert re.search(r'\bout\s+"results\.txt"', tail[: next_out.start()]), (
            f"{match.group(1)} の後の Out() が results へ戻らずに続く"
        )


def test_analyses_that_save_nothing_do_not_make_tc_write_patterns(
    fake_tc, synthetic_cif, synthetic_data
):
    seen = fake_tc([(30.0, {})])
    eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], save_gpx=False,
    )
    assert "xdd_out" not in seen[0] and "phase_out_X" not in seen[0]


def test_a_phase_without_tchz_keeps_the_others_out_of_hist_profile():
    """TCHZ を持たない相が 1 つでもあれば、残りの相の U..Y をヒストグラムの値と名乗らない。"""
    from tsumugin.topas.inp import (
        Param,
        PhaseHistogramTerms,
        TopasDocument,
        TopasHistogram,
        TopasPhase,
    )
    from tsumugin.topas.instrument import tchz_line
    from tsumugin.topas.result_export import profile_maps

    cell = {"a": Param(5.0)}
    doc = TopasDocument(
        histograms=(TopasHistogram(
            data_path="d.xye",
            phase_terms={
                "A": PhaseHistogramTerms(peak_type=tchz_line(0, {"u": 0.01}, phase_key="A")),
                "B": PhaseHistogramTerms(peak_type=None),
            },
        ),),
        phases=(
            TopasPhase(phase_name="A", space_group="Pm-3m", cell=cell),
            TopasPhase(phase_name="B", space_group="Pm-3m", cell=cell),
        ),
    )
    profiles = profile_maps(doc, None)
    assert "U" not in profiles.hist_profile[0]
    assert profiles.phase_profile["A"]["h0"]["U"] == pytest.approx(0.01 / GSAS_SIGMA_TO_TCHZ)
    assert "B" not in profiles.phase_profile


def test_no_cif_is_built_when_nothing_is_saved(
    fake_tc, synthetic_cif, synthetic_data, monkeypatch
):
    """保存しない解析は CIF を組まない (系列 × フレームで捨てるだけの I/O をしない)。"""
    calls = []
    monkeypatch.setattr(eng, "export_refined_cifs", lambda *a, **k: calls.append(a) or {})
    fake_tc([(30.0, {})])
    eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], save_gpx=False,
    )
    assert calls == []


def test_cif_is_written_from_the_structure_that_was_refined_not_a_re_read(
    synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """精密化の途中で入力 CIF が書き換えられても、精密化値は精密化に使った構造 (空間群・元素) と組む。"""
    import shutil

    cif = tmp_path / "in.cif"
    shutil.copyfile(synthetic_cif, cif)

    def fake_run_tc(inp_text, *, workdir, basename="refine", **kwargs):
        # 精密化の最中に誰か (cif_edit 等) が同じパスへ別の構造を書く
        cif.write_text(cif.read_text(encoding="ascii").replace("P n m a", "P 1"), encoding="ascii")
        out_text = _fake_out(inp_text, 20.0, {})

        class R:
            pass

        run = R()
        run.out_text, run.results_text, run.stdout = out_text, _fake_results(out_text, 20.0), ""
        return run

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    written = read_structure_cif(result.exported_cifs["PbSO4"])
    assert written.spacegroup_hm.replace(" ", "") == "Pnma"


def test_cif_carries_the_symops_topas_refined_with(fake_tc, tmp_path, synthetic_data, monkeypatch):
    """入力 CIF に対称操作が無ければ TOPAS は ``Sg/`` から補完して精密化する — CIF にも同じ操作を
    書く (H-M 名だけだと GSAS-II が非標準設定を標準設定へ正準化し座標と食い違う, #48)。"""
    from tsumugin.topas import symmetry

    ops = ("x,y,z", "-x,-y,-z")
    monkeypatch.setattr(symmetry, "ensure_symops", lambda sg, symops, **k: symops or ops)
    cif = tmp_path / "nosym.cif"
    cif.write_text(
        "data_x\n_cell_length_a 5\n_cell_length_b 6\n_cell_length_c 7\n"
        "_cell_angle_alpha 90\n_cell_angle_beta 95\n_cell_angle_gamma 90\n"
        "_symmetry_space_group_name_H-M 'P -1'\n"
        "loop_\n_atom_site_label\n_atom_site_type_symbol\n_atom_site_fract_x\n"
        "_atom_site_fract_y\n_atom_site_fract_z\n_atom_site_occupancy\n_atom_site_U_iso_or_equiv\n"
        "Pb Pb 0.1 0.2 0.3 1 0.01\n",
        encoding="ascii",
    )
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(cif), phase_name="X")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    assert read_structure_cif(result.exported_cifs["X"]).symops == ops


def test_export_cif_dir_names_files_like_the_gsas_path(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """既存ファイルを上書きせず ``-1`` を付ける (GSAS の ``export_cif_dir`` と同じ名前)。"""
    out_dir = tmp_path / "cifs"
    out_dir.mkdir()
    (out_dir / "PbSO4.cif").write_text("old", encoding="ascii")
    fake_tc([(30.0, {})])
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES[:1],
                  export_cif_dir=str(out_dir))
    assert Path(result.exported_cifs["PbSO4"]).name == "PbSO4-1.cif"
    assert (out_dir / "PbSO4.cif").read_text(encoding="ascii") == "old"


def test_no_accepted_stage_leaves_no_fit_pattern(fake_tc, synthetic_cif, synthetic_data, tmp_path):
    fake_tc([(None, {})])
    result = _run(
        synthetic_data, synthetic_cif, tmp_path,
        recipe=(RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),),
    )
    assert not math.isfinite(result.final_rwp)
    assert result.fit_pattern_paths == ()


# ---------------------------------------------------------------- ② への到達


def test_mcp_result_dict_carries_the_new_fields(fake_tc, synthetic_cif, synthetic_data, tmp_path):
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    fake_tc([(30.0, {}), (20.0, dict(_PROFILE_REFINED))])
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_PROFILE_STAGES[:2])

    from tsumugin.refine_loop.action import AnalysisInput

    payload = _result_to_dict(result, AnalysisInput(histograms=(), phases=()))
    assert payload["exported_cifs"] == dict(result.exported_cifs)
    assert payload["fit_pattern_paths"] == list(result.fit_pattern_paths)
    assert payload["hist_profile"][0]["U"] == pytest.approx(result.hist_profile[0]["U"])
    # 単相は hist_profile にだけ載る (phase_profile には同じ値を二重に置かない)
    assert payload["phase_profile"] == {}
    assert payload["hist_profile_refined"][0]["U"] is True
    assert payload["hist_profile_esd"][0]["U"] == pytest.approx(result.hist_profile_esd[0]["U"])
    import json

    json.dumps(payload, allow_nan=False)


# ---------------------------------------------------------------- 実 tc.exe


_DATA = Path("docs/benchmark/testdata")
_real = pytest.mark.skipif(
    not (_DATA / "PBSO4.XRA").is_file(), reason="実データ (gitignore 対象) が無い"
)


@pytest.fixture(scope="module")
def real_pbso4(tmp_path_factory):
    project = tmp_path_factory.mktemp("pbso4-export") / "proj"
    result = eng.run_topas_rietveld(
        [HistogramSpec(
            data_path=str(_DATA / "PBSO4.XRA"), instrument_path=str(_DATA / "INST_XRY.PRM"),
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
        )],
        [PhaseSpec(structure_path=str(_DATA / "PbSO4-Wyckoff.cif"), phase_name="PbSO4")],
        keep_project=str(project),
    )
    accepted = [i for i, s in enumerate(result.stage_results) if not s.reverted]
    out_text = (project / f"stage{accepted[-1]}.out").read_text(encoding="utf-8")
    return result, out_text


def _out_value(out_text: str, name: str) -> float:
    match = re.search(rf"(?<![\w!]){re.escape(name)}[ \t]*,?[ \t]*({_NUM})`", out_text)
    assert match, name
    return float(match.group(1))


@pytest.mark.topas
@_real
def test_real_profile_matches_the_out_file(real_pbso4):
    result, out_text = real_pbso4
    profile = result.hist_profile[0]
    tchz = {k: _out_value(out_text, f"pk{k}0_PbSO4") for k in "uvwxy"}
    assert {k: profile[k] for k in "UVWXY"} == pytest.approx(tchz_to_gsas_cw_profile(tchz))
    assert profile["Simple_Axial_Model"] == pytest.approx(_out_value(out_text, "axial_h0"))
    assert profile["Zero"] == pytest.approx(_out_value(out_text, "ze0"))


@pytest.mark.topas
@_real
def test_real_cif_matches_the_out_file(real_pbso4):
    result, out_text = real_pbso4
    structure = read_structure_cif(result.exported_cifs["PbSO4"])
    # CIF は value(su) で書く — 値は esd の桁に丸まるので、.out との差は esd 以内
    cell_esd = result.cell_esd["PbSO4"]
    assert structure.a == pytest.approx(_out_value(out_text, "PbSO4_a"), abs=cell_esd[0])
    assert structure.c == pytest.approx(_out_value(out_text, "PbSO4_c"), abs=cell_esd[2])
    atoms = {atom.label: atom for atom in structure.atoms}
    assert atoms["O3"].y == pytest.approx(
        _out_value(out_text, "PbSO4_O3_y"), abs=result.atom_coord_esd["PbSO4"]["O3"][1]
    )
    assert atoms["Pb"].uiso == pytest.approx(
        _out_value(out_text, "PbSO4_Pb_beq") / (8 * math.pi**2),
        abs=result.atom_uiso_esd["PbSO4"]["Pb"],
    )
    text = Path(result.exported_cifs["PbSO4"]).read_text(encoding="utf-8")
    assert "_cell_length_a 8.48" in text and "(" in text.split("_cell_length_a")[1].split()[0]


_M7 = _DATA / "m7" / "cwcombined"


@pytest.mark.topas
@pytest.mark.skipif(
    not (_M7 / "PBSO4.CWN").is_file(), reason="M7 実データ (gitignore 対象) が無い"
)
def test_real_joint_writes_one_fit_pattern_per_histogram_and_keeps_the_records(tmp_path):
    """joint (X 線 + 中性子): 第 2 ヒストグラムの ``xdd_out`` の後ろの ``Out()`` (ヒストグラム別
    Rwp・ε) が results.txt に戻ること、ヒストグラムごとに Ycalc とプロファイルが出ること。"""
    result = eng.run_topas_rietveld(
        [
            HistogramSpec(
                data_path=str(_M7 / "PBSO4.XRA"), instrument_path=str(_M7 / "INST_XRY.PRM"),
                radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, temperature=295.0,
            ),
            HistogramSpec(
                data_path=str(_M7 / "PBSO4.CWN"), instrument_path=str(_M7 / "inst_d1a.prm"),
                radiation=Radiation.NEUTRON_CW, geometry=Geometry.DEBYE_SCHERRER, temperature=10.0,
            ),
        ],
        [PhaseSpec(structure_path=str(_DATA / "PbSO4-Wyckoff.cif"), phase_name="PbSO4")],
        keep_project=str(tmp_path / "proj"),
    )
    assert len(result.histogram_rwp) == 2, "第 2 ヒストグラムの Rwp レコードが出力に吸われた"
    assert set(result.cell_strain.get("PbSO4", {})) == {"a_h1", "b_h1", "c_h1"}
    assert len(result.fit_pattern_paths) == 2
    for index, path in enumerate(result.fit_pattern_paths):
        header, rows = _read_fit(path)
        col = {name: i for i, name in enumerate(header)}
        num = sum(r[col["weight"]] * (r[col["yobs"]] - r[col["ycalc"]]) ** 2 for r in rows)
        den = sum(r[col["weight"]] * r[col["yobs"]] ** 2 for r in rows)
        assert 100.0 * math.sqrt(num / den) == pytest.approx(
            result.histogram_rwp[index], rel=2e-3
        ), index
    assert len(result.hist_profile) == 2
    assert all({"U", "V", "W"} <= set(profile) for profile in result.hist_profile)


@pytest.mark.topas
@_real
def test_real_fit_pattern_reproduces_the_final_rwp(real_pbso4):
    """書いた Ycalc から Rwp を計算し直すと結果の final_rwp に一致する (別の段の Ycalc でない)。"""
    result, _ = real_pbso4
    header, rows = _read_fit(result.fit_pattern_paths[0])
    col = {name: i for i, name in enumerate(header)}
    num = sum(r[col["weight"]] * (r[col["yobs"]] - r[col["ycalc"]]) ** 2 for r in rows)
    den = sum(r[col["weight"]] * r[col["yobs"]] ** 2 for r in rows)
    assert 100.0 * math.sqrt(num / den) == pytest.approx(result.final_rwp, rel=2e-3)
    phase = [r[col["ycalc[PbSO4]"]] for r in rows]
    assert max(phase) > 0.0
    assert all(r[col["ycalc_nonphase"]] == pytest.approx(r[col["ycalc"]] - r[col["ycalc[PbSO4]"]],
                                                         abs=2e-6) for r in rows)


def test_diverged_cell_strain_and_entry_displacement_are_nan_and_named():
    """発散した ε と入射面の変位 s₀ は、後で凍結して Out が有限の種を書いても NaN (#294)。"""
    from types import SimpleNamespace

    from tsumugin.topas.cell_layers import cell_displacement_name

    eps = SimpleNamespace(name="eps_P_a_h0")
    doc = SimpleNamespace(histograms=(
        SimpleNamespace(phase_terms={"P": SimpleNamespace(cell_strain={"a": eps})}),
    ))
    strain, strain_esd = {"P": {"a_h0": 1e-4}}, {"P": {"a_h0": 1e-5}}
    displacement, displacement_esd, lost = eng._blank_diverged_offsets(
        doc, {"eps_P_a_h0", cell_displacement_name(0)},
        strain, strain_esd, (0.12,), (0.01,),
    )
    assert math.isnan(strain["P"]["a_h0"]) and "a_h0" not in strain_esd["P"]
    assert math.isnan(displacement[0]) and displacement_esd == (None,)
    assert sorted(lost) == ["P.cell_strain.a_h0", "h0.cell_displacement_mm"]
    # 発散が無ければ触らない
    strain2 = {"P": {"a_h0": 1e-4}}
    assert eng._blank_diverged_offsets(doc, set(), strain2, {}, (0.1,), (None,)) == ((0.1,), (None,), [])
    assert strain2["P"]["a_h0"] == 1e-4


def test_a_non_finite_value_never_reaches_the_cif(synthetic_cif, tmp_path):
    """持ち主の判定 (名前) が取りこぼした発散でも、nan を CIF に書かず相を断る。"""
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase, TopasSite
    from tsumugin.topas.result_export import export_refined_cifs

    phase = TopasPhase(
        phase_name="P", space_group="Pm-3m",
        cell={"a": Param(5.0), "b": Param.reference("Get(a)"), "c": Param.reference("Get(a)")},
        sites=(TopasSite("A1", "Fe", Param(0.1), Param(0.1), Param(0.3)),),
    )
    doc = TopasDocument(histograms=(TopasHistogram(data_path="d.xye"),), phases=(phase,))
    spec = PhaseSpec(structure_path=str(synthetic_cif), phase_name="P")
    common = dict(
        atom_occupancy={"P": {"A1": 1.0}}, atom_uiso={"P": {"A1": 0.01}},
    )
    finite_cell = {"P": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}
    assert export_refined_cifs(
        str(tmp_path / "a"), [spec], doc, refined_cells=finite_cell,
        atom_coords={"P": {"A1": (math.nan, 0.1, 0.3)}}, **common,
    ) == {}
    assert export_refined_cifs(
        str(tmp_path / "b"), [spec], doc, refined_cells={"P": (math.nan, 5.0, 5.0, 90.0, 90.0, 90.0)},
        atom_coords={"P": {"A1": (0.1, 0.1, 0.3)}}, **common,
    ) == {}
    # 対照: 有限なら書く
    assert "P" in export_refined_cifs(
        str(tmp_path / "c"), [spec], doc, refined_cells=finite_cell,
        atom_coords={"P": {"A1": (0.1, 0.1, 0.3)}}, **common,
    )


def test_esds_of_diverged_values_are_dropped_and_reference_expressions_are_followed():
    """NaN にした値の esd は None (値 null と esd 0.0/正の矛盾を作らない)。参照の式も発散した名前を辿る。"""
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase, TopasSite

    phase = TopasPhase(
        phase_name="P", space_group="Pm-3m",
        cell={"a": Param(5.0), "b": Param.reference("Get(a)"), "c": Param.reference("Get(a)")},
        sites=(
            TopasSite("A1", "Fe", Param(0.1), Param(0.1), Param(0.3)),
            TopasSite("A2", "Al", Param(0.1), Param(0.1), Param(0.3),
                      occupancy=Param.reference("1 - P_A1_occ")),
        ),
    )
    doc = TopasDocument(histograms=(TopasHistogram(data_path="d.xye"),), phases=(phase,))
    cells = {"P": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}
    coords = {"P": {"A1": (0.1, 0.1, 0.3), "A2": (0.1, 0.1, 0.3)}}
    occupancy = {"P": {"A1": 0.6, "A2": 0.4}}
    uiso = {"P": {"A1": 0.01, "A2": 0.01}}
    eng._blank_diverged_structure(doc, {"P_A1_occ", "P_a"}, cells, coords, occupancy, uiso)
    assert math.isnan(occupancy["P"]["A2"]), "参照の式 1 - P_A1_occ"
    cell_esd = {"P": (0.001, 0.001, 0.001, 0.0, 0.0, 0.0)}
    coord_esd = {"P": {"A1": (0.01, 0.01, 0.01), "A2": (0.01, 0.01, 0.01)}}
    occ_esd = {"P": {"A1": 0.02, "A2": 0.02}}
    uiso_esd = {"P": {"A1": 0.001, "A2": 0.001}}
    eng._drop_esds_of_nan(cells, cell_esd, coords, coord_esd, occupancy, occ_esd, uiso, uiso_esd)
    assert cell_esd["P"] == (None, None, None, 0.0, 0.0, 0.0)
    assert occ_esd["P"] == {"A1": None, "A2": None}
    assert uiso_esd == {"P": {"A1": 0.001, "A2": 0.001}}
    assert coord_esd["P"]["A1"] == (0.01, 0.01, 0.01)


def test_a_null_cell_axis_from_layer_2_does_not_crash_the_reconstruction():
    """② は発散した格子の軸を null で返す — propose_next_actions の復元が float(None) で落ちない。"""
    from tsumugin.mcp.rietveld_tools import _result_from_dict

    result = _result_from_dict({"refined_cells": {"P": [None, 5.0, 5.0, 90.0, 90.0, 90.0]}})
    assert math.isnan(result.refined_cells["P"][0]) and result.refined_cells["P"][1] == 5.0


def test_a_rerun_keeps_user_files_that_only_share_the_name(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """keep_project に利用者が置いた同名のファイル (印が無い) は、この run が書かなくても消さない。"""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "fit_h1.txt").write_text("exported from another program", encoding="ascii")
    (project / "refined_PbSO4.cif").write_text("data_mine\n_cell_length_a 8.48\n", encoding="ascii")
    fake_tc([(None, {})])
    eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert (project / "fit_h1.txt").exists()
    assert (project / "refined_PbSO4.cif").exists()


def test_the_refined_cif_starts_with_the_writer_mark(fake_tc, synthetic_cif, synthetic_data, tmp_path):
    from tsumugin.topas.result_export import is_own_output

    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    assert is_own_output(result.exported_cifs["PbSO4"])
    assert all(is_own_output(path) for path in result.fit_pattern_paths)


def test_a_non_finite_fixed_zero_point_is_rejected_up_front():
    """発散したゼロ点 (NaN) を系列の固定値に渡すと全フレームが ``th2_offset = nan;`` で落ちる — 入口で断る。"""
    with pytest.raises(ValueError, match="fixed_zero_deg"):
        HistogramSpec(data_path="d.xye", instrument_path="i.prm", radiation=Radiation.XRAY_LAB,
                      geometry=Geometry.BRAGG_BRENTANO, fixed_zero_deg=float("nan"))


def test_a_diverged_strain_whose_record_was_dropped_is_still_null():
    """最後の run で発散した ε は記録ごと落ちる — 欠け (キー無し) でなく発散 (NaN → null) として載せる。"""
    from types import SimpleNamespace

    doc = SimpleNamespace(histograms=(
        SimpleNamespace(phase_terms={"P": SimpleNamespace(cell_strain={"a": SimpleNamespace(name="eps_P_a_h0")})}),
    ))
    strain: dict = {}
    _, _, lost = eng._blank_diverged_offsets(doc, {"eps_P_a_h0"}, strain, {}, (None,), (None,))
    assert math.isnan(strain["P"]["a_h0"]) and lost == ["P.cell_strain.a_h0"]


def test_a_rerun_removes_own_cifs_of_phases_it_no_longer_has_and_never_overwrites_user_cifs(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """相を減らした回し直しは前の run の refined_<消えた相>.cif (印付き) を消す。利用者の同名 CIF は上書きしない。"""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "refined_Gone.cif").write_text(_OWN_CIF, encoding="utf-8")
    (project / "refined_PbSO4.cif").write_text("data_mine\n", encoding="ascii")
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert not (project / "refined_Gone.cif").exists()
    assert (project / "refined_PbSO4.cif").read_text(encoding="ascii") == "data_mine\n"
    assert Path(result.exported_cifs["PbSO4"]).name == "refined_PbSO4-1.cif"


def test_stale_outputs_compare_full_paths_and_need_the_writer_mark(tmp_path):
    """別の場所へ書いた同名の CIF で成果物の中の古い CIF を守らない。印の無いファイルは返さない。"""
    from tsumugin.topas.result_export import stale_outputs

    project = tmp_path / "proj"
    project.mkdir()
    (project / "refined_x.cif").write_text(_OWN_CIF, encoding="utf-8")
    (project / "fit_h0.txt").write_text(_OWN_FIT, encoding="utf-8")
    (project / "fit_h1.txt").write_text("someone else's", encoding="ascii")
    (project / "notes.cif").write_text(_OWN_CIF, encoding="utf-8")
    elsewhere = tmp_path / "cifs" / "refined_x.cif"
    stale = stale_outputs(project, [elsewhere, project / "fit_h0.txt"])
    assert [p.name for p in stale] == ["refined_x.cif"]


def test_an_explicitly_named_parameter_is_followed_when_it_diverges():
    """描画は明示の ``Param.name`` を使う — 発散の照合も同じ名前で (名前の付け方を写さない)。"""
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase, TopasSite

    phase = TopasPhase(
        phase_name="P", space_group="P1",
        cell={"a": Param(5.0, name="my_a"), "b": Param(5.0), "c": Param(5.0),
              "al": Param(90.0), "be": Param(90.0), "ga": Param(90.0)},
        sites=(TopasSite("A1", "Fe", Param(0.1, name="my_x"), Param(0.1), Param(0.3)),),
    )
    doc = TopasDocument(histograms=(TopasHistogram(data_path="d.xye"),), phases=(phase,))
    cells = {"P": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}
    coords = {"P": {"A1": (0.1, 0.1, 0.3)}}
    eng._blank_diverged_structure(doc, {"my_a", "my_x"}, cells, coords, {}, {})
    assert math.isnan(cells["P"][0]) and cells["P"][1] == 5.0
    assert math.isnan(coords["P"]["A1"][0]) and coords["P"]["A1"][1] == 0.1


def test_a_missing_scale_record_leaves_every_fraction_undetermined(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """名前で分からない欠け (式の尺度の値が非有限で scale_val が落ちた) でも、残りの相で和 1 に割り直さない。"""
    fake_tc([(30.0, {})])
    run_tc = eng.run_tc

    def drop_minor_scale(inp_text, *, workdir, **kwargs):
        run = run_tc(inp_text, workdir=workdir, **kwargs)
        run.results_text = "".join(
            line for line in run.results_text.splitlines(keepends=True)
            if not (line.startswith("scale_val") and "Minor" in line)
            and not (line.startswith("wt_frac") and "Minor" in line)
        )
        return run

    monkeypatch.setattr(eng, "run_tc", drop_minor_scale)
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="Major"),
         PhaseSpec(structure_path=str(synthetic_cif), phase_name="Minor")],
        recipe=_STRUCTURE_STAGES[:1],
    )
    assert set(result.phase_fractions) == {"Major", "Minor"}
    assert all(math.isnan(v) for v in result.phase_fractions.values())


def test_the_zero_contribution_note_needs_a_returned_pattern(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """保存に失敗して計算パターンを返さないなら、「寄与 0 でまとめた」と警告しない (無いファイルを指す)。"""
    fake_tc([(30.0, {})])
    monkeypatch.setattr(eng, "run_tc", _without_outputs(eng.run_tc, pattern="ycalc_*_p1.txt"))
    monkeypatch.setattr(eng, "_save_project_artifact", lambda *a, **k: "")
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="Major"),
         PhaseSpec(structure_path=str(synthetic_cif), phase_name="Minor")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    assert result.fit_pattern_paths == ()
    assert not any("計算パターン" in w for w in result.validity.warnings)


def test_phase_rows_that_cannot_be_matched_to_an_observed_point_are_refused():
    """観測に無い点・X が非有限の点は「同じ点」と確かめられない — 黙って飛ばすと相の強度が
    ycalc_nonphase へ移る。"""
    from tsumugin.topas.result_export import _check_same_grid

    pattern = {0: (10.0, 1.0, 1.0, 1.0), 1: (10.02, 1.0, 1.0, 1.0)}
    _check_same_grid(pattern, {0: (10.0, 0.5), 1: (10.02, 0.5)}, "p")  # 同じ点は通る
    with pytest.raises(ValueError, match="照合できません"):
        _check_same_grid(pattern, {0: (10.0, 0.5), 7: (10.14, 0.5)}, "p")
    with pytest.raises(ValueError, match="照合できません"):
        _check_same_grid(pattern, {0: (float("nan"), 0.5)}, "p")


def test_a_locked_previous_cif_moves_this_run_to_the_next_name(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """前の run の CIF が開かれていて置き換えられない (Windows のロック) なら次の名前へ書く —
    この相の CIF を失わない。"""
    import tsumugin.topas.result_export as result_export

    project = tmp_path / "proj"
    project.mkdir()
    (project / "refined_PbSO4.cif").write_text(_OWN_CIF, encoding="utf-8")
    real = result_export.publish_to

    def locked(write, target):
        if Path(target).name == "refined_PbSO4.cif":
            raise PermissionError("locked by a viewer")
        return real(write, target)

    monkeypatch.setattr(result_export, "publish_to", locked)
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert Path(result.exported_cifs["PbSO4"]).name == "refined_PbSO4-1.cif"


@pytest.mark.topas
@_real
def test_real_excluded_regions_keep_the_phase_columns_on_the_observed_grid(tmp_path):
    """実 tc.exe: ``exclude`` があっても xdd_out と phase_out_X は同じ点を書く (除いた範囲の点も両方に
    出る) — 相の列を点で繋ぐ照合 (`_check_same_grid`) が通り、計算パターンが返る。"""
    result = eng.run_topas_rietveld(
        [HistogramSpec(
            data_path=str(_DATA / "PBSO4.XRA"), instrument_path=str(_DATA / "INST_XRY.PRM"),
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
            excluded_regions=((40.0, 45.0), (100.0, 110.0)),
        )],
        [PhaseSpec(structure_path=str(_DATA / "PbSO4-Wyckoff.cif"), phase_name="PbSO4"),
         PhaseSpec(structure_path=str(_DATA / "PbSO4-Wyckoff.cif"), phase_name="Second")],
        recipe=(RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),),
        keep_project=str(tmp_path / "proj"),
    )
    (path,) = result.fit_pattern_paths
    header = Path(path).read_text(encoding="utf-8").splitlines()[0]
    assert header.endswith("ycalc[PbSO4]\tycalc[Second]")


def test_a_huge_su_is_written_not_fatal():
    """ほぼ決まらない値の巨大な esd (1e29) でも su を書く — 既定の 28 桁の十進では量子化が
    InvalidOperation になり相の CIF ごと失っていた。"""
    from tsumugin.autorietveld.cif_normalize import _su_token

    token = _su_token(0.25, 1.2e29, min_decimals=5)
    assert token is not None and token.startswith("0.25000(")


def test_values_that_diverge_in_the_last_run_stay_as_nan_not_missing():
    """最後の run で発散した値 (記録の値が ``-nan(ind)``) は NaN として残る — 欠け (キー無し) と
    見分けが付き、読み手ごとに発散の印を付け直さない (占有率・beq・重量分率・s₀)。"""
    from tsumugin.topas.cell_layers import cell_displacements_from_records
    from tsumugin.topas.parse import parse_records

    tab, nl = chr(9), chr(10)
    text = nl.join(tab.join(row) for row in (
        ("occ", "P", "O1", "-nan(ind)", "0.01"),
        ("beq", "P", "O1", "1.#QNAN0", "0.02"),
        ("wt_frac", "P", "-nan(ind)", "0.0"),
        ("cell_displacement", "h0", "-nan(ind)", "0.0"),
    )) + nl
    records = parse_records(text)
    occupancy, occupancy_esd = eng._atom_scalar_maps(records, "occ")
    beq, _ = eng._atom_scalar_maps(records, "beq")
    assert math.isnan(occupancy["P"]["O1"]) and occupancy_esd["P"]["O1"] is None
    assert math.isnan(beq["P"]["O1"])
    assert math.isnan(records.keyed["wt_frac"]["P"][0])
    from types import SimpleNamespace

    layered = SimpleNamespace(cell_layers=SimpleNamespace(entry_displacement_mm=0.1))
    values, esds = cell_displacements_from_records(records.keyed, 1, [layered])
    assert math.isnan(values[0]) and esds[0] is None


def test_a_nonfinite_scale_record_leaves_every_fraction_undetermined(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """式の尺度 (名前が .out の発散に出ない) の記録が非有限でも、全相の分率を NaN — 空 (未算出) にしない。"""
    fake_tc([(30.0, {})])
    run_tc = eng.run_tc
    tab = chr(9)

    def nan_minor_scale(inp_text, *, workdir, **kwargs):
        run = run_tc(inp_text, workdir=workdir, **kwargs)
        run.results_text = "".join(
            (tab.join(["scale_val", "Minor", "-nan(ind)", "0.0"]) + chr(10))
            if line.startswith("scale_val") and "Minor" in line else line
            for line in run.results_text.splitlines(keepends=True)
        )
        return run

    monkeypatch.setattr(eng, "run_tc", nan_minor_scale)
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="Major"),
         PhaseSpec(structure_path=str(synthetic_cif), phase_name="Minor")],
        recipe=_STRUCTURE_STAGES[:1],
    )
    assert set(result.phase_fractions) == {"Major", "Minor"}
    assert all(math.isnan(v) for v in result.phase_fractions.values())


def test_a_diverged_histogram_rwp_is_null_in_layer_2():
    """joint の xdd の内訳 Rwp が発散 (NaN) しても ② の応答を json.dumps(allow_nan=False) で落とさない。"""
    import json

    from tsumugin.autorietveld.model import AutoRietveldResult, ValidityReport
    from tsumugin.mcp.rietveld_tools import _result_to_dict

    result = AutoRietveldResult(
        stage_results=(), final_rwp=9.0, final_gof=1.2, refined_cells={},
        validity=ValidityReport(passed=True), histogram_rwp=(8.6, float("nan")),
    )
    from tsumugin.refine_loop.action import AnalysisInput

    payload = _result_to_dict(
        result, AnalysisInput(histograms=(), phases=(), background_coeffs=6, extra_stages=())
    )
    assert payload["histogram_rwp"] == [8.6, None]
    json.dumps(payload, allow_nan=False)


def test_nan_structure_fields_are_named_by_their_result_field():
    """発散の警告は構造の欄も結果の名前で名指す (TOPAS の prm 名だけだと ② の読み手がどの欄が null か
    引けない)。値で決める — 付け直した NaN も、最後の run で記録が NaN の値も。"""
    nan = float("nan")
    names = eng._nan_structure_fields(
        {"P": (5.0, nan, 5.0, 90.0, 90.0, 90.0)},
        {"P": {"O1": (0.1, nan, 0.3)}},
        {"P": {"O1": nan, "O2": 1.0}},
        {"P": {"O2": nan}},
    )
    assert names == ["P.cell.b", "P.O1.y", "P.O1.occ", "P.O2.uiso"]


def test_a_locked_previous_fit_pattern_does_not_lose_the_fit(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """前の run の fit_h0.txt が開かれていて (Windows のロック) 複製できなくても、明示の keep_project の
    精密化結果を捨てない。古いファイルをこの run の計算パターンと名乗らせない (中身で照合)。"""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "fit_h0.txt").write_text(_OWN_FIT + "1 2 3 4 5 6 7" + chr(10), encoding="utf-8")
    real_copy = eng.shutil.copyfile

    def locked_copy(src, dst, *args, **kwargs):
        if Path(dst).name == "fit_h0.txt":
            raise PermissionError("locked by a spreadsheet")
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(eng.shutil, "copyfile", locked_copy)
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert math.isfinite(result.final_rwp)
    assert result.fit_pattern_paths == ()


def test_export_failures_reach_validity_not_only_the_ledger(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """計算パターン・CIF を書けなかった理由は validity にも出す — 空の fit_pattern_paths / 欠けた
    exported_cifs を ② の読み手が「保存しない解析」と取り違えない。"""
    fake_tc([(30.0, {})])
    monkeypatch.setattr(eng, "collect_pattern_outputs",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("grid mismatch")))
    monkeypatch.setattr(eng, "export_refined_cifs",
                        lambda *a, failures=None, **k: (failures.append("PbSO4: boom") or {}))
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    assert result.fit_pattern_paths == () and result.exported_cifs == {}
    assert any("計算パターンをまとめられません" in w and "grid mismatch" in w for w in result.validity.warnings)
    assert any("CIF を書けません" in w and "PbSO4" in w for w in result.validity.warnings)


def test_a_partial_copy_failure_keeps_the_patterns_this_run_did_copy(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """一部の計算パターンが複製できず fit_pattern_paths が空でも、この run が複製できた fit_h0.txt を
    「前の run のもの」として消さない。"""
    project = tmp_path / "proj"
    project.mkdir()
    real_copy = eng.shutil.copyfile

    def locked_copy(src, dst, *args, **kwargs):
        if Path(dst).name == "fit_h1.txt":
            raise PermissionError("locked")
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(eng.shutil, "copyfile", locked_copy)
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data), _hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert result.fit_pattern_paths == ()
    assert (project / "fit_h0.txt").is_file(), "この run が複製した計算パターンを消した"


def test_a_user_file_with_the_pattern_name_is_not_overwritten(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """keep_project に利用者が置いた同名の fit_h0.txt (この書き手の印が無い) は上書きしない。"""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "fit_h0.txt").write_text("exported from another program", encoding="ascii")
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project),
    )
    assert (project / "fit_h0.txt").read_text(encoding="ascii") == "exported from another program"
    assert result.fit_pattern_paths == ()
    assert any("利用者の同名ファイル" in w for w in result.validity.warnings)


def test_a_requested_cif_export_without_an_accepted_stage_is_explained_in_validity(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """export_cif_dir を頼んだのに受理した段が無い — ledger が無くても validity に理由を残す。"""
    fake_tc([(None, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], export_cif_dir=str(tmp_path / "cifs"),
    )
    assert result.exported_cifs == {}
    assert any("受理した段が無い" in w for w in result.validity.warnings)


def test_nan_weight_fractions_with_finite_scales_are_named():
    """尺度は有限でも wt% が非有限 (MVW の胞体積の発散) なら、重量分率の欄を発散の警告に名指す。"""
    from tsumugin.topas.result_export import ProfileMaps

    warnings = eng._diverged_value_warnings(
        ProfileMaps((), (), (), {}, {}, {}), {}, {}, frozenset({"P_a"}), ["phase_weight_fractions"]
    )
    assert warnings and "phase_weight_fractions" in warnings[0]
