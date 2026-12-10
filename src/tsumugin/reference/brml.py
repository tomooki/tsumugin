"""Bruker DIFFRAC ``.brml`` (XML の zip) を読み、フレーム列と DataLogger を返す。🔵

設計 ``docs/design/topas-cell-layer-corrections/architecture.md`` §7.3 (T6)。Bruker 配布
``Battery_Operando.zip`` の実データで観測した 2 つの形を扱う:

- **still scan** (1D 検出器を止めて 1 回露光; LRCS セル): ``<Datum>`` 1 本が
  「計数時間, 吸収係数, 強度 N 個」。2θ 軸は ``ScaleAxisInfo`` の ``Start``/``Stop``/``Increment``。
- **繰り返し走査** (operando; パウチセル): ``<Datum>`` が 2θ の 1 ステップ 1 本で、1 走査分
  (``ScanAxisInfo`` の点数) の整数倍が 1 本の RawData に連結されている (充電・定電圧・放電の
  区間ごとに 1 本)。各ステップにポテンショスタットの記録 (電圧・電流・ステップ経過時間) が載る。

**フレームの時刻**: Bruker は繰り返し走査を ``Experiment0`` に 1 走査 1 本へ分割した複製
(``DataRoute`` が ``RouteFlag="Final"``・``ProcLevel="2"`` の処理済みデータ) も書くが、その
``TimeStampStarted`` は**書き出し時刻** (324 本が 0.6 s 内に並ぶ) で取得時刻ではない。そこで
分割前の区間の ``TimeStampStarted`` に、ポテンショスタットのステップ経過時間 (``modeElapsedTime``)
の差を足してフレームの開始時刻とする。実データ (パウチ 324 フレーム) での実測:

- 走査に載った電圧の平均と埋め込み DataLogger の補間値の差は中央値 0.4 mV (最大 7.6 mV は充電開始直後)。
- ただしこの時刻は DataLogger 自身の ``modeElapsedTime`` に対して **6–7 s 遅れる** (区間ごとにほぼ一定)。
  ``TimeStampStarted`` が最初のステップの記録より後に打たれるためと見られる。C/5 では電圧にして
  1 mV 未満だが、速い掃引では効く。**フレームの電圧は走査に載った記録 (``channels``) を第一に使う**。
- PSD の連続走査では 2θ の 1 点が 19.2 s (``TimePerStepEffective``) かけて積算されるので、
  フレームの「時刻」はそもそも ±10 s 程度の幅を持つ。
- フレームの長さ (``duration_s``) は最初のステップから最後のステップの終わりまで =
  経過時間の差 + 1 ステップ (経過時間の刻みの中央値; 実データ 0.105 s)。``TimePerStepEffective``
  (19.2 s) は足さない — 区間の ``DurationSec`` (98.4 s) が経過時間の差 (97.8 s) + 刻みと合い、19.2 s を
  足した長さとは合わない。
- 経過時間は区間 (RawData) の中で単調に増える前提で使う。途中で減ったら (リセット) その走査以降は
  時刻を付けない (警告)。

分割コピーしか無いファイルは時刻を ``None`` にする (捏造しない)。

**信頼しない入力として読む**: zip はディスクへ展開せずメンバをメモリで読み (パス横断が起きない)、
メンバの大きさに上限を置き、``<!DOCTYPE`` を含む XML は拒否する (実体宣言は DOCTYPE の中にしか
書けないので、外部実体・実体の膨張を構文の手前で止める)。

RAW4.00 (``.raw`` バイナリ) は扱わない。
"""

from __future__ import annotations

import csv
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Sequence

import numpy as np

#: zip メンバ 1 つの展開後の上限 [byte]。実データ最大は ~12 MB (15 万ステップの RawData)。
MAX_MEMBER_BYTES = 256 * 1024 * 1024
#: RawData メンバの合計の上限 [byte] (メンバは全部メモリに載る)。実データ (パウチ 324 フレーム) で ~50 MB。
MAX_TOTAL_BYTES = 1024 * 1024 * 1024

_RAWDATA_RE = re.compile(r"^Experiment(\d+)/RawData(\d+)\.xml$")
_ELAPSED = "modeElapsedTime"


@dataclass(frozen=True)
class BrmlFrame:
    """1 フレーム (1 走査) の観測パターン。

    :param two_theta: 2θ [度]
    :param intensity: 強度 (ファイルの値そのまま; still scan の Eiger は非整数)
    :param started: 取得開始時刻 (オフセット付き)。分からなければ ``None``
    :param duration_s: 取得にかかった時間 [s]。分からなければ ``None``
    :param channels: ステップごとの記録 (``LogicName`` → 配列; 例 ``modeActualVoltage``)。still scan は空
    :param source: 出どころ (``Experiment2/RawData1.xml[0:979]``)
    """

    two_theta: np.ndarray
    intensity: np.ndarray
    started: datetime | None
    duration_s: float | None
    channels: Mapping[str, np.ndarray]
    source: str

    @property
    def mid_time(self) -> datetime | None:
        """取得の中央時刻 (DataLogger との突き合わせに使う)。"""
        if self.started is None:
            return None
        return self.started + timedelta(seconds=(self.duration_s or 0.0) / 2.0)


@dataclass(frozen=True)
class DataLogger:
    """ポテンショスタット等の時系列 (``.brml`` 内の DataLoggerScan か ``--DataLogger.csv``)。

    :param started: ``TimeStamp`` = 0 の時刻。``.brml`` 内はオフセット付き、CSV はオフセットが
        書かれていないので壁時計 (naive, 秒単位)
    :param columns: ``TimeStamp`` [s] と記録名 (``LogicName``; CSV の ``装置(名前)`` は括弧の中) → 配列
    """

    started: datetime | None
    columns: Mapping[str, np.ndarray]


@dataclass(frozen=True)
class BrmlFile:
    """``.brml`` 1 本を読んだ結果。"""

    frames: tuple[BrmlFrame, ...]
    logger: DataLogger | None
    metadata: Mapping[str, object]
    warnings: tuple[str, ...] = field(default=())


# ------------------------------------------------------------------ zip / XML


def _open_zip(path: str | Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ValueError(
            f".brml は zip でなければなりません ({path}; RAW4.00 は未対応): {exc}"
        ) from exc


def _read_member(z: zipfile.ZipFile, name: str) -> bytes:
    info = z.getinfo(name)
    if info.file_size > MAX_MEMBER_BYTES:
        raise ValueError(
            f".brml のメンバ {name} が大きすぎます ({info.file_size} > {MAX_MEMBER_BYTES} byte)"
        )
    try:
        with z.open(info) as fh:
            data = fh.read(MAX_MEMBER_BYTES + 1)
    except (NotImplementedError, RuntimeError, zipfile.BadZipFile) as exc:
        # deflate64 等の未対応の圧縮 (NotImplementedError)・暗号化 (RuntimeError)・CRC 不一致
        raise ValueError(f".brml のメンバ {name} を読めません: {exc}") from exc
    if len(data) > MAX_MEMBER_BYTES:  # 宣言の大きさを偽ったメンバ
        raise ValueError(f".brml のメンバ {name} が大きすぎます (> {MAX_MEMBER_BYTES} byte)")
    return data


def _parse_xml(data: bytes, name: str):
    import xml.etree.ElementTree as ET

    # 下の DOCTYPE の検査はバイト列の照合なので、UTF-8 (と ASCII 互換) でなければ素通りする —
    # UTF-16/32 (BOM か NUL を含む) のメンバは読まない (DIFFRAC は UTF-8 で書く)。
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in data:
        raise ValueError(f".brml のメンバ {name} が UTF-8 ではありません (読みません)")
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError(f".brml のメンバ {name} に DOCTYPE/ENTITY 宣言があります (読みません)")
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f".brml のメンバ {name} の XML 解析に失敗しました: {exc}") from exc


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    # .NET は小数秒を 7 桁で書く。datetime は 6 桁まで。
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.strip())
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _float(elem, tag: str) -> float | None:
    t = elem.findtext(tag) if elem is not None else None
    return float(t) if t not in (None, "") else None


# ------------------------------------------------------------------- RawData


@dataclass(frozen=True)
class _Columns:
    count: tuple[int, int]  # (Start, Length)
    two_theta: int | None
    absorption: int | None
    measured_time: int | None
    channels: tuple[tuple[str, int], ...]
    fixed: tuple[tuple[str, int], ...]


def _columns(route, name: str) -> _Columns | None:
    """``DataViews`` から列の割り当てを読む。強度 (Category=Count) の列が無ければ ``None``。"""
    xsi_type = "{http://www.w3.org/2001/XMLSchema-instance}type"
    count: list[tuple[int, int]] = []
    two_theta = absorption = measured_time = None
    channels: list[tuple[str, int]] = []
    fixed: list[tuple[str, int]] = []
    for view in route.findall("DataViews/RawDataView"):
        start = int(view.get("Start", "0"))
        length = int(view.get("Length", "1"))
        kind = view.get(xsi_type, "")
        if kind == "FixedRawDataView":
            logic = view.get("LogicName", "")
            if logic == "AbsorptionFactor":
                absorption = start
            elif logic == "MeasuredTime":
                measured_time = start
            fixed.append((logic, start))
        elif kind == "VaryingRawDataView":
            for fd in view.iter("FieldDefinitions"):
                if fd.get("AxisId") == "TwoTheta" or fd.get("FieldName") == "TwoTheta":
                    two_theta = start
        elif kind == "RecordedRawDataView":
            rec = view.find("Recording")
            if rec is None:
                continue
            if rec.get("Category") == "Count":
                count.append((start, length))
            elif length == 1:
                channels.append((rec.get("LogicName", f"col{start}"), start))
    if not count:
        return None
    if len(count) > 1:
        raise ValueError(
            f"{name}: 強度 (Category=Count) の列が {len(count)} 組あります (どれか決められません)"
        )
    return _Columns(count[0], two_theta, absorption, measured_time, tuple(channels), tuple(fixed))


def _datum_array(route, name: str) -> np.ndarray:
    rows = [d.text.split(",") for d in route.findall("Datum") if d.text]
    if not rows:
        raise ValueError(f"{name}: <Datum> がありません")
    width = len(rows[0])
    if any(len(r) != width for r in rows):
        raise ValueError(f"{name}: <Datum> の列数がそろっていません")
    return np.asarray(rows, dtype=float)


def _axis(scan_info, tag: str, name: str) -> tuple[float, float, float] | None:
    for ax in scan_info.findall(f"{tag}/*"):
        if ax.get("AxisId") == "TwoTheta" or ax.get("AxisName") == "TwoTheta":
            start, stop, inc = _float(ax, "Start"), _float(ax, "Stop"), _float(ax, "Increment")
            if start is None or stop is None or not inc:
                raise ValueError(f"{name}: 2θ 軸の Start/Stop/Increment が欠けています")
            return start, stop, inc
    return None


def _n_points(start: float, stop: float, inc: float, name: str) -> int:
    span = (stop - start) / inc
    n = int(round(span)) + 1
    if n < 1 or abs(span - (n - 1)) > 1e-3:
        raise ValueError(
            f"{name}: 2θ 軸の Stop ({stop}) が Start ({start}) + 整数 × Increment ({inc}) になっていません"
        )
    return n


def _check_absorption(a: np.ndarray, cols: _Columns, name: str) -> None:
    if cols.absorption is not None and not np.allclose(a[:, cols.absorption], 1.0):
        raise ValueError(
            f"{name}: AbsorptionFactor が 1 でないステップがあります (減衰器の係数の掛け方を確かめていないため読みません)"
        )


def _frames_of(root, name: str, warnings: list[str], *, keep_time: bool) -> list[BrmlFrame]:
    route = root.find("DataRoutes/DataRoute")
    if route is None:
        return []
    cols = _columns(route, name)
    if cols is None:
        return []
    status = (root.findtext("MeasurementStatus") or "").strip()
    if status and status != "Measured":
        warnings.append(f"{name}: MeasurementStatus={status} の走査を飛ばしました")
        return []
    scan_info = route.find("ScanInformation")
    sub = route.find("SubScans/SubScanInfo")
    t0 = _parse_time(sub.get("TimeStampStarted") if sub is not None else None)
    if t0 is None:
        t0 = _parse_time(root.findtext("TimeStampStarted"))
    if not keep_time:
        t0 = None
    a = _datum_array(route, name)
    _check_absorption(a, cols, name)
    c0, clen = cols.count

    if clen > 1:  # still scan: 1 本の Datum に強度 N 個
        axis = _axis(scan_info, "ScaleAxes", name) or _axis(scan_info, "ScanAxes", name)
        if axis is None:
            raise ValueError(f"{name}: 2θ の ScaleAxisInfo がありません")
        n = _n_points(*axis, name)
        if n != clen:
            raise ValueError(f"{name}: 2θ 軸の点数 {n} と強度の個数 {clen} が食い違います")
        if len(a) > 1 and t0 is not None:
            # 露光の間の空き時間が分からない — 2 本目以降の開始時刻を MeasuredTime の累積で作らない
            warnings.append(
                f"{name}: still scan に {len(a)} 本の露光があります — 2 本目以降に時刻を付けません"
            )
        frames = []
        for i, row in enumerate(a):
            tt = axis[0] + axis[2] * np.arange(n)
            dur = float(row[cols.measured_time]) if cols.measured_time is not None else None
            frames.append(
                BrmlFrame(
                    tt,
                    row[c0 : c0 + clen].copy(),
                    t0 if i == 0 else None,
                    dur,
                    MappingProxyType({}),
                    name,
                )
            )
        return frames

    axis = _axis(scan_info, "ScanAxes", name)
    if axis is None:
        raise ValueError(f"{name}: 2θ の ScanAxisInfo がありません")
    npts = _n_points(*axis, name)
    nsweep, rest = divmod(len(a), npts)
    if rest:
        warnings.append(
            f"{name}: 最後の走査が {rest} 点で途切れています (1 走査 {npts} 点) — 完了した {nsweep} 走査だけ読みました"
        )
    expected_tt = axis[0] + axis[2] * np.arange(npts)
    elapsed_col = dict(cols.channels).get(_ELAPSED)
    first_bad = nsweep  # 経過時間が初めて減った走査 (以降は時刻を付けない)
    if elapsed_col is not None:
        dec = np.flatnonzero(np.diff(a[: nsweep * npts, elapsed_col]) < 0)
        if dec.size:
            first_bad = int(dec[0] + 1) // npts
            warnings.append(
                f"{name}: 走査 {first_bad} で {_ELAPSED} が減っています (区間の途中でリセット?) — "
                f"走査 {first_bad} 以降に時刻を付けません"
            )
    frames = []
    for k in range(nsweep):
        block = a[k * npts : (k + 1) * npts]
        if cols.two_theta is not None:
            tt = block[:, cols.two_theta].copy()
            if not np.allclose(tt, expected_tt, atol=max(1e-3, 0.05 * abs(axis[2]))):
                raise ValueError(f"{name}: 走査 {k} の 2θ 位置が ScanAxisInfo の軸と食い違います")
        else:
            tt = expected_tt.copy()
        started = duration = None
        if elapsed_col is not None:
            el = block[:, elapsed_col]
            steps = np.diff(el)
            if not (steps < 0).any():
                step = float(np.median(steps)) if steps.size else 0.0
                duration = float(el[-1] - el[0]) + step  # 最後のステップの終わりまで
            if t0 is not None and k < first_bad:
                started = t0 + timedelta(seconds=float(el[0] - a[0, elapsed_col]))
        elif k == 0:
            started = t0
        chans = MappingProxyType({n: block[:, c].copy() for n, c in cols.channels})
        frames.append(
            BrmlFrame(
                tt,
                block[:, c0].copy(),
                started,
                duration,
                chans,
                f"{name}[{k * npts}:{(k + 1) * npts}]",
            )
        )
    if elapsed_col is None and nsweep > 1 and t0 is not None:
        warnings.append(f"{name}: {_ELAPSED} の記録が無いので 2 走査目以降に時刻を付けません")
    return frames


def _logger_of(root) -> DataLogger | None:
    route = root.find("DataRoutes/DataRoute")
    if route is None:
        return None
    scan_info = route.find("ScanInformation")
    if scan_info is None or "DataLogger" not in (scan_info.get("ScanName") or ""):
        return None
    a = _datum_array(route, "DataLogger")
    cols: dict[str, np.ndarray] = {}
    xsi_type = "{http://www.w3.org/2001/XMLSchema-instance}type"
    for view in route.findall("DataViews/RawDataView"):
        start = int(view.get("Start", "0"))
        rec = view.find("Recording")
        logic = rec.get("LogicName") if rec is not None else view.get("LogicName")
        if logic and view.get(xsi_type) != "VaryingRawDataView" and start < a.shape[1]:
            cols.setdefault(logic, a[:, start].copy())
    if "TimeStamp" not in cols:
        return None
    sub = route.find("SubScans/SubScanInfo")
    started = _parse_time(sub.get("TimeStampStarted") if sub is not None else None)
    return DataLogger(started, MappingProxyType(cols))


def _join_loggers(loggers: list[DataLogger], warnings: list[str]) -> DataLogger | None:
    """埋め込み DataLogger が複数あれば絶対時刻で 1 本に連結する (Experiment ごとに 1 本書かれる)。"""
    if len(loggers) <= 1:
        return loggers[0] if loggers else None
    if any(lg.started is None for lg in loggers):
        warnings.append(
            f"DataLogger が {len(loggers)} 本ありますが開始時刻の無いものがあるので先頭の 1 本だけ使います"
        )
        return loggers[0]
    loggers = sorted(loggers, key=lambda lg: lg.started)
    base = loggers[0].started
    keys = set.intersection(*(set(lg.columns) for lg in loggers))
    dropped = set.union(*(set(lg.columns) for lg in loggers)) - keys
    parts: dict[str, list[np.ndarray]] = {k: [] for k in keys}
    for j, lg in enumerate(loggers):
        t = np.asarray(lg.columns["TimeStamp"], dtype=float) + (lg.started - base).total_seconds()
        if j:  # 前の 1 本の終わりとの間に nan の行を挟む — 記録の無い間を跨いで補間させない
            gap = (parts["TimeStamp"][-1][-1] + t[0]) / 2.0
            for k in keys:
                parts[k].append(np.array([gap if k == "TimeStamp" else np.nan]))
        for k in keys:
            parts[k].append(t if k == "TimeStamp" else np.asarray(lg.columns[k], dtype=float))
    cols = {k: np.concatenate(v) for k, v in parts.items()}
    msg = f"DataLogger {len(loggers)} 本を絶対時刻で連結しました"
    if dropped:
        msg += f" (全部には無い記録を外しました: {sorted(dropped)})"
    warnings.append(msg)
    return DataLogger(base, MappingProxyType(cols))


def _metadata(root) -> dict[str, object]:
    meta: dict[str, object] = {}
    for tag, key in (
        ("WaveLengthAlpha1", "wavelength"),
        ("WaveLengthAlpha2", "wavelength_ka2"),
        ("WaveLengthRatio", "ka2_ratio"),
    ):
        e = root.find(f".//{tag}")
        if e is not None and e.get("Value"):
            meta[key] = float(e.get("Value"))
    anode = root.findtext(".//TubeMaterial")
    if anode:
        meta["anode"] = anode.strip()
    radii = {
        float(e.get("Value"))
        for track in ("PrimaryTracks", "SecondaryTracks")
        for e in root.findall(f".//{track}/TrackInfoData/Radius")
        if e.get("Value")
    }
    if len(radii) == 1:  # 一次側・二次側で違うなら名乗らない
        meta["radius_mm"] = radii.pop()
    if "wavelength" in meta:
        meta["radiation"] = "xray_lab"
    return meta


def _iter_rawdata(path: str | Path):
    """``Experiment*/RawData*.xml`` を番号順に ``(名前, XML の根)`` で 1 本ずつ読む (上限・DOCTYPE 拒否つき)。"""
    with _open_zip(path) as z:
        entries = sorted(
            (int(m.group(1)), int(m.group(2)), n)
            for n in z.namelist()
            if (m := _RAWDATA_RE.match(n))
        )
        total = 0
        for _, _, n in entries:
            data = _read_member(z, n)
            total += len(data)  # 宣言でなく実際に読んだ量で数える (宣言は偽れる)
            if total > MAX_TOTAL_BYTES:
                raise ValueError(f".brml の RawData の合計が大きすぎます (> {MAX_TOTAL_BYTES} byte)")
            yield n, _parse_xml(data, n)


def read_brml(path: str | Path) -> BrmlFile:
    """``.brml`` を読み、フレーム列・埋め込みの DataLogger・装置メタ情報を返す。

    フレームの順は ``Experiment`` 番号、``RawData`` 番号、走査の順。処理済みの ``DataRoute``
    (``RouteFlag`` が ``Measured`` でない / ``ProcLevel`` が 0 でない; Bruker が分割した複製) は、
    測定そのままの走査があれば読まない。

    :raises ValueError: zip でない・XML が壊れている/DOCTYPE を持つ・軸と強度が食い違う・
        AbsorptionFactor が 1 でない・回折の走査が 1 本も無い
    """
    warnings: list[str] = []
    roots = list(_iter_rawdata(path))

    def is_derived(root) -> bool:
        route = root.find("DataRoutes/DataRoute")
        return route is not None and (
            route.get("RouteFlag", "Measured") != "Measured" or route.get("ProcLevel", "0") != "0"
        )

    loggers: list[DataLogger] = []
    originals, splits = [], []
    for name, root in roots:
        lg = _logger_of(root)
        if lg is not None:
            loggers.append(lg)
            continue
        (splits if is_derived(root) else originals).append((name, root))
    logger = _join_loggers(loggers, warnings)

    frames: list[BrmlFrame] = []
    for name, root in originals:
        frames.extend(_frames_of(root, name, warnings, keep_time=True))
    if not frames and splits:
        for name, root in splits:
            frames.extend(_frames_of(root, name, warnings, keep_time=False))
        if frames:
            warnings.append(
                "分割済みの複製 (処理済みの DataRoute) しかありません — その TimeStampStarted は書き出し時刻なので"
                "フレームに時刻を付けません"
            )
    if not frames:
        raise ValueError(f".brml に回折の走査がありません: {path}")
    metadata: dict[str, object] = {}
    for _, root in roots:  # 装置情報は RawData ごとに複写されている。最初に波長を持つものを採る
        metadata = _metadata(root)
        if "wavelength" in metadata:
            break
    return BrmlFile(tuple(frames), logger, MappingProxyType(metadata), tuple(warnings))


def load_brml(path: str | Path) -> tuple[np.ndarray, np.ndarray]:
    """フレームが 1 つだけの ``.brml`` を ``(two_theta[deg], intensity)`` で返す (``load_pattern`` 用)。

    :raises ValueError: フレームが 2 つ以上 (operando 系列は ``export_brml_frames`` でフレームごとの
        ファイルに書き出して ``FrameSpec`` に渡す)
    """
    f = read_brml(path)
    if len(f.frames) != 1:
        raise ValueError(
            f".brml に {len(f.frames)} フレームあります — export_brml_frames でフレームごとに書き出してください"
        )
    return f.frames[0].two_theta, f.frames[0].intensity


def read_brml_metadata(path: str | Path) -> dict[str, object]:
    """``.brml`` の装置メタ情報 (波長・Kα2 比・管球・ゴニオ半径) だけを読む。

    波長を持つ RawData が見つかったところで読むのをやめる (フレームは組み立てない; 走査の無い
    ファイルでも読める)。見つからなければ最後に読んだものの情報 (空かもしれない)。
    """
    meta: dict[str, object] = {}
    for _, root in _iter_rawdata(path):
        meta = _metadata(root)
        if "wavelength" in meta:
            break
    return meta


# ----------------------------------------------------------------- DataLogger


_CSV_START_RE = re.compile(
    r"date=\w+,\s*(?P<date>\w+ \d+, \d{4}).*?timestamp\(start\)=(?P<time>[\d:]+ [AP]M)"
)


def read_datalogger_csv(path: str | Path) -> DataLogger:
    """DIFFRAC が書く ``…--DataLogger.csv`` (``sep=;``・2 行目に開始日時・列名・単位行) を読む。

    開始日時はオフセットの無い壁時計 (秒単位) なので ``started`` は naive。列名 ``装置(名前)`` は
    括弧の中の名前で引く (同じ名前が 2 装置にあれば ``装置(名前)`` のまま)。
    """
    lines = Path(path).read_text(encoding="utf-8-sig", errors="replace").splitlines()
    if lines and lines[0].lower().startswith("sep="):
        lines = lines[1:]
    if len(lines) < 3:
        raise ValueError(f"DataLogger CSV が短すぎます: {path}")
    started = None
    m = _CSV_START_RE.search(lines[0])
    if m:
        started = datetime.strptime(f"{m.group('date')} {m.group('time')}", "%B %d, %Y %I:%M:%S %p")
    header = [h.strip() for h in next(csv.reader([lines[1]], delimiter=";"))]
    body = [r for r in csv.reader(lines[3:], delimiter=";") if r and r[0].strip()]
    names = []
    for h in header:
        mm = re.fullmatch(r"[^()]+\((.+)\)", h)
        names.append(mm.group(1) if mm else h)
    cols: dict[str, np.ndarray] = {}
    for j, (full, short) in enumerate(zip(header, names)):
        if not full:
            continue
        key = short if names.count(short) == 1 else full
        cols[key] = np.asarray(
            [float(r[j]) if j < len(r) and r[j].strip() else np.nan for r in body]
        )
    if "TimeStamp" not in cols:
        raise ValueError(f"DataLogger CSV に TimeStamp 列がありません: {path}")
    return DataLogger(started, MappingProxyType(cols))


def frame_logger_values(
    frames: Sequence[BrmlFrame], logger: DataLogger, channel: str
) -> np.ndarray:
    """各フレームの中央時刻で DataLogger の ``channel`` を線形補間する。

    時刻の分からないフレーム・ロガーの範囲外のフレームは ``nan`` (外挿しない)。ロガーの開始が
    naive (CSV) のときは、フレームの時刻からオフセットを外した壁時計どうしで比べる (同じ装置 PC の
    時計で書かれている前提)。

    :raises KeyError: ``channel`` がロガーに無い
    """
    if channel not in logger.columns:
        raise KeyError(
            f"DataLogger に {channel!r} がありません (あるもの: {sorted(logger.columns)})"
        )
    t = np.asarray(logger.columns["TimeStamp"], dtype=float)
    y = np.asarray(logger.columns[channel], dtype=float)
    out = np.full(len(frames), np.nan)
    if logger.started is None:
        return out
    for i, fr in enumerate(frames):
        mid = fr.mid_time
        if mid is None:
            continue
        if logger.started.tzinfo is None:
            mid = mid.replace(tzinfo=None)
        elif mid.tzinfo is None:
            continue
        rel = (mid - logger.started).total_seconds()
        if t[0] <= rel <= t[-1]:
            out[i] = float(np.interp(rel, t, y))
    return out


def logger_table(
    frames: Sequence[BrmlFrame], logger: DataLogger | None
) -> dict[str, np.ndarray]:
    """ロガーの全記録 (``TimeStamp``・``SyncPoint`` を除く) を各フレームの中央時刻で補間する。"""
    if logger is None:
        return {}
    return {
        n: frame_logger_values(frames, logger, n)
        for n in logger.columns
        if n not in ("TimeStamp", "SyncPoint")
    }


# --------------------------------------------------------------------- export


def export_brml_frames(
    path: "str | Path | BrmlFile",
    out_dir: str | Path,
    *,
    stem: str | None = None,
    logger: DataLogger | None = None,
    logged: Mapping[str, np.ndarray] | None = None,
) -> list[Path]:
    """フレームを 1 本ずつ 2 列の ``.xy`` (``FrameSpec(data_format="XY")`` で読める) に書き出す。

    隣に ``<stem>_frames.csv`` を書く: ``index, file, started, duration_s``、各記録のフレーム平均
    (``mean_<名前>``)、DataLogger の中央時刻での補間値 (``logger_<名前>``; ``logger`` を渡すか
    ``.brml`` に埋め込まれているとき)。σ は書かない (ファイルが持たない — 捏造しない)。

    :param path: ``.brml`` のパス、または読み終えた `BrmlFile` (② が 1 回だけ読むため)
    :param logged: `logger_table` の結果 (② が計算済みのものを渡す; 無ければここで補間する)
    :returns: 書いた ``.xy`` のパス (フレーム順)
    """
    f = path if isinstance(path, BrmlFile) else read_brml(path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = stem or (Path(path).stem if not isinstance(path, BrmlFile) else "brml")
    if logged is None:
        logged = logger_table(f.frames, logger or f.logger)
    chan_names = sorted({n for fr in f.frames for n in fr.channels})
    paths: list[Path] = []
    rows: list[list[str]] = []
    for i, fr in enumerate(f.frames):
        p = out / f"{stem}_f{i:04d}.xy"
        np.savetxt(p, np.column_stack([fr.two_theta, fr.intensity]), fmt="%.6f %.6f")
        paths.append(p)
        row = [str(i), p.name, fr.started.isoformat() if fr.started else "", _fmt(fr.duration_s)]
        row += [
            _fmt(float(np.mean(fr.channels[n]))) if n in fr.channels else "" for n in chan_names
        ]
        row += [_fmt(float(v[i])) for v in logged.values()]
        rows.append(row)
    header = ["index", "file", "started", "duration_s"]
    header += [f"mean_{n}" for n in chan_names] + [f"logger_{n}" for n in logged]
    with open(out / f"{stem}_frames.csv", "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)
    return paths


def _fmt(v: float | None) -> str:
    return "" if v is None or not np.isfinite(v) else repr(float(v))
