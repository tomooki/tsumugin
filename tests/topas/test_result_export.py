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


def test_an_exactly_zero_esd_is_not_a_determined_value():
    """``value`_0`` (境界張り付き・縮退) を「誤差 0 で決まった」と読まない (esd は >0 / None)。"""
    esds = named_refined_esds_from_out("r_wp 8\n pkw0_P 0.0021`_0 pku0_P 0.001`_0.0\n")
    assert esds == {"pkw0_P": None, "pku0_P": None}


# ---------------------------------------------------------------- 偽の tc.exe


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
        rows = [f"{i}\t{scale * (40.0 + i):.6f} " for i, _ in points[2:]]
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
        (15.0, {"axial_h0": 9.62, "ze0": -0.0124}),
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
    assert structure.a == pytest.approx(result.refined_cells["PbSO4"][0], abs=1e-6)
    atoms = {atom.label: atom for atom in structure.atoms}
    assert atoms["Pb"].x == pytest.approx(0.18790, abs=1e-5)
    assert atoms["O1"].z == pytest.approx(0.80123, abs=1e-5)
    assert atoms["Pb"].uiso == pytest.approx(result.atom_uiso["PbSO4"]["Pb"], abs=1e-5)
    assert atoms["Pb"].type_symbol == "Pb"
    # 対称は入力 CIF のまま (P1 に展開しない)
    assert structure.spacegroup_hm.replace(" ", "") == "Pnma"
    assert len(structure.symops) == 4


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

    def locked(*_args):
        raise PermissionError("locked by another process")

    monkeypatch.setattr(eng, "collect_pattern_outputs", locked)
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


def test_rerunning_into_the_same_project_leaves_no_file_of_the_previous_run(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """同じ ``keep_project`` を回し直す: CIF は同じ名前で上書き (``-1`` を作らない)、前の run の
    ``fit_h1.txt`` (今回はヒストグラム 1 本) も残さない — 新しい INP/.out の横で別の fit を名乗る。"""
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
    assert sorted(p.name for p in project.glob("fit_h*")) == ["fit_h0.txt"]


def test_export_cif_dir_claims_a_name_another_writer_took_in_between(tmp_path, monkeypatch):
    """「空いているか見てから書く」の間に並行する fit が同じ名前を取っても、上書きせず次の名前へ。"""
    from tsumugin import gpxstore
    from tsumugin.topas.result_export import _claim

    taken = tmp_path / "X.cif"
    real = gpxstore.unique_path
    answers = iter([taken])  # 1 回目は「空いている」と見えたが、確保の直前に取られた

    def racing(directory, stem, suffix):
        nxt = next(answers, None)
        if nxt is not None:
            taken.write_text("other writer", encoding="ascii")
            return nxt
        return real(directory, stem, suffix)

    monkeypatch.setattr(gpxstore, "unique_path", racing)
    tmp = tmp_path / "w.partial"
    tmp.write_text("mine", encoding="ascii")
    path = _claim(tmp_path, "X", tmp)
    assert path.name == "X-1.cif"
    assert path.read_text(encoding="ascii") == "mine"
    assert taken.read_text(encoding="ascii") == "other writer"


def test_non_finite_phase_values_stay_visible_not_moved_to_the_background(tmp_path):
    """発散した相の値 (nan) を「範囲外 = 0」と読んで背景の列へ移さない。"""
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase
    from tsumugin.topas.result_export import collect_pattern_outputs

    (tmp_path / "ycalc_s3_h0.txt").write_text(
        "0\t20.0\t100\t90\t0.01\n1\t20.5\t101\t91\t0.01\ninf\t21\t1\t1\t1\n", encoding="ascii"
    )
    (tmp_path / "ycalc_s3_h0_p0.txt").write_text("0\tnan\n", encoding="ascii")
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
    profiles, _, _, per_phase = profile_maps(doc, "")
    assert "U" not in profiles[0]
    assert per_phase["A"]["h0"]["U"] == pytest.approx(0.01 / GSAS_SIGMA_TO_TCHZ)
    assert "B" not in per_phase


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
    assert payload["phase_profile"]["PbSO4"]["h0"]["U"] == pytest.approx(
        result.phase_profile["PbSO4"]["h0"]["U"]
    )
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
    assert structure.a == pytest.approx(_out_value(out_text, "PbSO4_a"), abs=1e-6)
    assert structure.c == pytest.approx(_out_value(out_text, "PbSO4_c"), abs=1e-6)
    atoms = {atom.label: atom for atom in structure.atoms}
    assert atoms["O3"].y == pytest.approx(_out_value(out_text, "PbSO4_O3_y"), abs=1e-5)
    assert atoms["Pb"].uiso == pytest.approx(
        _out_value(out_text, "PbSO4_Pb_beq") / (8 * math.pi**2), abs=1e-5
    )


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


def test_phases_whose_names_fold_together_get_separate_project_cifs(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """`sanitize_label` が同じ名前に畳む相 (記号・非 ASCII・大文字小文字) の CIF が上書きし合わない。"""
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)],
        [PhaseSpec(structure_path=str(synthetic_cif), phase_name="斜方晶"),
         PhaseSpec(structure_path=str(synthetic_cif), phase_name="立方晶")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(tmp_path / "proj"),
    )
    paths = list(result.exported_cifs.values())
    assert len(paths) == 2 and len(set(paths)) == 2


def test_a_rerun_cleans_only_its_own_files_and_old_cifs_even_with_export_cif_dir(
    fake_tc, synthetic_cif, synthetic_data, tmp_path
):
    """回し直しの片付けは書き手の印のあるファイルだけ (利用者の同名ファイルは消さない)。CIF を
    export_cif_dir へ書いた run でも、成果物の中の前の run の CIF は消す。"""
    from tsumugin.topas.result_export import OWN_CIF_MARK

    project = tmp_path / "proj"
    project.mkdir()
    (project / "refined_Old.cif").write_text(OWN_CIF_MARK + "\ndata_Old\n", encoding="utf-8")
    (project / "refined_Mine.cif").write_text("data_mine\n", encoding="ascii")
    (project / "fit_h3.txt").write_text("exported from another program", encoding="ascii")
    fake_tc([(30.0, {})])
    result = eng.run_topas_rietveld(
        [_hist(synthetic_data)], [PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")],
        recipe=_STRUCTURE_STAGES[:1], keep_project=str(project), export_cif_dir=str(tmp_path / "cifs"),
    )
    assert result.exported_cifs
    assert not (project / "refined_Old.cif").exists()
    assert (project / "refined_Mine.cif").exists() and (project / "fit_h3.txt").exists()


def test_missing_raw_pattern_files_leave_a_reason_in_the_ledger(
    fake_tc, synthetic_cif, synthetic_data, tmp_path, monkeypatch
):
    """tc.exe が計算パターンを書かなかったら、空の fit_pattern_paths に理由を残す (黙った空にしない)。"""
    from tsumugin.store import Ledger

    fake_tc([(30.0, {})])
    run_tc = eng.run_tc

    def no_outputs(inp_text, *, workdir, **kwargs):
        run = run_tc(inp_text, workdir=workdir, **kwargs)
        for path in Path(workdir).glob("ycalc_*"):
            path.unlink()
        return run

    monkeypatch.setattr(eng, "run_tc", no_outputs)
    ledger = Ledger()
    result = _run(synthetic_data, synthetic_cif, tmp_path, recipe=_STRUCTURE_STAGES[:1], ledger=ledger)
    assert result.fit_pattern_paths == ()
    assert any(e.kind == "m12_fit_pattern_error" for e in ledger.entries)


def test_a_failed_claim_does_not_leave_an_empty_cif(tmp_path, monkeypatch):
    """名前を確保した後で置き換えに失敗したら、確保した空の CIF を残さない。"""
    from tsumugin.topas import result_export

    tmp = tmp_path / "x.partial"
    tmp.write_text("data", encoding="ascii")

    def refuse(self, target):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "replace", refuse)
    with pytest.raises(PermissionError):
        result_export._claim(tmp_path, "P", tmp)
    assert not (tmp_path / "P.cif").exists()


def test_msvc_nonfinite_rows_stay_as_nan_not_dropped(tmp_path):
    """tc.exe (MSVC) の非有限の綴り (``-nan(ind)``・``1.#QNAN``) の行を落とさない — 落とすとその点の
    相の寄与が「範囲外 = 0」になり、相の強度が ycalc_nonphase へ黙って移る。"""
    from tsumugin.topas.result_export import _read_rows

    path = tmp_path / "p.txt"
    path.write_text(chr(10).join(["0 1.5", "1 -nan(ind)", "2 1.#QNAN0", "x broken"]) + chr(10),
                    encoding="ascii")
    rows = _read_rows(path, 1)
    assert rows[0] == (1.5,) and math.isnan(rows[1][0]) and math.isnan(rows[2][0])
    assert set(rows) == {0, 1, 2}


def test_source_symops_resolves_the_origin_from_the_cif_loop():
    """精密化と CIF 書き出しが共有する供給元は、原点の選択が 2 通りある群の設定を CIF の対称操作ループ
    から決める (#293)。``symops=`` を渡し忘れると記号だけの CIF と同じ扱いになり、原点 2 の Fddd が
    止まるか原点 1 と読まれて別の構造になる (#294 と #293 を重ねたときの落とし穴)。"""
    from tsumugin.topas.result_export import source_symops

    path = Path("docs/benchmark/testdata/m9/cucr2o4/CuCr2O4.cif")
    if not path.exists():
        pytest.skip("CuCr2O4 の CIF が無い")
    sg, symops = source_symops(read_structure_cif(str(path)))
    assert sg == "Fddd:2"
    assert symops


def test_width_as_size_is_a_lower_bound_that_catches_a_hump():
    """y/cosθ だけの幅は ``CS_L`` と同じ式 = そのサイズに戻る。数 nm 相当の山は小さく出る。"""
    from tsumugin.topas.instrument import tchz_to_gsas_cw_profile
    from tsumugin.topas.result_export import width_size_bounds_nm

    def bound(**tchz):
        profile = {"P": {"h0": tchz_to_gsas_cw_profile(tchz)}}
        return width_size_bounds_nm(profile, [(10.0, 90.0)], [1.5406])["P"]["h0"]

    y = math.degrees(0.1 * 1.5406 / 20.0)  # 20 nm
    assert bound(u=0.0, v=0.0, w=0.0, x=0.0, y=y) == pytest.approx(20.0, rel=1e-3)
    assert bound(u=0.0, v=0.0, w=0.01, x=0.0, y=y) < 20.0, "装置の幅を足して大きくなった"
    assert bound(u=0.0, v=0.0, w=9.0, x=0.0, y=0.0) < 5.0
    assert width_size_bounds_nm({"P": {"h0": {"W": 1.0}}}, [None], [None]) == {}
