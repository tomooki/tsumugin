"""TOF のピーク形状の写像が依って立つ TOPAS の約束事を、実 tc.exe で固定する (#179)。

`instrument.tof_peak_type` は GSAS の速度定数 α/β (1/µs) を ``TOF_Exponential`` の係数へ
写す。その換算は **``exp_conv_const`` の値 m が何を意味するか**だけで決まる:

- Technical Reference: ``A = exp(ln(0.001)·x/m)`` を x = 0 … m で畳み込む
  = m は**時定数ではなく 0.001 まで減衰する距離**。時定数は ``m/ln(1000)``。
- 符号: m > 0 なら尾は高 x 側 (TOF の減衰 β)、m < 0 なら低 x 側 (立ち上がり α)。

#179 以前はこれを時定数と読み違え、テールを 6.9 倍短く描いていた (PG3-2665 の Rwp 44.6%
の主因の一つ)。マニュアルの PDF は数式の記号が化けていて読み違えやすいので、**実物で**測る。

純指数の畳み込みは重心を時定数ぶん動かす (∫x·e^{-x/τ}/τ dx = τ)。2θ 空間の 1 本のピークで
重心のずれと尾の側を見る。
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from tsumugin.topas.driver import run_tc

pytestmark = pytest.mark.topas

_CENTRE = 50.0


def _profile(workdir: Path, m: float) -> "list[tuple[float, float]]":
    data = workdir / "flat.xye"
    data.write_text(
        "".join(f"{10.0 + i * 0.01:.2f} 1 1\n" for i in range(9001)), encoding="utf-8"
    )
    inp = "\n".join([
        "iters 0",
        'xdd "flat.xye" xye_format',
        "   x_calculation_step 0.01",
        "   lam ymin_on_ymax 0.001 la 1 lo 1.5406 lh 0.0001",
        "   bkg !b0 0",
        "   xo_Is",
        f"      xo !p {_CENTRE} I !i 1000",
        "      peak_type pv pv_lor !l 0 pv_fwhm !f 0.03",
        f"      exp_conv_const = {m};",
        '   Out_X_Ycalc("calc.txt")',
        "",
    ])
    run_tc(inp, workdir=workdir, basename="shape")
    rows = (workdir / "calc.txt").read_text(encoding="utf-8").split("\n")
    return [(float(a), float(b)) for a, b in (r.split() for r in rows if r.strip())]


def _centroid(points: "list[tuple[float, float]]") -> float:
    return sum(x * y for x, y in points) / sum(y for _, y in points)


@pytest.mark.parametrize("m", [1.0, -1.0, 0.4])
def test_exp_conv_const_is_the_distance_to_one_thousandth(tmp_path, m):
    """重心のずれ = m/ln(1000) (時定数)、尾の側 = m の符号。"""
    points = _profile(tmp_path, m)
    shift = _centroid(points) - _CENTRE
    assert shift == pytest.approx(m / math.log(1000.0), rel=0.05), (
        f"m={m}: 重心のずれ {shift:.4f} — m を時定数と読むなら {m:.4f} のはず"
    )
    # 尾の端 (A=0.001 に達する所) は中心から |m| 先にある。
    top = max(y for _, y in points)
    support = [x for x, y in points if y > top * 0.002]
    if m > 0:
        assert max(support) - _CENTRE == pytest.approx(m, abs=0.1)
        assert _CENTRE - min(support) < 0.1
    else:
        assert _CENTRE - min(support) == pytest.approx(-m, abs=0.1)
        assert max(support) - _CENTRE < 0.1
