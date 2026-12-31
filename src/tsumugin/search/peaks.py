"""観測ピーク検出 (FR-111)。

観測回折パターン ``(two_theta, intensity)`` から、局所極大かつ高さ閾値以上の点を
観測ピークとして抽出する純関数を提供する。numpy のみで実装し (scipy 非依存)、
乱数を使わず同一入力に同一出力を返す (NFR-102 決定論)。ドメイン的失敗 (ピークなし) は
例外化せず空タプルに縮退する (EDGE-003 / M0 規約)。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Peak:
    """観測 or 計算ピーク。FR-111 のマッチング単位。🔵"""

    position: float  # 2θ 位置 (度) 🔵
    height: float  # ピーク位置の観測強度 🔵
    # 計算ピークの Miller 指数 (h,k,l)。観測ピークや hkl 不明の供給元では None。異方格子整合
    # (Issue #20 hybrid: reference の top-K 異方 re-score) が使う。末尾・既定 None で後方互換。
    hkl: tuple[int, int, int] | None = None


def find_peaks(
    two_theta: np.ndarray,
    intensity: np.ndarray,
    *,
    min_height_frac: float = 0.05,
) -> tuple[Peak, ...]:
    """局所極大 + 高さ閾値による観測ピーク検出。

    【機能概要】: 内部点 (端点を除く) のうち両隣より厳密に高く、かつ
      「最大強度 × min_height_frac」を厳密に超える点を観測ピークとして返す。
    【実装方針】: numpy のベクトル比較で局所極大マスクを作る。マスク式は
      tests/test_simulated_backend.py::_count_local_maxima と同一だが、あちらは
      simulate 出力を独立検証する count 専用オラクル (絶対 min_height を取る) のため、
      本関数への共通化はテストの独立性を損なうと判断し意図的に別実装のまま残す。🔵
    🔵 信頼性レベル: 局所極大式・EDGE-003 の空タプル縮退は要件定義に依拠 (順序昇順は 🟡)。

    Args:
        two_theta: 2θ 軸 (度)。1 次元・昇順・``intensity`` と同長。
        intensity: 各 2θ での観測強度。1 次元・``two_theta`` と同長。
        min_height_frac: 最大強度に対する検出下限比率 (キーワード専用, 既定 0.05)。

    Returns:
        ``position`` 昇順の不変タプル ``tuple[Peak, ...]``。検出ゼロなら空タプル ``()``。
    """
    # 【入力正規化】: float 配列へ揃え、以降の比較・除算を安定させる 🟡
    x = np.asarray(two_theta, dtype=float)
    y = np.asarray(intensity, dtype=float)

    # 【極小入力の縮退】: 長さ<3 は内部点が無く極大を定義できないため空を返す (例外化しない) 🟡
    if y.size < 3:
        return ()

    # 【高さ閾値】: max<=0 (全ゼロ/全負) は閾値計算が無意味なため安全に空へ縮退 (EDGE-003) 🔵
    max_height = float(y.max())
    if max_height <= 0.0:
        return ()
    min_height = min_height_frac * max_height

    # 【局所極大マスク】: 両隣より厳密に高く、かつ閾値を厳密超過する内部点のみ採用 (端点除外) 🔵
    interior = (y[1:-1] > y[:-2]) & (y[1:-1] > y[2:]) & (y[1:-1] > min_height)

    # 【ピーク生成】: 内部スライス基準の index を +1 で元配列へ復元し position 昇順の不変タプルを返す 🟡
    # flatnonzero は 1 次元の非ゼロ位置を昇順で直接返す (nonzero(...)[0] のタプル添字を省ける)
    indices = np.flatnonzero(interior) + 1
    return tuple(Peak(position=float(x[i]), height=float(y[i])) for i in indices)


# 有意とみなす山の高さ (両側の谷からの高さ / 平滑化後の雑音の標準偏差)。合成パターン (計数 200-50000、
# 背景 2 % と 30 %、FWHM 3-40 点) で、偽の山と 8-15 % の実ピークの取りこぼしが釣り合う値。
_SIGNIFICANCE = 5.0
# 平滑化の幅 (ガウスの σ / FWHM)。広げると FWHM の 2-3 倍離れた隣の線が 1 つに見え始める。
_SMOOTH_SIGMA_FWHM = 0.25
# 強い線と違う幅で探すときの下限。試す幅の数だけ偶然の山が増えるので厳しくする
_SIGNIFICANCE_OTHER_WIDTH = 12.0
# 探す線幅の上限 (度)。背景の窓 (2.5 度) に近い幅の山は背景として引かれる
_WIDEST_LINE_DEG = 1.5
# 谷を探す範囲 (FWHM の倍数)。広げると雑音の最小値を拾い、平らな背景の揺れが有意に見える。
_VALLEY_FWHM = 1.5


def find_significant_peaks(
    two_theta: np.ndarray,
    intensity: np.ndarray,
    *,
    min_height_frac: float = 0.05,
) -> tuple[tuple[Peak, ...], tuple[Peak, ...]]:
    """計数の雑音を考慮したピーク検出。``(有意なピーク, はっきりしない山)`` を返す。

    ``find_peaks`` は隣の点より高ければ山と数えるので、計数の少ない・刻みの細かいデータではピークの裾や
    背景の揺れまで拾う (Issue #125)。ここでは線幅に合わせて平滑化し、背景を引いてから探し、両側の谷からの
    高さが雑音の 5σ を超えるものだけをピークとする。残り (雑音の揺れや、隣の線の肩) は捨てずに 2 つ目の組で返す。

    雑音の大きさは隣り合う点の差から測る (強度が計数そのものでなく、規格化や背景除去の後でもよい)。
    入力は **背景を含む生の強度**。負の値も受ける。幅は全域で共通の点数で扱うので、2θ の間隔が場所で
    大きく変わるデータでは、粗い区間のピークを取りこぼす。

    Args:
        two_theta: 2θ 軸 (度)。昇順。
        intensity: 強度。``two_theta`` と同長。
        min_height_frac: 背景を引いた最大強度に対する高さの下限。

    Returns:
        どちらも ``position`` 昇順。高さは平滑化・背景除去後の値。
    """
    # reference パッケージが search を import するので、関数内で読む
    from ..reference.background import subtract_background

    x = np.asarray(two_theta, dtype=float)
    raw = np.asarray(intensity, dtype=float)
    if raw.size < 8:  # 高階の差分と谷の探索ができない
        return find_peaks(x, raw, min_height_frac=min_height_frac), ()
    # 窓は点数で指定するので、刻みの細かいデータでも 2.5 度ぶんを取る (狭いとピークまで背景になる)
    step = float(np.median(np.diff(x)))
    window = min(max(50, round(2.5 / step)), 1000)

    width = _median_width(x, subtract_background(_smooth(raw, 1.0)[0], max_window=window))
    smooth, _ = _smooth(raw, _SMOOTH_SIGMA_FWHM * width)
    floor = min_height_frac * float(subtract_background(smooth, max_window=window).max())
    first = _bumps_at_scale(x, raw, width, window, floor)
    significant = [p for p, r in first if r > _SIGNIFICANCE]
    indistinct = [p for p, r in first if r <= _SIGNIFICANCE]

    # 線幅の大きく違う相は、強い線の幅だけで探すと平滑化で潰れるか (鋭い線)、谷に届かない (幅広い線)
    for scale in _other_widths(width, step):
        # 自分より狭い・広い線の 1 本を、既にあるピークの一部として数え直さない
        apart = max(0.5 * width, _VALLEY_FWHM * scale if scale > width else 0.0) * step
        for peak, ratio in _bumps_at_scale(x, raw, scale, window, floor):
            if ratio <= _SIGNIFICANCE:
                continue
            near = [
                abs(peak.position - p.position)
                for p in significant
                if abs(peak.position - p.position) <= apart
            ]
            if near:
                # 太い線の脇に立つ鋭い線。同じ線の頂点の揺れでなければ、消さずに残す
                if (
                    scale < width
                    and min(near) > _VALLEY_FWHM * scale * step
                    and ratio > _SIGNIFICANCE_OTHER_WIDTH
                    and all(abs(peak.position - p.position) > scale * step for p in indistinct)
                ):
                    indistinct.append(peak)
                continue
            indistinct = [p for p in indistinct if abs(peak.position - p.position) > apart]
            (significant if ratio > _SIGNIFICANCE_OTHER_WIDTH else indistinct).append(peak)

    def ordered(peaks: list[Peak]) -> tuple[Peak, ...]:
        return tuple(sorted(peaks, key=lambda p: p.position))

    return ordered(significant), ordered(indistinct)


def _other_widths(width: int, step: float) -> list[int]:
    """``width`` から 2 倍ずつ離した幅 (点数)。近い方から並べる。"""
    narrow, wide = [], []
    w = width // 2
    while w >= 1:
        narrow.append(w)
        w //= 2
    w = 2 * width
    while w * step <= _WIDEST_LINE_DEG:
        wide.append(w)
        w *= 2
    return narrow + wide


def _bumps_at_scale(
    x: np.ndarray, raw: np.ndarray, width: int, window: int, floor: float
) -> list[tuple[Peak, float]]:
    """幅 ``width`` 点の線に合わせて平滑化したときの ``floor`` より高い山と、谷からの高さ / 雑音の標準偏差。"""
    from ..reference.background import subtract_background

    smooth, gain = _smooth(raw, _SMOOTH_SIGMA_FWHM * width)
    net = subtract_background(smooth, max_window=window)
    # 狭い窓は強いピークの上の大きな雑音を、広い窓は狭い窓の推定がたまたま小さくなる所を受け持つ
    variance = gain * np.maximum(
        _noise_variance(raw, min(max(6, width), 200)),
        _noise_variance(raw, min(max(20, 5 * width), 200)),
    )
    # ほとんどの点が 0 か 1 カウントだと、差分の中央値は 0 になる。強度が計数 (の定数倍) なら
    # 分散は 計数の単位 × 強度 なので、それを下回らせない
    unit = _count_unit(raw)
    sparse = variance < gain * unit**2
    variance = np.where(sparse, np.maximum(variance, gain * unit * np.maximum(smooth, unit)), variance)
    reach = max(2, round(_VALLEY_FWHM * width))
    bumps = []
    for peak in find_peaks(x, net, min_height_frac=0.0):
        if peak.height <= floor:
            continue
        i = int(np.searchsorted(x, peak.position))
        # 背景を引いた側で測る (傾いた背景の上では、生の側の山の頂点が隣の点へずれる)
        rise = _rise_above_valleys(net, i, reach)
        noise = float(np.sqrt(variance[i]))
        bumps.append((peak, rise / noise if noise > 0.0 else float("inf")))
    return bumps


def _smooth(y: np.ndarray, sigma: float) -> tuple[np.ndarray, float]:
    """点数 ``sigma`` のガウスで平滑化した列と、独立な雑音の分散が何倍になるかを返す。"""
    if sigma < 0.3:  # 隣の点の重みが 0.4 % を切り、平滑化にならない
        return y.copy(), 1.0
    half = min(int(np.ceil(4 * sigma)), (y.size - 1) // 2)
    kernel = np.exp(-0.5 * (np.arange(-half, half + 1) / sigma) ** 2)
    kernel /= kernel.sum()
    padded = np.pad(y, half, mode="edge")
    return np.convolve(padded, kernel, "valid"), float((kernel**2).sum())


def _noise_variance(y: np.ndarray, half: int) -> np.ndarray:
    """各点の雑音の分散。前後 ``half`` 点の 5 階差分の中央値から測る。

    低い階数では、点数の少ない鋭いピークの線形が雑音に数えられ、強い線の肩の山を見落とす。
    """
    diff = np.pad(np.diff(y, 5), (2, 3), mode="edge") ** 2 / 252.0  # 係数の二乗和
    half = min(half, y.size - 1)
    padded = np.pad(diff, half, mode="reflect")
    windows = np.lib.stride_tricks.sliding_window_view(padded, 2 * half + 1)
    return np.median(windows, axis=1) / 0.455  # 自由度 1 の χ² の中央値


def _count_unit(y: np.ndarray) -> float:
    """強度の刻み (計数なら 1、定数倍した計数ならその倍率)。連続な値なら 0 に近い。"""
    gaps = np.diff(np.unique(y))
    gaps = gaps[gaps > 1e-9 * max(1e-300, float(np.abs(y).max()))]  # 丸め誤差で割れた同じ値を除く
    return float(gaps.min()) if gaps.size else 0.0


def looks_smoothed(intensity: np.ndarray) -> bool:
    """隣り合う点の雑音に相関があるか (測定後に平滑化されたか)。

    ``find_significant_peaks`` は点ごとに独立な雑音を前提にするので、平滑化済みだと雑音を小さく見積もる。
    独立な雑音なら、差分をとる点の間隔を広げても差の大きさは変わらない (3-9 点の移動平均や 5 点の
    Savitzky-Golay では 3-5 倍になる)。線が密で計数の多いデータや雑音の無い計算パターンでは線形の曲がりが
    間隔の 4 乗で効き、数十倍になるので区別できる。
    """
    y = np.asarray(intensity, dtype=float)
    lag = 3
    if y.size < 200:
        return False
    level = _smooth(y, 2.0)[0][lag:-lag]
    valley = level <= np.quantile(level, 0.25)

    def spread(k: int) -> float:
        left, right = y[lag - k : y.size - lag - k], y[lag + k : y.size - lag + k]
        return float(np.median(((left - 2 * y[lag:-lag] + right) ** 2)[valley]))

    near, far = spread(1), spread(lag)
    return 2.5 * near < far < 20.0 * near


def _median_width(x: np.ndarray, net: np.ndarray) -> int:
    """最大の 3 割を超えるピークの半値幅 (点数) の中央値。"""
    widths = []
    for peak in find_peaks(x, net, min_height_frac=0.3):
        i = int(np.searchsorted(x, peak.position))
        below = np.flatnonzero(net <= 0.5 * net[i])
        left = below[below < i]
        right = below[below > i]
        lo = int(left[-1]) if left.size else 0
        hi = int(right[0]) if right.size else net.size - 1
        widths.append(hi - lo - 1)
    return max(1, int(np.median(widths))) if widths else 1


def _rise_above_valleys(y: np.ndarray, i: int, reach: int) -> float:
    """``i`` の山の、両側の谷のうち高い方からの高さ。谷は、より高い点か ``reach`` 点までの最小値。"""
    valleys = []
    for side in (y[max(0, i - reach) : i][::-1], y[i + 1 : i + 1 + reach]):
        higher = np.flatnonzero(side > y[i])
        side = side[: higher[0]] if higher.size else side
        valleys.append(float(side.min()) if side.size else float(y[i]))
    return float(y[i]) - max(valleys)
