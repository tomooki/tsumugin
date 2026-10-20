"""M6 TASK-0109 GSAS 粉末データローダーの失敗テスト (TDD Red)。

対象実装: ``src/tsumugin/reference/io.py`` (未実装)。
`load_gsas_powder(path)` / `parse_gsas_powder(text)`: GSAS CONST/STD 形式の粉末データを
``(two_theta, intensity)`` へ読む。インライン文字列で決定論的に検証 (実データ非依存)。
"""

from __future__ import annotations

import numpy as np
import pytest

from tsumugin.reference.io import load_gsas_powder, parse_fxye, parse_gsas_powder

# BANK: 20 点, CONST, start=1000 cd (10.0°), step=2.5 cd (0.025°), STD (強度のみ)
_SAMPLE_GSAS = """PbSO4 sample title  Cu Ka
BANK 1  20  2 CONST 1000 2.5 0 0 STD
   100   110   120   130   140   150   160   170   180   190
   200   210   220   230   240   250   260   270   280   290
"""


def test_parse_gsas_powder_shapes_and_axis():
    from tsumugin.reference.io import parse_gsas_powder

    tt, inten = parse_gsas_powder(_SAMPLE_GSAS)
    assert tt.shape == (20,)
    assert inten.shape == (20,)
    # CONST: start 10.0°, step 0.025°
    assert tt[0] == pytest.approx(10.0)
    assert tt[1] == pytest.approx(10.025)
    assert tt[-1] == pytest.approx(10.0 + 19 * 0.025)


def test_parse_gsas_powder_intensities():
    from tsumugin.reference.io import parse_gsas_powder

    _, inten = parse_gsas_powder(_SAMPLE_GSAS)
    assert inten[0] == pytest.approx(100.0)
    assert inten[10] == pytest.approx(200.0)
    assert inten[-1] == pytest.approx(290.0)


def test_parse_gsas_powder_ignores_trailing_padding():
    from tsumugin.reference.io import parse_gsas_powder

    # 末尾にパディングの 0 が並んでも npts 分だけ読む
    text = (
        "title\n"
        "BANK 1  3  1 CONST 2000 5.0 0 0 STD\n"
        "   10   20   30    0    0    0    0    0    0    0\n"
    )
    tt, inten = parse_gsas_powder(text)
    assert tt.shape == (3,)
    assert tt[0] == pytest.approx(20.0)  # 2000 cd
    assert inten.tolist() == [10.0, 20.0, 30.0]


def test_parse_gsas_powder_missing_bank_raises():
    from tsumugin.reference.io import parse_gsas_powder

    with pytest.raises(ValueError):
        parse_gsas_powder("no bank record here\njust text\n")


def test_parse_gsas_powder_truncated_data_raises():
    from tsumugin.reference.io import parse_gsas_powder

    # npts=50 だが値が足りない
    text = "title\nBANK 1  50  5 CONST 1000 2.5 0 0 STD\n   1   2   3\n"
    with pytest.raises(ValueError):
        parse_gsas_powder(text)


def test_parse_gsas_powder_non_const_mode_raises():
    from tsumugin.reference.io import parse_gsas_powder

    text = "title\nBANK 1  10  1 RALF 1000 2.5 0 0 STD\n   1   2   3\n"
    with pytest.raises(ValueError, match="CONST"):
        parse_gsas_powder(text)


def test_parse_gsas_powder_non_std_format_raises():
    from tsumugin.reference.io import parse_gsas_powder

    text = "title\nBANK 1  2  1 CONST 1000 2.5 0 0 ESD\n   1   2\n"
    with pytest.raises(ValueError, match="STD"):
        parse_gsas_powder(text)


def test_parse_gsas_powder_malformed_bank_raises():
    from tsumugin.reference.io import parse_gsas_powder

    text = "title\nBANK 1 notanint\n   1   2\n"
    with pytest.raises(ValueError):
        parse_gsas_powder(text)


def test_load_gsas_powder_reads_file(tmp_path):

    path = tmp_path / "sample.xra"
    path.write_text(_SAMPLE_GSAS, encoding="utf-8")
    tt, inten = load_gsas_powder(path)
    assert isinstance(tt, np.ndarray)
    assert tt.shape == (20,)
    assert inten[0] == pytest.approx(100.0)


# --- 2 列 XY 形式 (Jana/汎用) ----------------------------------------------

_SAMPLE_XY = """# radtype 1 dattype 2 pwdmethod 1
# lambda 1.54059 lpfactor 2
10.005000 13736.0
10.020000 13619.0
10.035000 13800.0
"""


def test_parse_xy_skips_comments_and_reads_columns():
    from tsumugin.reference.io import parse_xy

    tt, inten = parse_xy(_SAMPLE_XY)
    assert tt.shape == (3,)
    assert tt[0] == pytest.approx(10.005)
    assert tt[-1] == pytest.approx(10.035)
    assert inten[1] == pytest.approx(13619.0)


def test_parse_xy_handles_three_columns_with_esd():
    from tsumugin.reference.io import parse_xy

    text = "20.0 100.0 10.0\n20.02 121.0 11.0\n"
    tt, inten = parse_xy(text)
    assert tt.tolist() == [20.0, 20.02]
    assert inten.tolist() == [100.0, 121.0]  # 3 列目 (esd) は無視


def test_parse_xy_empty_raises():
    from tsumugin.reference.io import parse_xy

    with pytest.raises(ValueError):
        parse_xy("# only a comment\n\n")


def test_load_xy_reads_file(tmp_path):
    from tsumugin.reference.io import load_xy

    path = tmp_path / "pattern.xy"
    path.write_text(_SAMPLE_XY, encoding="utf-8")
    tt, inten = load_xy(path)
    assert tt.shape == (3,)
    assert inten[0] == pytest.approx(13736.0)


def test_parse_fxye_converts_centidegrees_to_degrees():
    from tsumugin.reference.io import parse_fxye

    # FXYE: X はセンチ度 (2θ×100), 3 列 X Y ESD。先頭タイトル行 + # コメント + 数値行
    text = (
        "NAC /nov12/11bmb_1804\n"
        "# Run no. = 1804\n"
        "   500.0   239.933   16.08\n"
        "   500.1   244.123   16.18\n"
        "   500.2   224.020   15.60\n"
    )
    tt, inten = parse_fxye(text)
    assert tt.tolist() == pytest.approx([5.0, 5.001, 5.002])
    assert inten.tolist() == pytest.approx([239.933, 244.123, 224.020])  # ESD 無視


def test_parse_fxye_empty_raises():
    from tsumugin.reference.io import parse_fxye

    with pytest.raises(ValueError):
        parse_fxye("title only\n# comment\n\n")


def test_load_fxye_reads_file(tmp_path):
    from tsumugin.reference.io import load_fxye

    path = tmp_path / "p.fxye"
    path.write_text("TITLE\n# c\n1000.0 50.0 7.0\n1001.0 55.0 7.4\n", encoding="utf-8")
    tt, inten = load_fxye(path)
    assert tt.tolist() == pytest.approx([10.0, 10.01])
    assert inten[1] == pytest.approx(55.0)


# ============================ Panalytical XRDML (M9) ============================

# 【最小 XRDML】: 2Theta 軸 start=10, end=10.06 (4 点 → step 0.02), Omega 軸も混在させ
#   2Theta を正しく選ぶことを検証する。intensities は 4 値。
_SAMPLE_XRDML = """<?xml version="1.0" encoding="UTF-8"?>
<xrdMeasurements xmlns="http://www.xrdml.com/XRDMeasurement/1.5" status="Completed">
  <xrdMeasurement measurementType="Scan" sampleMode="Reflection">
    <usedWavelength intended="K-Alpha 1">
      <kAlpha1 unit="Angstrom">1.540598</kAlpha1>
    </usedWavelength>
    <scan appendNumber="0" mode="Pre-set time" scanAxis="Gonio" status="Completed">
      <dataPoints>
        <positions axis="2Theta" unit="deg">
          <startPosition>10.000</startPosition>
          <endPosition>10.060</endPosition>
        </positions>
        <positions axis="Omega" unit="deg">
          <startPosition>5.000</startPosition>
          <endPosition>5.030</endPosition>
        </positions>
        <commonCountingTime unit="seconds">198.0</commonCountingTime>
        <intensities unit="counts">292 275 279 274</intensities>
      </dataPoints>
    </scan>
  </xrdMeasurement>
</xrdMeasurements>
"""


def test_parse_xrdml_axis_and_shape():
    from tsumugin.reference.io import parse_xrdml

    tt, inten = parse_xrdml(_SAMPLE_XRDML)
    assert tt.shape == (4,)
    assert inten.shape == (4,)
    # 2Theta 軸を選ぶ (Omega の 5.0 ではない)。4 点なので step = 0.06/3 = 0.02
    assert tt[0] == pytest.approx(10.000)
    assert tt[1] == pytest.approx(10.020)
    assert tt[-1] == pytest.approx(10.060)


def test_parse_xrdml_intensities():
    from tsumugin.reference.io import parse_xrdml

    _, inten = parse_xrdml(_SAMPLE_XRDML)
    assert inten.tolist() == pytest.approx([292.0, 275.0, 279.0, 274.0])


def test_parse_xrdml_missing_intensities_raises():
    from tsumugin.reference.io import parse_xrdml

    text = _SAMPLE_XRDML.replace(
        "<intensities unit=\"counts\">292 275 279 274</intensities>", ""
    )
    with pytest.raises(ValueError):
        parse_xrdml(text)


def test_parse_xrdml_missing_2theta_positions_raises():
    from tsumugin.reference.io import parse_xrdml

    text = _SAMPLE_XRDML.replace('axis="2Theta"', 'axis="Omega2"')
    with pytest.raises(ValueError):
        parse_xrdml(text)


def test_load_xrdml_reads_file(tmp_path):
    from tsumugin.reference.io import load_xrdml

    path = tmp_path / "p.xrdml"
    path.write_text(_SAMPLE_XRDML, encoding="utf-8")
    tt, inten = load_xrdml(path)
    assert tt.shape == (4,)
    assert inten[0] == pytest.approx(292.0)

# ---------------------------------------------------------------------------
# GSAS STD の固定桁パック形式 (M12 で発覚した既存バグ)
# ---------------------------------------------------------------------------


def test_gsas_std_is_parsed_by_fixed_columns_not_whitespace():
    """GSAS STD は **(I2, I6) の 8 桁パック**を 1 行 10 点並べる形式である。

    先頭 I2 は「合算した検出器数」で強度ではない。空白分割すると検出器数と強度が交互に
    並んだ配列になり、**半分の点が 1 になる**。M7 の GSAS 経路は GSAS-II が .raw を直接
    読むためこのバグに当たっていなかった (M12 の TOPAS 経路で発覚)。
    """
    text = (
        "TITLE\n"
        "BANK 1 6 3 CONST 2400 5 0 0\n"
        " 1   162 1   178 1   155 2   166 1   180 1   181\n"
    )
    two_theta, intensity = parse_gsas_powder(text)
    assert intensity.tolist() == [162.0, 178.0, 155.0, 166.0, 180.0, 181.0]
    assert two_theta[0] == pytest.approx(24.0)
    assert two_theta[1] == pytest.approx(24.05)


def test_gsas_std_without_detector_counts_still_parses():
    """検出器数欄が空白 (実質 I8 の強度のみ) の書き方も同じ規則で読める (PBSO4.XRA)。"""
    text = "TITLE\nBANK 1 4 1 CONST 1000 2.5 0 0 STD\n     179     147     165     172\n"
    _, intensity = parse_gsas_powder(text)
    assert intensity.tolist() == [179.0, 147.0, 165.0, 172.0]


def test_real_garnet_raw_has_no_alternating_ones():
    """回帰: 実データ garnet.raw が 1.0 と実測値の交互にならないこと。"""
    from pathlib import Path

    path = Path("docs/benchmark/testdata/m7/cwneutron/garnet.raw")
    if not path.exists():
        pytest.skip("garnet 実データが無い")

    _, intensity = load_gsas_powder(path)
    assert len(intensity) == 2679
    # 誤読時は約半数が 1.0 になっていた
    assert (intensity == 1.0).sum() < len(intensity) * 0.1
    # 中性子計数の実測レンジ (誤読時は桁が混ざり 119510 という非現実的な値になっていた)
    assert 1e3 < intensity.max() < 1e4


# ---------------- FXYE の TOF binning (#174) ----------------


def test_fxye_slog_bank_is_time_of_flight_and_keeps_the_x_axis():
    """**TOF FXYE の X は µs** — センチ度として ÷100 してはいけない。

    ``BANK`` 行の binning モードで見分ける: ``CONS`` は等間隔 2θ (センチ度)、``SLOG``/``RALF``
    は TOF (対数/可変ビン)。実 POWGEN の ``.gsa`` は SLOG で、÷100 すると飛行時間が 2 桁
    縮んで**まったく別の d 範囲**になる (ピークはどこかに立つので静かに間違う)。
    """
    text = (
        "Sample Run: 22048\n"
        "BANK 2 3 3 SLOG       6776     103816  0.0004000 0 FXYE\n"
        "  6776.0  100.0  10.0\n"
        "  6779.0  110.0  10.5\n"
        "  6782.0  120.0  11.0\n"
    )
    x, y = parse_fxye(text)
    assert 6776.0 < x[0] < 6782.0  # µs のまま (÷100 していない)
    assert y[0] < 100.0  # ビン幅で割った密度 (下のテスト)


def test_fxye_tof_bank_is_converted_like_gsas_ii_reads_it():
    """**旧 GSAS 形式の TOF は Y にビン幅を掛けて保存している** (#179)。

    Mantid の出力にも ``# with Y multiplied by the bin widths.`` とある。GSAS-II は読み込み時に
    (1) X をビン端からビン中心へ (``x[:-1] + Δ/2``)、(2) Y を Δ で割り、(3) σ も Δ で割る
    (`GSASIIscriptable.load_pwd_from_reader`: "old GSAS wanted intensities*CW even if
    normalized!")。計算値は密度なので、割らないと**観測/計算の比が Δ ∝ t ∝ d で系統的に
    ずれる** (実 POWGEN: 面積比が d=1.3 Å で 0.74、d=5 Å で 2.2。Uiso が吸って非物理に)。
    最後の点はビン幅が決まらないので落とす (GSAS-II と同じ)。
    """
    from tsumugin.reference.io import parse_fxye_with_esd

    text = (
        "BANK 2 3 3 SLOG       6776     103816  0.0004000 0 FXYE\n"
        "  6776.0  100.0  10.0\n"
        "  6779.0  110.0  10.5\n"
        "  6785.0  120.0  11.0\n"
    )
    x, y, esd = parse_fxye_with_esd(text)
    assert x.tolist() == pytest.approx([6777.5, 6782.0])
    assert y.tolist() == pytest.approx([100.0 / 3.0, 110.0 / 6.0])
    assert esd.tolist() == pytest.approx([10.0 / 3.0, 10.5 / 6.0])
    # 2 値版は同じ変換の x, y を返す (消費者で食い違わない)
    x2, y2 = parse_fxye(text)
    assert x2.tolist() == pytest.approx(x.tolist()) and y2.tolist() == pytest.approx(y.tolist())


def test_fxye_cons_bank_keeps_y_and_reads_the_esd_column():
    """2θ (``CONS``) の FXYE は Y をそのまま、σ は第 3 列 (GSAS-II も 1/σ² で重みを付ける)。"""
    from tsumugin.reference.io import parse_fxye_with_esd

    text = (
        "BANK  1    2   2 CONS      50.00      0.10 0 0 FXYE\n"
        "   50.00  100.0  10.0\n"
        "   50.10  110.0  10.5\n"
    )
    x, y, esd = parse_fxye_with_esd(text)
    assert x.tolist() == pytest.approx([0.5, 0.501])
    assert y.tolist() == pytest.approx([100.0, 110.0])
    assert esd.tolist() == pytest.approx([10.0, 10.5])


def test_fxye_tof_with_non_increasing_channels_is_refused():
    """ビン幅 ≤ 0 (重複・逆順) で割ると inf / 負の密度になる — 黙って TOPAS へ流さない。"""
    from tsumugin.reference.io import parse_fxye_with_esd

    text = (
        "BANK 2 3 3 SLOG       6776     103816  0.0004000 0 FXYE\n"
        "  6776.0  100.0  10.0\n"
        "  6776.0  110.0  10.5\n"
        "  6785.0  120.0  11.0\n"
    )
    with pytest.raises(ValueError, match="単調"):
        parse_fxye_with_esd(text)


def test_xy_loaders_accept_the_same_files():
    """σ 付き/無しの 2 つの読み方で受理するファイルが食い違わない (以前は esd 版だけ
    np.loadtxt で、列数が揃わない行を含むファイルを拒否していた)。一部の行だけ σ を持つ
    ファイルは σ 無し扱い (√y と混ぜない)。"""
    from tsumugin.reference.io import parse_xy, parse_xy_with_esd

    text = "10.0 50.0 7.0\n10.01 55.0\n10.02 60.0 7.7\n"
    x, y, esd = parse_xy_with_esd(text)
    x2, y2 = parse_xy(text)
    assert x.tolist() == x2.tolist() and y.tolist() == y2.tolist()
    assert esd is None


@pytest.mark.parametrize("fmt", ["XY", "XYE"])
def test_load_pattern_with_esd_reads_xy_like_load_pattern(tmp_path, fmt):
    """入口 (`load_pattern_with_esd`) も同じ読み方を通す — TOPAS 経路は GSAS 経路・相同定と
    同じファイルを受理する (列数が揃わないファイルで TOPAS だけ落ちない)。"""
    from tsumugin.reference.io import load_pattern, load_pattern_with_esd

    path = tmp_path / "ragged.xye"
    path.write_text("10.0 50.0 7.0\n10.01 55.0\n10.02 60.0 7.7\n", encoding="utf-8")
    x, y, esd = load_pattern_with_esd(path, fmt)
    x2, y2 = load_pattern(path, fmt)
    assert x.tolist() == x2.tolist() and y.tolist() == y2.tolist()
    assert esd is None


def test_load_pattern_with_esd_keeps_the_igor_tof_sigma(tmp_path, monkeypatch):
    """Z-Code Igor TOF も σ を持つ — 捨てない (TOPAS の重みが GSAS と食い違う)。"""
    import numpy as np

    import tsumugin.interop.zrietveld as zr
    from tsumugin.reference.io import load_pattern_with_esd

    monkeypatch.setattr(
        zr, "load_igor_tof",
        lambda path: (np.array([1000.0, 1010.0]), np.array([5.0, 6.0]), np.array([0.5, 0.6])),
    )
    _x, _y, esd = load_pattern_with_esd(tmp_path / "a.histogramIgor", "IGOR")
    assert esd.tolist() == pytest.approx([0.5, 0.6])


@pytest.mark.parametrize(
    ("name", "fmt", "body", "expect_esd"),
    [
        ("p.fxye", "FXYE", "TITLE\n1000.0 50.0 7.0\n1001.0 55.0 7.4\n", [7.0, 7.4]),
        ("p.xye", "XYE", "10.0 50.0 7.0\n10.01 55.0 7.4\n", [7.0, 7.4]),
        ("p.xy", "XY", "10.0 50.0\n10.01 55.0\n", None),
    ],
)
def test_load_pattern_with_esd_keeps_the_sigma_column_when_the_format_has_one(
    tmp_path, name, fmt, body, expect_esd
):
    """σ を持つ形式 (FXYE / 3 列 XYE) では σ を返し、持たない形式では None (√y を捏造しない)。"""
    from tsumugin.reference.io import load_pattern_with_esd

    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    x, y, esd = load_pattern_with_esd(path, fmt)
    assert len(x) == len(y) == 2
    if expect_esd is None:
        assert esd is None
    else:
        assert esd.tolist() == pytest.approx(expect_esd)


def test_fxye_cons_bank_stays_in_centidegrees():
    """回帰: 11BM の ``CONS`` FXYE は従来どおりセンチ度 → 度。"""
    text = (
        "NAC /nov12/11bmb_1804\n"
        "BANK  1    2   2 CONS      50.00      0.10 0 0 FXYE\n"
        "   50.00  100.0  10.0\n"
        "   50.10  110.0  10.5\n"
    )
    x, _ = parse_fxye(text)
    assert x[0] == pytest.approx(0.5)


def test_fxye_without_a_bank_line_keeps_the_centidegree_default():
    """BANK 行が無ければ従来どおり (既存呼び出しの非回帰)。"""
    x, _ = parse_fxye("title\n   50.00  100.0  10.0\n")
    assert x[0] == pytest.approx(0.5)


# ======================= 観測データの装置メタ情報 (FR-502) =======================
# 装置パラメータファイルを持たない利用者のために、**データファイル自身が持っている**
# 測定条件 (波長・Kα2 の有無・反射/透過) を拾う。XRDML は持っているのに従来は捨てていた。


def test_read_pattern_metadata_xrdml_wavelength(tmp_path):
    from tsumugin.reference.io import read_pattern_metadata

    path = tmp_path / "s.xrdml"
    path.write_text(_SAMPLE_XRDML, encoding="utf-8")
    meta = read_pattern_metadata(path)
    assert meta["source_format"] == "XRDML"
    assert meta["wavelength"] == pytest.approx(1.540598)
    assert meta["radiation"] == "xray_lab"


def test_read_pattern_metadata_xrdml_reports_kalpha2_stripped(tmp_path):
    """``intended="K-Alpha 1"`` は Kα2 除去済みの宣言 — 単色 instprm を選ぶ根拠になる。

    M9 CaTeO3 で「Kα2 除去 XRDML に二重線 instprm を当てると最大の系統残差」と判った
    組み合わせを、**ファイル自身の宣言から**機械的に避けられるようにする。
    """
    from tsumugin.reference.io import read_pattern_metadata

    path = tmp_path / "s.xrdml"
    path.write_text(_SAMPLE_XRDML, encoding="utf-8")
    assert read_pattern_metadata(path)["kalpha2_stripped"] is True


def test_read_pattern_metadata_xrdml_doublet_is_not_stripped(tmp_path):
    from tsumugin.reference.io import read_pattern_metadata

    text = _SAMPLE_XRDML.replace(
        '<usedWavelength intended="K-Alpha 1">',
        '<usedWavelength intended="K-Alpha">',
    ).replace(
        "</usedWavelength>",
        "<kAlpha2 unit=\"Angstrom\">1.544426</kAlpha2>"
        "<ratioKAlpha2KAlpha1>0.5</ratioKAlpha2KAlpha1></usedWavelength>",
    )
    path = tmp_path / "s.xrdml"
    path.write_text(text, encoding="utf-8")
    meta = read_pattern_metadata(path)
    assert meta["kalpha2_stripped"] is False
    assert meta["wavelength_ka2"] == pytest.approx(1.544426)
    assert meta["ka2_ratio"] == pytest.approx(0.5)


def test_read_pattern_metadata_xrdml_reflection_is_bragg_brentano(tmp_path):
    """``sampleMode="Reflection"`` は反射光学系 = Bragg-Brentano。"""
    from tsumugin.reference.io import read_pattern_metadata

    path = tmp_path / "s.xrdml"
    path.write_text(_SAMPLE_XRDML, encoding="utf-8")
    assert read_pattern_metadata(path)["geometry"] == "bragg_brentano"

    path2 = tmp_path / "t.xrdml"
    path2.write_text(_SAMPLE_XRDML.replace('"Reflection"', '"Transmission"'), encoding="utf-8")
    assert read_pattern_metadata(path2)["geometry"] == "debye_scherrer"


def test_read_pattern_metadata_other_formats_report_nothing_but_do_not_fail(tmp_path):
    """波長を構造的に持たない形式は「無い」と答える (捏造しない)。"""
    from tsumugin.reference.io import read_pattern_metadata

    path = tmp_path / "d.xye"
    path.write_text("10.0 100.0 10.0\n10.1 110.0 10.5\n", encoding="utf-8")
    meta = read_pattern_metadata(path)
    assert meta["source_format"] == "XYE"
    assert "wavelength" not in meta


def test_read_pattern_metadata_unknown_suffix_raises(tmp_path):
    from tsumugin.reference.io import read_pattern_metadata

    path = tmp_path / "d.bogus"
    path.write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="data_format"):
        read_pattern_metadata(path)


def test_read_pattern_metadata_corrupt_xrdml_returns_format_only(tmp_path):
    """壊れた XRDML でも例外にせず「読めなかった」を返す (② 境界を跨ぐため)。"""
    from tsumugin.reference.io import read_pattern_metadata

    path = tmp_path / "s.xrdml"
    path.write_text("<not-xml", encoding="utf-8")
    meta = read_pattern_metadata(path)
    assert meta["source_format"] == "XRDML"
    assert "wavelength" not in meta
