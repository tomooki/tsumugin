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
    読む — 点ごとの ``esd²/y`` は背景を引いたデータで発散する。esd が強度とともに増えないデータ (一定の esd など)
    では平均の比 ``⟨esd²⟩/⟨y⟩`` にする (雑音なしで足して甘い限界を出さない)。計数雑音も ``seed`` から足す (None なら足さない)。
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
    # esd を極端に大きくして無効にした点を外し (強いピークが外れても直線は変わらない)、強度の順に区切った
    # 中央値で直線を引く
    typical = known & (esd <= 10.0 * np.median(esd[known]))
    ys, variances = y[typical], esd[typical] ** 2
    bins = np.array_split(np.argsort(ys, kind="stable"), min(20, ys.size))
    y0 = np.array([np.median(ys[b]) for b in bins])
    var0 = np.array([np.median(variances[b]) for b in bins])
    covariance, spread = float(np.mean((y0 - y0.mean()) * (var0 - var0.mean()))), float(np.var(y0))
    k = covariance / spread if spread > 0 else 0.0
    if not k * float(np.ptp(y0)) > 1e-2 * float(var0.mean()):  # 分散が強度とともに増えていない (丸めの傾きを含む)
        k = float(var0.mean() / y0.mean()) if y0.mean() > 0 else math.nan
    if not (math.isfinite(k) and k > 0):
        raise InjectionError("観測の誤差 (esd) と強度の関係が読めないため、足す強度の計数雑音を決められません")
    line = np.maximum(var0.mean() + k * (y - y0.mean()), float(esd[known].min()) ** 2)
    variance = np.where(known, np.where(known, esd, 0.0) ** 2, line) + k * added
    noise = np.zeros_like(y)
    if seed is not None:
        scale = min(gof, 1.0) if math.isfinite(gof) and gof > 0 else 1.0
        noise = np.random.default_rng(seed).standard_normal(y.size) * np.sqrt(k * added) * scale
    return y + added + noise, np.sqrt(variance)


def _major_width(term: "Sequence", phase: str, key: str) -> float:
    """主相の等方の線幅 (HAP の Size / Mustrain)。等方でない・非物理な値なら、代わりを決めずに指定を求める。"""
    value = float(term[1][0])
    if term[0] != "isotropic" or not math.isfinite(value) or value < 0 or (value == 0 and key != "microstrain"):
        raise InjectionError(
            f"主相 {phase!r} の線幅 ({term[0]}, {value:.4g}) を足す相に使えません。detection.{key} を指定してください")
    return value


def _check_cell_symmetry(phase, name: str) -> None:
    """格子が相の空間群の対称操作で不変か (立方晶に a≠c などの、在りえない格子で測らない)。"""
    a, b, c, al, be, ga = (float(v) for v in phase.data["General"]["Cell"][1:7])
    cos = np.cos(np.radians([al, be, ga]))
    metric = np.array([
        [a * a, a * b * cos[2], a * c * cos[1]],
        [a * b * cos[2], b * b, b * c * cos[0]],
        [a * c * cos[1], b * c * cos[0], c * c]])
    lengths = np.array([a, b, c])
    tolerance = 1e-3 * np.outer(lengths, lengths)  # 成分ごと (長い軸の許容で短い軸の違いを見逃さない)
    for op in phase.data["General"]["SGData"]["SGOps"]:
        m = np.asarray(op[0], dtype=float)
        if np.any(np.abs(m.T @ metric @ m - metric) > tolerance):
            raise InjectionError(
                f"injected_cell {[a, b, c, al, be, ga]} は、足す相 {name!r} の空間群 "
                f"{phase.data['General']['SGData']['SpGrp']} の対称性に合いません")


def _used_range(x: np.ndarray, limits: "Sequence") -> np.ndarray:
    """fit に使う点 (GSAS の Limits = [全域, 使用域, *除外区間])。"""
    lo, hi = limits[1]
    used = (x >= lo) & (x <= hi)
    for a, b in limits[2:]:
        used &= (x < a) | (x > b)
    return used


def _original_intensity(frame: FrameSpec, x: np.ndarray, y: np.ndarray, lost: np.ndarray) -> np.ndarray:
    """読み込みで 0 にされた負の強度を、元のファイルの値へ戻す (GSAS は 0 以下の点を y=0・重み 0 で読む)。

    0 のまま足すと、足していない強度まで主相の無い所に現れ、検出しやすい側へずれる。元データが無効にした
    点 (値が正・esd が 0 以下か極端に大きい・数え落としではありえない 0 で埋めた検出器の隙間) は NaN にして返す。
    隙間に相を足すと、背景の無い所に観測が現れて比較が壊れる。
    """
    from ...reference.io import load_pattern_with_esd

    if frame.absorber_layers:
        raise InjectionError("強度 0 以下の点があるパターンでは、吸収層の補正と相の注入を併用できません")
    try:
        try:
            x0, y0, esd0 = load_pattern_with_esd(frame.data_path, frame.data_format)
        except ValueError:
            if frame.data_format.upper() != "GSAS":
                raise
            x0, y0, esd0 = load_pattern_with_esd(frame.data_path, "FXYE")  # GSAS 形式の中身が FXYE のバンク
    except (ValueError, OSError) as exc:
        raise InjectionError(
            f"強度 0 以下の点の元の値を {frame.data_path} から読めません (見出しの行は # で始める): {exc}") from exc
    order = np.argsort(x0)
    x0, y0 = np.asarray(x0, dtype=float)[order], np.asarray(y0, dtype=float)[order]
    near = np.clip(np.searchsorted(x0, x[lost]), 1, len(x0) - 1)
    near -= (x[lost] - x0[near - 1]) < (x0[near] - x[lost])
    if np.max(np.abs(x0[near] - x[lost])) > 1e-3:
        raise InjectionError("強度 0 以下の点が、元のファイルの点と対応しません")
    out = y.copy()
    disabled = y0[near] > 0
    if esd0 is not None:
        sigma = np.asarray(esd0, dtype=float)[order]
        disabled |= (sigma[near] <= 0) | (sigma[near] > 10.0 * np.median(sigma[sigma > 0]))
    if np.median(y0) > 25.0:  # ふつう 25 カウントを超えるのに、ちょうど 0
        disabled |= y0[near] == 0
    out[lost] = np.where(disabled, np.nan, y0[near])
    return out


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
    try:
        phase = gpx.add_phase(
            snap.path, phasename=minority.phase_name, histograms=[hist], fmthint=minority.format_hint)
    except Exception as exc:  # G2ImportException は素の Exception
        raise InjectionError(
            f"足す相 {minority.phase_name!r} の構造 {minority.structure_path} を読めません: {exc}") from exc
    if cfg.injected_cell is not None:
        from ...autorietveld.cell_refine import _set_cell

        _set_cell(phase, cfg.injected_cell)
        _check_cell_symmetry(phase, minority.phase_name)

    def hap(p) -> dict:
        return p.data["Histograms"][hist.name]

    def scaled_mass(p) -> float:
        return float(hap(p)["Scale"][0]) * float(p.data["General"]["Mass"])

    total = sum(scaled_mass(p) for p in major if hap(p).get("Use", True))
    mass = float(phase.data["General"]["Mass"])
    if not (math.isfinite(total) and total > 0 and mass > 0):
        raise InjectionError("主相の fit のスケールが正でないため、足す量を重量分率で決められません")
    main = max(major, key=scaled_mass)
    size = cfg.crystallite_size_um or _major_width(hap(main)["Size"], main.name, "crystallite_size_um")
    strain = cfg.microstrain if cfg.microstrain is not None else _major_width(
        hap(main)["Mustrain"], main.name, "microstrain")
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
    used = _used_range(x, hist.data["Limits"])
    x, y, w, unit = x[used], y[used], w[used], unit[used]
    with np.errstate(divide="ignore"):
        esd = np.where(w > 0, 1.0 / np.sqrt(np.where(w > 0, w, 1.0)), np.inf)
    return x, y, esd, unit, lambda wt: wt / (1.0 - wt)


def gsas_injector(
    frame: FrameSpec, base: "AutoRietveldResult", minority: "PhaseSpec",
    doses: Sequence[float], out_dir: str, cfg: "DetectionConfig",
) -> "dict[float, FrameSpec]":
    """既定の `Injector`: 主相の fit の .gpx から足す強度を計算し、量ごとに ``.xye`` を書き出す。

    書くのは fit に使う範囲の点だけ。返すフレームは元の 2θ 範囲・除外区間を引き継ぐ。吸収層の補正は .gpx の観測強度に適用済みなので
    引き継がない (2 重に掛けない)。

    :raises InjectionError: TOF・複数ヒストグラム・.gpx が無い・計算強度が出ない
    :raises GSASUnavailableError: GSAS-II が無い
    """
    if not base.gpx_path or not Path(base.gpx_path).is_file():
        raise InjectionError(
            "主相の fit の .gpx が無いため、既知量の相を足せません (足せるのは GSAS-II の fit だけ)")
    with tempfile.TemporaryDirectory(prefix="inject-") as tmp:
        x, y, esd, unit, factor = _unit_intensity(base.gpx_path, minority, cfg, Path(tmp))
    lost = np.isinf(esd) & (y <= 0)
    if lost.any():
        y = _original_intensity(frame, x, y, lost)
    # 元データが無効にした点 (強度が正なのに重み 0) は書かない。強度 0 以下の点は読み込みで重みを失っただけなので
    # 書く (足しても 0 以下なら、また重み 0 で読まれる)
    keep = np.isfinite(esd) | (y <= 0)
    x, y, esd, unit = x[keep], y[keep], esd[keep], unit[keep]
    out: dict[float, FrameSpec] = {}
    for dose in doses:
        y2, esd2 = inject_pattern(
            y, esd, unit * factor(dose), gof=float(base.final_gof), seed=cfg.noise_seed)
        path = Path(out_dir) / f"{Path(frame.data_path).stem}_{dose_label(dose)}.xye"
        np.savetxt(path, np.column_stack([x, y2, esd2]), fmt="%.8g")
        out[dose] = dataclasses.replace(
            frame, data_path=str(path), data_format="XYE", absorber_layers=(),
            label=f"{frame.label or Path(frame.data_path).name} + {dose:.4g} {minority.phase_name}",
        )
    return out


def dose_label(dose: float) -> str:
    """ファイル名に入れる量 (0.05 → ``w5pct``)。"""
    return f"w{100.0 * dose:.10g}pct"
