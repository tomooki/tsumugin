"""Bruker ``.brml`` リーダ (設計 topas-cell-layer-corrections §7.3 / T6) のテスト。

``.brml`` は XML の zip。実データ (Bruker 配布 ``Battery_Operando.zip``) は gitignore 下にしか
置けないので、ここでは実データで観測した 2 つの形を最小の XML で合成して読む:

- **still scan** (1D 検出器を止めて 1 回露光): ``<Datum>`` 1 本 = 「時間, 吸収係数, 強度 N 個」、
  2θ 軸は ``ScaleAxisInfo`` の ``Start``/``Stop``/``Increment``。
- **繰り返し走査** (operando): ``<Datum>`` が 1 ステップ 1 本で、1 走査分 (``ScanAxisInfo`` の点数)
  の整数倍が 1 本の RawData に連結されている。各ステップにポテンショスタットの記録 (電圧・
  ステップ経過時間) が載る。``Experiment0`` には Bruker が分割した同じデータの複製
  (``DataRoute RouteFlag="Final" ProcLevel="2"``; 時刻は書き出し時刻) が並ぶ。

実データでの確認は末尾の skip 付きテスト。
"""

from __future__ import annotations

import os
import pathlib
import zipfile
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from tsumugin.reference import brml
from tsumugin.reference.io import load_pattern, load_pattern_with_esd, read_pattern_metadata

_XSI = 'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'

_TUBE = """
  <FixedInformation><Instrument>
    <PrimaryTracks><TrackInfoData LogicName="PrimaryTrack">
      <Radius Unit="mm" Value="280" />
      <MountedOptics><InfoData xsi:type="TubeMountInfoData"><Tube>
        <WaveLengthAlpha1 Unit="A" Value="0.7093" />
        <WaveLengthAlpha2 Unit="A" Value="0.71359" />
        <WaveLengthRatio Unit="" Value="0.5" />
        <TubeMaterial>Mo</TubeMaterial>
      </Tube></InfoData></MountedOptics>
    </TrackInfoData></PrimaryTracks>
    <SecondaryTracks><TrackInfoData LogicName="SecondaryTrack">
      <Radius Unit="mm" Value="280" />
    </TrackInfoData></SecondaryTracks>
  </Instrument></FixedInformation>"""


def _still_xml(
    counts, start=7.0, inc=0.02, absorption=1.0, ts="2022-12-14T11:48:02.4164341+01:00", rows=1
):
    n = len(counts)
    stop = start + (n - 1) * inc
    datum = ",".join(["60", repr(absorption)] + [repr(float(c)) for c in counts])
    return f"""<?xml version="1.0"?>
<RawData {_XSI}>
  <MeasurementStatus>Measured</MeasurementStatus>
  <TimeStampStarted>{ts}</TimeStampStarted>
  <DataRoutes><DataRoute RouteFlag="Measured">
    <ScanInformation ClassTypeName="BrukerAXS.Common.ExperimentV5.Experiment.Logic.ScanSetup"
        ScanName="StillScan#Eiger1Dmode#Eiger2R_500K">
      <ScanMode>StillScan</ScanMode>
      <ScanAxes />
      <ScaleAxes>
        <ScaleAxisInfo xsi:type="ScaleAxisInfoRegular" AxisName="TwoTheta" AxisId="TwoTheta">
          <Start>{start!r}</Start><Stop>{stop!r}</Stop><Increment>{inc!r}</Increment>
        </ScaleAxisInfo>
      </ScaleAxes>
    </ScanInformation>
    <SubScans><SubScanInfo TimeStampStarted="{ts}" DurationSec="60" /></SubScans>
    {f"<Datum>{datum}</Datum>" * rows}
    <DataViews>
      <RawDataView xsi:type="FixedRawDataView" Start="0" Length="1" LogicName="MeasuredTime" />
      <RawDataView xsi:type="FixedRawDataView" Start="1" Length="1" LogicName="AbsorptionFactor" />
      <RawDataView xsi:type="RecordedRawDataView" Start="2" Length="{n}" MeasuredDataIndex="0">
        <Recording LogicName="Eiger2R_500K#counters1D V0" Category="Count" />
      </RawDataView>
    </DataViews>
  </DataRoute></DataRoutes>{_TUBE}
</RawData>"""


def _repeat_xml(
    sweeps,
    *,
    start=7.0,
    inc=0.5,
    npts=4,
    ts="2023-06-01T15:22:52.5098515+02:00",
    elapsed0=12.0,
    period=120.0,
    explicit_axis=True,
    split=False,
    status="Measured",
    elapsed=None,
):
    """``sweeps`` (走査ごとの強度列) を 1 本の RawData に連結した繰り返し走査を作る。

    各ステップの記録: 電圧 = 3.0 + 0.1·走査番号 + 0.001·ステップ、経過時間 = elapsed0 + period·走査番号
    + ステップ。
    """
    stop = start + (npts - 1) * inc
    data, views = [], []
    for k, counts in enumerate(sweeps):
        for i, c in enumerate(counts):
            row = ["19.2", "1"]
            if explicit_axis:
                row.append(repr(start + i * inc))
            row += [
                repr(float(c)),
                "18.0",
                repr(3.0 + 0.1 * k + 0.001 * i),
                repr(elapsed(k, i) if elapsed else elapsed0 + period * k + i),
            ]
            data.append(f"<Datum>{','.join(row)}</Datum>")
    col = 2
    views.append(
        '<RawDataView xsi:type="FixedRawDataView" Start="0" Length="1" LogicName="MeasuredTime" />'
    )
    views.append(
        '<RawDataView xsi:type="FixedRawDataView" Start="1" Length="1" LogicName="AbsorptionFactor" />'
    )
    if explicit_axis:
        views.append(
            f'<RawDataView xsi:type="VaryingRawDataView" Start="{col}" Length="1">'
            '<Varying LogicName="ScanAxes"><FieldDefinitions FieldName="TwoTheta" AxisId="TwoTheta" />'
            "</Varying></RawDataView>"
        )
        col += 1
    for name, cat in (
        ("ScanCounter", "Count"),
        ("modeActualCurrent", "ElectroChemical"),
        ("modeActualVoltage", "ElectroChemical"),
        ("modeElapsedTime", "ElectroChemical"),
    ):
        views.append(
            f'<RawDataView xsi:type="RecordedRawDataView" Start="{col}" Length="1">'
            f'<Recording LogicName="{name}" Category="{cat}" /></RawDataView>'
        )
        col += 1
    route = 'RouteFlag="Final" ProcLevel="2"' if split else 'RouteFlag="Measured" ProcLevel="0"'
    return f"""<?xml version="1.0"?>
<RawData {_XSI}>
  <MeasurementStatus>{status}</MeasurementStatus>
  <TimeStampStarted>{ts}</TimeStampStarted>
  <DataRoutes><DataRoute {route}>
    <ScanInformation ClassTypeName="BrukerAXS.Common.ExperimentV5.Experiment.Logic.Profiles.MTSplitScanSetup"
        ScanName="Detector scan">
      <ScanMode>PsdFastScan</ScanMode>
      <ScanAxes>
        <ScanAxisInfo AxisId="TwoTheta" AxisName="TwoTheta">
          <Start>{start!r}</Start><Stop>{stop!r}</Stop><Increment>{inc!r}</Increment>
        </ScanAxisInfo>
      </ScanAxes>
      <ScaleAxes />
    </ScanInformation>
    <SubScans><SubScanInfo TimeStampStarted="{ts}" DurationSec="98" /></SubScans>
    {"".join(data)}
    <DataViews>{"".join(views)}</DataViews>
  </DataRoute></DataRoutes>{_TUBE}
</RawData>"""


_LOGGER_XML = f"""<?xml version="1.0"?>
<RawData {_XSI}>
  <MeasurementStatus>Measured</MeasurementStatus>
  <DataRoutes><DataRoute RouteFlag="Measured">
    <ScanInformation ScanName="DataLoggerScan"><ScanMode>DataLogger</ScanMode></ScanInformation>
    <SubScans><SubScanInfo TimeStampStarted="2023-06-01T15:22:26.6804586+02:00" /></SubScans>
    <Datum>0,0,0,3.0,0</Datum>
    <Datum>1000,1,0,4.0,0</Datum>
    <DataViews>
      <RawDataView xsi:type="FixedRawDataView" Start="0" Length="1" LogicName="TimeStamp" />
      <RawDataView xsi:type="FixedRawDataView" Start="1" Length="1" LogicName="SyncPoint" />
      <RawDataView xsi:type="RecordedRawDataView" Start="2" Length="1">
        <Recording LogicName="modeActualCurrent" Category="ElectroChemical" /></RawDataView>
      <RawDataView xsi:type="RecordedRawDataView" Start="3" Length="1">
        <Recording LogicName="modeActualVoltage" Category="ElectroChemical" /></RawDataView>
      <RawDataView xsi:type="RecordedRawDataView" Start="4" Length="1">
        <Recording LogicName="modeElapsedTime" Category="ElectroChemical" /></RawDataView>
    </DataViews>
  </DataRoute></DataRoutes>
</RawData>"""


def _write_brml(path: pathlib.Path, members: dict[str, str]) -> pathlib.Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("experimentCollection.xml", '<?xml version="1.0"?><ExperimentCollection />')
        for name, text in members.items():
            z.writestr(name, text)
    return path


# ---------------------------------------------------------------- still scan


def test_still_scan_axis_comes_from_scale_axis(tmp_path):
    counts = [10.0, 20.0, 30.5, 40.0, 50.0]
    p = _write_brml(tmp_path / "s.brml", {"Experiment0/RawData0.xml": _still_xml(counts)})
    f = brml.read_brml(p)
    assert len(f.frames) == 1
    fr = f.frames[0]
    np.testing.assert_allclose(fr.two_theta, 7.0 + 0.02 * np.arange(5))
    np.testing.assert_array_equal(fr.intensity, counts)
    assert fr.started == datetime(
        2022, 12, 14, 11, 48, 2, 416434, tzinfo=timezone(timedelta(hours=1))
    )
    assert fr.duration_s == pytest.approx(60.0)
    assert dict(fr.channels) == {}


def test_load_pattern_dispatches_brml_and_has_no_esd(tmp_path):
    p = _write_brml(tmp_path / "s.brml", {"Experiment0/RawData0.xml": _still_xml([1, 2, 3])})
    tt, y = load_pattern(p, "BRML")
    np.testing.assert_array_equal(y, [1, 2, 3])
    assert tt.shape == (3,)
    _, _, esd = load_pattern_with_esd(p, "brml")
    assert esd is None  # σ を持たない形式 — √y を捏造しない


def test_metadata_reads_tube_and_radius(tmp_path):
    p = _write_brml(tmp_path / "s.brml", {"Experiment0/RawData0.xml": _still_xml([1, 2, 3])})
    meta = read_pattern_metadata(p)
    assert meta["source_format"] == "BRML"
    assert meta["wavelength"] == pytest.approx(0.7093)
    assert meta["wavelength_ka2"] == pytest.approx(0.71359)
    assert meta["ka2_ratio"] == pytest.approx(0.5)
    assert meta["anode"] == "Mo"
    assert meta["radiation"] == "xray_lab"
    assert meta["radius_mm"] == pytest.approx(280.0)


def test_inconsistent_scale_axis_is_rejected(tmp_path):
    xml = _still_xml([1, 2, 3]).replace("<Stop>", "<Stop>9").replace("</Stop>", "9</Stop>", 1)
    p = _write_brml(tmp_path / "s.brml", {"Experiment0/RawData0.xml": xml})
    with pytest.raises(ValueError, match="Stop"):
        brml.read_brml(p)


def test_absorption_factor_other_than_one_is_rejected(tmp_path):
    # 減衰器の係数をどう掛けるか (強度に掛けるか割るか) は資料で確かめていない — 黙って読まない
    p = _write_brml(
        tmp_path / "s.brml", {"Experiment0/RawData0.xml": _still_xml([1, 2], absorption=0.25)}
    )
    with pytest.raises(ValueError, match="AbsorptionFactor"):
        brml.read_brml(p)


# ---------------------------------------------------------- repeated scans


def _sweeps(k, npts=4):
    return [[100.0 * s + i for i in range(npts)] for s in range(k)]


def test_repeat_scan_is_split_into_frames_with_times(tmp_path):
    p = _write_brml(tmp_path / "op.brml", {"Experiment2/RawData1.xml": _repeat_xml(_sweeps(3))})
    f = brml.read_brml(p)
    assert len(f.frames) == 3
    t0 = datetime(2023, 6, 1, 15, 22, 52, 509851, tzinfo=timezone(timedelta(hours=2)))
    for k, fr in enumerate(f.frames):
        np.testing.assert_allclose(fr.two_theta, [7.0, 7.5, 8.0, 8.5])
        np.testing.assert_array_equal(fr.intensity, _sweeps(3)[k])
        # 走査の開始時刻 + ポテンショスタットの経過時間の差 (120 s 周期)
        assert fr.started == t0 + timedelta(seconds=120.0 * k)
        # 最初のステップから最後のステップの終わりまで (ステップ 1 s × 4 点)
        assert fr.duration_s == pytest.approx(4.0)
        np.testing.assert_allclose(
            fr.channels["modeActualVoltage"], 3.0 + 0.1 * k + 0.001 * np.arange(4)
        )
    assert f.warnings == ()


def test_scan_axis_without_explicit_positions(tmp_path):
    p = _write_brml(
        tmp_path / "op.brml",
        {"Experiment0/RawData1.xml": _repeat_xml(_sweeps(2), explicit_axis=False)},
    )
    f = brml.read_brml(p)
    assert len(f.frames) == 2
    np.testing.assert_allclose(f.frames[1].two_theta, [7.0, 7.5, 8.0, 8.5])


def test_explicit_positions_that_disagree_with_axis_are_rejected(tmp_path):
    xml = _repeat_xml(_sweeps(2)).replace(
        "<Increment>0.5</Increment>", "<Increment>0.25</Increment>"
    )
    # 点数は Stop で決まる: Stop を合わせて点数 4 のまま、増分だけ食い違わせる
    xml = xml.replace("<Stop>8.5</Stop>", "<Stop>7.75</Stop>")
    p = _write_brml(tmp_path / "op.brml", {"Experiment2/RawData1.xml": xml})
    with pytest.raises(ValueError, match="2θ"):
        brml.read_brml(p)


def test_partial_last_sweep_is_dropped_with_warning(tmp_path):
    sweeps = _sweeps(3)
    sweeps[2] = sweeps[2][:2]  # 中断した最後の走査
    p = _write_brml(tmp_path / "op.brml", {"Experiment2/RawData1.xml": _repeat_xml(sweeps)})
    f = brml.read_brml(p)
    assert len(f.frames) == 2
    assert any("2 点" in w for w in f.warnings)


def test_split_copies_are_ignored_when_the_original_repeat_scan_exists(tmp_path):
    members = {
        "Experiment0/RawData1.xml": _repeat_xml(
            _sweeps(1), split=True, ts="2023-06-02T02:14:24.9586938+02:00"
        ),
        "Experiment0/RawData2.xml": _repeat_xml(
            [_sweeps(2)[1]], split=True, ts="2023-06-02T02:14:24.9606877+02:00", elapsed0=132.0
        ),
        "Experiment1/RawData0.xml": _LOGGER_XML,
        "Experiment2/RawData1.xml": _repeat_xml(_sweeps(2)),
    }
    p = _write_brml(tmp_path / "op.brml", members)
    f = brml.read_brml(p)
    assert len(f.frames) == 2
    assert all(fr.source.startswith("Experiment2/RawData1.xml") for fr in f.frames)
    assert f.frames[1].started.hour == 15  # 書き出し時刻 (02:14) ではない


def test_split_copies_alone_are_read_without_times(tmp_path):
    members = {
        "Experiment0/RawData1.xml": _repeat_xml(_sweeps(1), split=True),
        "Experiment0/RawData2.xml": _repeat_xml([_sweeps(2)[1]], split=True),
    }
    p = _write_brml(tmp_path / "op.brml", members)
    f = brml.read_brml(p)
    assert len(f.frames) == 2
    # 分割コピーの TimeStampStarted は書き出し時刻 — 取得時刻として名乗らせない
    assert all(fr.started is None for fr in f.frames)
    assert any("分割" in w for w in f.warnings)


def test_frames_are_ordered_by_experiment_and_rawdata_number(tmp_path):
    members = {
        "Experiment2/RawData10.xml": _repeat_xml([[9.0] * 4], ts="2023-06-01T21:00:00+02:00"),
        "Experiment2/RawData2.xml": _repeat_xml([[2.0] * 4], ts="2023-06-01T20:00:00+02:00"),
    }
    p = _write_brml(tmp_path / "op.brml", members)
    f = brml.read_brml(p)
    assert [fr.intensity[0] for fr in f.frames] == [2.0, 9.0]


def test_unmeasured_scan_is_skipped_with_warning(tmp_path):
    members = {
        "Experiment2/RawData1.xml": _repeat_xml(_sweeps(1)),
        "Experiment2/RawData2.xml": _repeat_xml(_sweeps(1), status="Aborted"),
    }
    f = brml.read_brml(_write_brml(tmp_path / "op.brml", members))
    assert len(f.frames) == 1
    assert any("Aborted" in w for w in f.warnings)


def test_load_pattern_refuses_multi_frame_files(tmp_path):
    p = _write_brml(tmp_path / "op.brml", {"Experiment2/RawData1.xml": _repeat_xml(_sweeps(2))})
    with pytest.raises(ValueError, match="export_brml_frames"):
        load_pattern(p, "BRML")


# -------------------------------------------------------------- DataLogger


def test_embedded_logger_and_frame_sync(tmp_path):
    members = {
        "Experiment1/RawData0.xml": _LOGGER_XML,
        "Experiment2/RawData1.xml": _repeat_xml(_sweeps(2)),
    }
    f = brml.read_brml(_write_brml(tmp_path / "op.brml", members))
    assert f.logger is not None
    np.testing.assert_allclose(f.logger.columns["TimeStamp"], [0.0, 1000.0])
    v = brml.frame_logger_values(f.frames, f.logger, "modeActualVoltage")
    # 中央時刻 = 走査開始 + 2 s (4 ステップ × 1 s の半分)。ロガー開始 15:22:26.6804586 から 25.8294 + 120k + 2 s。
    # ロガーは 0→1000 s で 3→4 V の直線
    for k in range(2):
        t_rel = 25.8293924 + 120.0 * k + 2.0
        assert v[k] == pytest.approx(3.0 + t_rel / 1000.0, abs=1e-6)


def test_frame_outside_logger_range_is_nan(tmp_path):
    members = {
        "Experiment1/RawData0.xml": _LOGGER_XML,
        "Experiment2/RawData1.xml": _repeat_xml(_sweeps(1), ts="2023-06-01T18:00:00+02:00"),
    }
    f = brml.read_brml(_write_brml(tmp_path / "op.brml", members))
    v = brml.frame_logger_values(f.frames, f.logger, "modeActualVoltage")
    assert np.isnan(v[0])  # 外挿しない


_CSV = (
    "sep=;\n"
    "Exp #1 Scan #0 (DataLoggerScan) status=Measured date=Thursday, June 1, 2023 "
    "timestamp(start)=3:22:26 PM timestamp(stop)=2:14:24 AM\n"
    "TimeStamp;SyncPoint;Biologic_SP50(modeActualCurrent);Biologic_SP50(modeActualVoltage);"
    "TCPU1_Controller(modeActualTemp);\n"
    "[s];[];[mA];[V];[°C];\n"
    "0;0;0;3.0;30;\n"
    "1000;1;0;4.0;30;\n"
)


def test_datalogger_csv(tmp_path):
    p = tmp_path / "x--DataLogger.csv"
    p.write_text(_CSV, encoding="utf-8")
    lg = brml.read_datalogger_csv(p)
    assert lg.started == datetime(2023, 6, 1, 15, 22, 26)  # 壁時計 (オフセットは書かれていない)
    assert lg.started.tzinfo is None
    np.testing.assert_allclose(lg.columns["modeActualVoltage"], [3.0, 4.0])
    np.testing.assert_allclose(lg.columns["TimeStamp"], [0.0, 1000.0])
    assert "modeActualTemp" in lg.columns


def test_csv_logger_syncs_on_wall_clock(tmp_path):
    p = tmp_path / "x--DataLogger.csv"
    p.write_text(_CSV, encoding="utf-8")
    lg = brml.read_datalogger_csv(p)
    f = brml.read_brml(
        _write_brml(tmp_path / "op.brml", {"Experiment2/RawData1.xml": _repeat_xml(_sweeps(1))})
    )
    v = brml.frame_logger_values(f.frames, lg, "modeActualVoltage")
    # CSV の開始は秒単位 (15:22:26) — 壁時計どうしで 26.5098515 + 2 s
    assert v[0] == pytest.approx(3.0 + (26.5098515 + 2.0) / 1000.0, abs=1e-6)


def test_unknown_logger_channel_is_rejected(tmp_path):
    p = tmp_path / "x--DataLogger.csv"
    p.write_text(_CSV, encoding="utf-8")
    lg = brml.read_datalogger_csv(p)
    with pytest.raises(KeyError, match="modeActualVoltag"):
        brml.frame_logger_values((), lg, "modeActualVoltag")


# ------------------------------------------------------------------- export


def test_export_writes_xy_frames_and_manifest(tmp_path):
    members = {
        "Experiment1/RawData0.xml": _LOGGER_XML,
        "Experiment2/RawData1.xml": _repeat_xml(_sweeps(3)),
    }
    p = _write_brml(tmp_path / "op.brml", members)
    out = tmp_path / "frames"
    paths = brml.export_brml_frames(p, out)
    assert [q.name for q in paths] == ["op_f0000.xy", "op_f0001.xy", "op_f0002.xy"]
    tt, y = load_pattern(paths[2], "XY")
    np.testing.assert_allclose(tt, [7.0, 7.5, 8.0, 8.5])
    np.testing.assert_array_equal(y, _sweeps(3)[2])
    lines = (out / "op_frames.csv").read_text(encoding="utf-8").splitlines()
    header = lines[0].split(",")
    assert header[:4] == ["index", "file", "started", "duration_s"]
    assert "mean_modeActualVoltage" in header
    assert "logger_modeActualVoltage" in header
    row2 = dict(zip(header, lines[3].split(",")))
    assert row2["file"] == "op_f0002.xy"
    assert float(row2["mean_modeActualVoltage"]) == pytest.approx(3.2 + 0.0015)


# ------------------------------------------------------------------- 安全性


def test_doctype_is_refused(tmp_path):
    evil = _still_xml([1, 2]).replace(
        '<?xml version="1.0"?>',
        '<?xml version="1.0"?><!DOCTYPE RawData [<!ENTITY x SYSTEM "file:///etc/passwd">]>',
    )
    p = _write_brml(tmp_path / "e.brml", {"Experiment0/RawData0.xml": evil})
    with pytest.raises(ValueError, match="DOCTYPE"):
        brml.read_brml(p)


def test_oversized_member_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(brml, "MAX_MEMBER_BYTES", 100)
    p = _write_brml(tmp_path / "s.brml", {"Experiment0/RawData0.xml": _still_xml([1, 2, 3])})
    with pytest.raises(ValueError, match="大きすぎ"):
        brml.read_brml(p)


def test_non_utf8_member_is_refused(tmp_path):
    # DOCTYPE の検査はバイト照合なので UTF-16 だと素通りする — UTF-8 以外は読まない
    evil = _still_xml([1, 2]).replace('<?xml version="1.0"?>', '<?xml version="1.0" encoding="UTF-16"?>')
    p = tmp_path / "u.brml"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("Experiment0/RawData0.xml", evil.encode("utf-16"))
    with pytest.raises(ValueError, match="UTF-8"):
        brml.read_brml(p)


def test_total_size_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(brml, "MAX_TOTAL_BYTES", 3000)
    members = {f"Experiment0/RawData{i}.xml": _still_xml([1, 2, 3]) for i in range(3)}
    p = _write_brml(tmp_path / "s.brml", members)
    with pytest.raises(ValueError, match="合計"):
        brml.read_brml(p)


def test_not_a_zip_is_a_value_error(tmp_path):
    p = tmp_path / "x.brml"
    p.write_bytes(b"RAW4.00 not a zip")
    with pytest.raises(ValueError, match="zip"):
        brml.read_brml(p)


# ------------------------------------------------- /code-review 第 2 巡の指摘


def test_elapsed_reset_mid_series_drops_times_from_there_on(tmp_path):
    # 区間の途中で modeElapsedTime がリセットされる (CC→CV 等)。リセット後の走査は経過が先頭値を
    # 超えた時点から「正しそうな」時刻になってしまう — 減った走査以降は時刻を付けない
    def el(k, i):
        return 12.0 + 120.0 * k + i if k < 2 else 5.0 + 120.0 * (k - 2) + i

    p = _write_brml(
        tmp_path / "op.brml", {"Experiment2/RawData1.xml": _repeat_xml(_sweeps(4), elapsed=el)}
    )
    f = brml.read_brml(p)
    assert [fr.started is not None for fr in f.frames] == [True, True, False, False]
    assert sum("リセット" in w for w in f.warnings) == 1


def test_elapsed_decrease_inside_a_sweep_drops_that_sweep(tmp_path):
    def el(k, i):
        return 12.0 + 120.0 * k + i if (k, i) < (1, 2) else 1.0 + 120.0 * k + i

    p = _write_brml(
        tmp_path / "op.brml", {"Experiment2/RawData1.xml": _repeat_xml(_sweeps(3), elapsed=el)}
    )
    f = brml.read_brml(p)
    assert [fr.started is not None for fr in f.frames] == [True, False, False]
    assert f.frames[1].duration_s is None  # 走査の中で減った — 長さも分からない


def test_multiple_embedded_loggers_are_joined_on_absolute_time(tmp_path):
    later = _LOGGER_XML.replace("15:22:26.6804586", "18:00:00").replace(
        "<Datum>0,0,0,3.0,0</Datum>", "<Datum>0,0,0,4.1,0</Datum>"
    ).replace("<Datum>1000,1,0,4.0,0</Datum>", "<Datum>1000,1,0,4.2,0</Datum>")
    members = {
        "Experiment1/RawData0.xml": _LOGGER_XML,
        "Experiment3/RawData0.xml": later,
        "Experiment2/RawData1.xml": _repeat_xml(_sweeps(1)),
        "Experiment4/RawData1.xml": _repeat_xml(_sweeps(1), ts="2023-06-01T18:01:00+02:00"),
    }
    f = brml.read_brml(_write_brml(tmp_path / "op.brml", members))
    v = brml.frame_logger_values(f.frames, f.logger, "modeActualVoltage")
    assert v[0] == pytest.approx(3.0 + (25.8293924 + 2.0) / 1000.0, abs=1e-6)
    # 2 本目のロガーの範囲 (18:00 + 62 s) — 黙って捨てると nan になる
    assert v[1] == pytest.approx(4.1 + 62.0 / 10000.0, abs=1e-6)
    assert any("DataLogger" in w and "2 本" in w for w in f.warnings)


def test_gap_between_joined_loggers_is_not_interpolated(tmp_path):
    later = _LOGGER_XML.replace("15:22:26.6804586", "18:00:00")
    members = {
        "Experiment1/RawData0.xml": _LOGGER_XML,
        "Experiment3/RawData0.xml": later,
        "Experiment2/RawData1.xml": _repeat_xml(_sweeps(1), ts="2023-06-01T17:00:00+02:00"),
    }
    f = brml.read_brml(_write_brml(tmp_path / "op.brml", members))
    v = brml.frame_logger_values(f.frames, f.logger, "modeActualVoltage")
    assert np.isnan(v[0])  # 2 本のロガーの間 (記録が無い) — 跨いで補間しない


def test_still_scan_with_several_rows_does_not_fake_times(tmp_path):
    p = _write_brml(
        tmp_path / "s.brml", {"Experiment0/RawData0.xml": _still_xml([1, 2, 3], rows=3)}
    )
    f = brml.read_brml(p)
    assert len(f.frames) == 3
    assert f.frames[0].started is not None
    assert f.frames[1].started is None and f.frames[2].started is None
    assert any("still scan" in w for w in f.warnings)


def test_metadata_reads_only_until_the_wavelength_and_needs_no_scan(tmp_path, monkeypatch):
    # 走査の無いファイルでも装置情報は読める・フレームを組み立てない (~50 MB を解析しない)
    no_scan = _still_xml([1, 2]).replace('Category="Count"', 'Category="Other"')
    p = _write_brml(tmp_path / "m.brml", {"Experiment0/RawData0.xml": no_scan})

    def boom(*a, **k):
        raise AssertionError("メタ情報のためにフレームを組み立てた")

    monkeypatch.setattr(brml, "_frames_of", boom)
    meta = read_pattern_metadata(p)
    assert meta["wavelength"] == pytest.approx(0.7093)
    assert meta["radius_mm"] == pytest.approx(280.0)


def test_metadata_still_refuses_doctype(tmp_path):
    evil = _still_xml([1, 2]).replace(
        '<?xml version="1.0"?>', '<?xml version="1.0"?><!DOCTYPE RawData [<!ENTITY x "y">]>'
    )
    p = _write_brml(tmp_path / "e.brml", {"Experiment0/RawData0.xml": evil})
    with pytest.raises(ValueError, match="DOCTYPE"):
        brml.read_brml_metadata(p)


def _patch_zip_headers(path: pathlib.Path, *, method: int | None = None, flags: int | None = None):
    """zip の全メンバのヘッダの圧縮方式・フラグを書き換える (deflate64・暗号化の模擬)。"""
    import struct

    b = bytearray(path.read_bytes())
    for sig, off in ((b"PK" + bytes([3, 4]), 6), (b"PK" + bytes([1, 2]), 8)):
        i = b.find(sig)
        while i >= 0:
            if flags is not None:
                struct.pack_into("<H", b, i + off, flags)
            if method is not None:
                struct.pack_into("<H", b, i + off + 2, method)
            i = b.find(sig, i + 4)
    path.write_bytes(bytes(b))
    return path


@pytest.mark.parametrize("kw", [{"method": 9}, {"flags": 1}], ids=["deflate64", "encrypted"])
def test_unreadable_zip_member_is_a_value_error(tmp_path, kw):
    p = tmp_path / "z.brml"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_STORED) as z:
        z.writestr("Experiment0/RawData0.xml", _still_xml([1, 2]))
    _patch_zip_headers(p, **kw)
    with pytest.raises(ValueError, match="RawData0"):
        brml.read_brml(p)


# ------------------------------------------------------- 実データ (ローカルのみ)


def _long(p: pathlib.Path) -> pathlib.Path:
    # Bruker のファイル名は長く、worktree の下では Windows の MAX_PATH (260) を超える
    return pathlib.Path("\\\\?\\" + str(p)) if os.name == "nt" else p


_DATA = (
    pathlib.Path(__file__).resolve().parents[2]
    / "docs"
    / "benchmark"
    / "testdata"
    / "battery_operando"
)
_POUCH = _long(_DATA / "pouch" / "02b Reference Data Pouch CustomCells - Operando Cycling")
_POUCH_BRML = _POUCH / "NMC Pouch CustomCells Mo fGM LE2min 30V-42V-30V C-5 18mA run 8.brml"
_POUCH_CSV = (
    _POUCH / "NMC Pouch CustomCells Mo fGM LE2min 30V-42V-30V C-5 18mA run 8--DataLogger.csv"
)
_LRCS = _long(
    _DATA
    / "lrcs"
    / "02a Reference Data LRCS Cell - Single Scans"
    / "LRCScell_Mo_fGM_2x4_Eiger-214mm_20deg_60s.brml"
)


@pytest.mark.skipif(
    not _POUCH_BRML.exists(), reason="Bruker Battery_Operando 未配置 (docs/benchmark/README.md)"
)
def test_real_pouch_operando_324_frames_synced():
    f = brml.read_brml(_POUCH_BRML)
    assert len(f.frames) == 324  # 充電 154 + 定電圧 15 + 放電 155
    assert f.warnings == ()
    fr0 = f.frames[0]
    assert fr0.two_theta.shape == (979,)
    assert fr0.two_theta[0] == pytest.approx(7.0001)
    starts = [fr.started for fr in f.frames]
    assert all(s is not None for s in starts)
    gaps = np.diff([s.timestamp() for s in starts])
    assert np.all((gaps > 110) & (gaps < 140))  # ~120 s 周期 (区間の切れ目も含む)
    # 走査に載った電圧の平均 と DataLogger の補間値 (埋め込み・CSV の両方) が mV で一致
    v_scan = np.array([fr.channels["modeActualVoltage"].mean() for fr in f.frames])
    v_log = brml.frame_logger_values(f.frames, f.logger, "modeActualVoltage")
    assert np.nanmax(np.abs(v_scan - v_log)[1:]) < 0.01
    v_csv = brml.frame_logger_values(
        f.frames, brml.read_datalogger_csv(_POUCH_CSV), "modeActualVoltage"
    )
    assert np.nanmax(np.abs(v_scan - v_csv)[1:]) < 0.01
    assert v_scan.max() == pytest.approx(4.2, abs=0.01)


@pytest.mark.skipif(
    not _LRCS.exists(), reason="Bruker Battery_Operando 未配置 (docs/benchmark/README.md)"
)
def test_real_lrcs_still_scan():
    tt, y = load_pattern(_LRCS, "BRML")
    assert tt.shape == y.shape == (989,)
    assert tt[0] == pytest.approx(7.1695069)
    assert tt[-1] == pytest.approx(26.810629, abs=1e-6)
    meta = read_pattern_metadata(_LRCS)
    assert meta["anode"] == "Mo"
