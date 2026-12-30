"""既知量の相を実測パターンへ足す (検出限界の陽性対照, #262 要望 3)。

主相の fit (.gpx) の写しへ相を 1 つ加え、GSAS-II に**精密化なしで**計算させた強度の差を観測へ足す。
装置・スケール・ゼロ点・選択配向の扱いは主相の fit がそのまま運ぶ。強度は Scale に比例するので計算は
1 回だけで、量ごとに倍率を掛ける。量は重量分率で、GSAS-II の定義 ``w = S·M / Σ S·M`` (M = 単位胞の質量)
に合わせる (主相の fit に入っている結晶相だけが分母 — 非晶質や見落とした相は数えない)。

**仮定** (結果を読むときの前提): 線幅は、指定が無ければ主相 (質量の最も多い相) の等方サイズ・微小歪みと
同じ。実際の少数相が細かい粒子なら、検出限界はここで測る値より悪い。

信頼性: 🔵 Issue #262 (文献構造の相を注入して同じ手順で選ぶ)。
"""

from __future__ import annotations

import dataclasses
import math
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping, Sequence

import numpy as np

from ...errors import GSASUnavailableError, InjectionError
from ..model import FrameSpec

if TYPE_CHECKING:
    from ...autorietveld.model import AutoRietveldResult, PhaseSpec
    from .detection import DetectionConfig

__all__ = ["Injector", "gsas_injector", "inject_pattern"]

#: (元のフレーム, その主相の fit, 足す相, 重量分率の列, 書き出し先, 設定) → 重量分率ごとのフレーム。
#: 重量分率 0 も含めて書き出す (陰性対照も同じ経路を通す)。
Injector = Callable[
    [FrameSpec, "AutoRietveldResult", "PhaseSpec", Sequence[float], str, "DetectionConfig"],
    Mapping[float, FrameSpec],
]


def inject_pattern(
    y: np.ndarray, esd: np.ndarray, added: np.ndarray, *, gof: float, seed: "int | None",
) -> "tuple[np.ndarray, np.ndarray]":
    """観測 ``(y, esd)`` に計算強度 ``added`` を足した ``(y, esd)`` を返す。

    足した強度の分散は ``k·added``。``k`` (強度 1 あたりの分散) は元データの ``esd² ≈ c + k·y`` の傾きから
    読む — 点ごとの ``esd²/y`` は背景を引いたデータで発散する。計数雑音も ``seed`` から足す (None なら足さない)。
    esd を過大評価したデータ (GOF < 1) では実際の雑音は ``GOF·esd`` なので同じ割合を掛ける。GOF > 1 はモデルの
    合わせ残しなので 1 で止める。

    ``esd`` が非有限の点は強度 0 以下で重みの付かなかった点。足して正になれば fit に入るので、同じ直線から
    esd を与える。
    """
    y, esd = np.asarray(y, dtype=float), np.asarray(esd, dtype=float)
    added = np.clip(np.asarray(added, dtype=float), 0.0, None)
    known = np.isfinite(esd)
    if not known.any():
        raise InjectionError("観測パターンに重みのある点がありません")
    y0, var0 = y[known], esd[known] ** 2
    spread = float(np.var(y0))
    if spread > 0:
        k = max(float(np.mean((y0 - y0.mean()) * (var0 - var0.mean()))) / spread, 0.0)
    else:
        k = float(var0.mean() / y0.mean()) if y0.mean() > 0 else 0.0
    line = np.maximum(var0.mean() + k * (y - y0.mean()), var0.min())
    variance = np.where(known, np.where(known, esd, 0.0) ** 2, line) + k * added
    noise = np.zeros_like(y)
    if seed is not None:
        scale = min(gof, 1.0) if math.isfinite(gof) and gof > 0 else 1.0
        noise = np.random.default_rng(seed).standard_normal(y.size) * np.sqrt(k * added) * scale
    return y + added + noise, np.sqrt(variance)


def _isotropic(term: object, default: float) -> float:
    """HAP の Size / Mustrain から等方の値を読む (異方・一般化は代表値の等方成分)。"""
    try:
        value = float(term[1][0])  # type: ignore[index]
    except (TypeError, ValueError, IndexError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def _unit_intensity(
    gpx_path: str, minority: "PhaseSpec", cfg: "DetectionConfig", workdir: Path,
) -> "tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, Callable[[float], float]]":
    """``(x, y, esd, 足す相の計算強度 [基準量], 重量分率→倍率)`` を主相の fit から作る。"""
    try:
        from ...autorietveld.engine import _g2sc, _refine_once, _snap_special_positions

        g2sc = _g2sc()
    except ImportError as exc:
        raise GSASUnavailableError(
            "既知量の相を足すには GSAS-II が必要です (計算パターンを GSAS-II で作るため)"
        ) from exc

    work = workdir / "mix.gpx"
    shutil.copyfile(gpx_path, work)
    gpx = g2sc.G2Project(gpxfile=str(work))
    hists = gpx.histograms()
    if len(hists) != 1 or not str(hists[0].data["Instrument Parameters"][0]["Type"][0]).endswith("C"):
        raise InjectionError("既知量の相を足せるのは、角度分散の粉末ヒストグラム 1 本のフレームだけです")
    hist = hists[0]
    major = gpx.phases()
    if minority.phase_name in {p.name for p in major}:
        raise InjectionError(f"主相の fit に、足す相 {minority.phase_name!r} が既に入っています")

    snap = _snap_special_positions(minority, workdir / "special-positions")
    phase = gpx.add_phase(
        snap.path, phasename=minority.phase_name, histograms=[hist], fmthint=minority.format_hint)
    if cfg.injected_cell is not None:
        from ...autorietveld.cell_refine import _set_cell

        _set_cell(phase, cfg.injected_cell)

    def hap(p) -> dict:
        return p.data["Histograms"][hist.name]

    def scaled_mass(p) -> float:
        return float(hap(p)["Scale"][0]) * float(p.data["General"]["Mass"])

    total = sum(scaled_mass(p) for p in major if hap(p).get("Use", True))
    mass = float(phase.data["General"]["Mass"])
    if not (math.isfinite(total) and total > 0 and mass > 0):
        raise InjectionError("主相の fit のスケールが正でないため、足す量を重量分率で決められません")
    main = max(major, key=scaled_mass)
    size = cfg.crystallite_size_um or _isotropic(hap(main).get("Size"), 1.0)
    strain = cfg.microstrain if cfg.microstrain is not None else _isotropic(
        hap(main).get("Mustrain"), 1000.0)
    own = hap(phase)
    own["Size"][0], own["Size"][1][0] = "isotropic", float(size)
    own["Mustrain"][0], own["Mustrain"][1][0] = "isotropic", float(strain)

    gpx.data["Controls"]["data"]["max cyc"] = 0  # 計算だけ (パラメータは 1 つも動かさない)

    def ycalc(scale: float) -> np.ndarray:
        # 計算のたびに .gpx が読み直されるので、相もヒストグラムも引き直す (古い辞書へ書くと効かない)
        gpx.phase(minority.phase_name).data["Histograms"][hist.name]["Scale"] = [float(scale), False]
        try:
            _refine_once(gpx)
        except Exception as exc:  # GSAS は境界で多様な例外を投げる。名前付きにして返す
            raise InjectionError(f"足す相の計算パターンを作れませんでした: {exc}") from exc
        return np.ma.filled(np.ma.asarray(gpx.histogram(hist.name).data["data"][1][3], dtype=float), 0.0).copy()

    reference = total / mass  # この Scale で主相の合計と同じ質量 (= 50 wt%)
    unit = ycalc(reference) - ycalc(0.0)
    if not (np.all(np.isfinite(unit)) and unit.max() > 0):
        raise InjectionError(
            f"足す相 {minority.phase_name!r} の計算強度が使用域で 0 か非有限です (2θ 範囲と構造を確認)")
    d = hist.data["data"][1]
    x, y, w = (np.asarray(np.ma.getdata(d[k]), dtype=float) for k in range(3))
    with np.errstate(divide="ignore"):
        esd = np.where(w > 0, 1.0 / np.sqrt(np.where(w > 0, w, 1.0)), np.inf)
    return x, y, esd, unit, lambda wt: wt / (1.0 - wt)


def gsas_injector(
    frame: FrameSpec, base: "AutoRietveldResult", minority: "PhaseSpec",
    doses: Sequence[float], out_dir: str, cfg: "DetectionConfig",
) -> "dict[float, FrameSpec]":
    """既定の `Injector`: 主相の fit の .gpx から足す強度を計算し、量ごとに ``.xye`` を書き出す。

    返すフレームは元の 2θ 範囲・除外区間を引き継ぐ。吸収層の補正は .gpx の観測強度に適用済みなので
    引き継がない (2 重に掛けない)。

    :raises InjectionError: TOF・複数ヒストグラム・.gpx が無い・計算強度が出ない
    :raises GSASUnavailableError: GSAS-II が無い
    """
    if not base.gpx_path or not Path(base.gpx_path).is_file():
        raise InjectionError(
            "主相の fit の .gpx が無いため、既知量の相を足せません (足せるのは GSAS-II の fit だけ)")
    with tempfile.TemporaryDirectory(prefix="inject-") as tmp:
        x, y, esd, unit, factor = _unit_intensity(base.gpx_path, minority, cfg, Path(tmp))
    # 強度が正なのに重み 0 の点は、元データが使わないと決めた点 (xye では表せないので書かない)。強度 0 以下の
    # 点は読み込みで重みを失っただけなので書く (足しても 0 以下なら、また重み 0 で読まれる)
    keep = np.isfinite(esd) | (y <= 0)
    out: dict[float, FrameSpec] = {}
    for dose in doses:
        y2, esd2 = inject_pattern(
            y, esd, unit * factor(dose), gof=float(base.final_gof), seed=cfg.noise_seed)
        path = Path(out_dir) / f"{Path(frame.data_path).stem}_{dose_label(dose)}.xye"
        np.savetxt(path, np.column_stack([x, y2, esd2])[keep], fmt="%.8g")
        out[dose] = dataclasses.replace(
            frame, data_path=str(path), data_format="XYE", absorber_layers=(),
            label=f"{frame.label or Path(frame.data_path).name} + {dose:.4g} {minority.phase_name}",
        )
    return out


def dose_label(dose: float) -> str:
    """ファイル名に入れる量 (0.05 → ``w5pct``)。"""
    return f"w{100.0 * dose:.10g}pct"
