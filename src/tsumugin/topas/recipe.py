"""TOPAS 向けの段階解放レシピ (M12) — 純関数。

`autorietveld.recipe.build_recipe` は **GSAS-II 向けに調整された順序**である。GSAS は装置
パラメータファイル (``.prm``/``.instprm``) から**較正済みの Caglioti U,V,W** を読み込んで
そこから始めるため、ピーク幅が最初から概ね合っており、格子や構造を先に解放しても収束する。

TOPAS はそうではない。TOPAS の ``TCHZ_Peak_Type`` は装置ファイルを参照せず**汎用の初期値**
から始まるので、ピーク幅が実測と大きく食い違ったまま格子を解放すると、格子がピーク幅の
不一致を吸収しようとして**悪化する**。実測 (garnet CW 中性子): 既定順では S1 cell が
42.7 → 50.7 と悪化して revert され、最終 23.6% で頭打ちになる。プロファイルを先に解放すると
同じデータで 12% 台まで落ちる。

したがって TOPAS の既定順序は **背景/スケール → ピーク幅 → 格子 → ピーク形状 → 構造 → 残りの幅の項**
とする。**単純な形から始めて最後に戻す** (2026-12-22; TopasAId の Rietveld 規則 R6-R8・R15・
R25・R30 を実データで検証して採用):

- X 線の Gaussian は最初 ``w`` (定数) だけ。``u``/``v`` は構造が合ってから戻す。最初から 3 項を
  解くと、幅² ≥ 0 の下限に沿って滑る谷で止まる (実 PbSO4: 格子が 1.4e-4 ずれた偽の極小)
- ローレンツ成分と軸発散は**構造より先**に合わせる。非対称を合わせる前に座標・ADP を解くと、
  低角の強度のずれを構造が吸う
- 結晶子サイズ/微小歪みは TCHZ と**同時に解放しない** (同じ角度依存で和しか決まらない)。
  実測の装置分解能 (`HistogramSpec.instrument_profile`) があるヒストグラムだけに張る
- X 線だけの解析では、座標は強度を支配する重い原子から (R27)、次に全原子
- ADP は全原子で 1 個 → 原子別
- 構造が合うまでは d ≥ 1.34 Å (Cu Kα で 2θ ≤ 70°) だけで合わせ、最後に全域へ広げる
  (R13・R14・R83)。出発格子の誤差への頑健性のためで、良い出発点では結果は変わらない

実測 (Rwp %, 以前の順 → この順): T1 10.81 → 10.78 / T2 5.56 → 5.54 / T3-joint 8.39 → 7.52 /
T4 9.71 → 9.61、revert される段も無くなった (`docs/benchmark/m12-topas/README.md`)。

順序はバックエンドの出自の違いに由来する**実質的な差**であり、レシピを共有できない箇所である
(共有できる中立層は `RefinementStage` の語彙そのものであって、順序ではない)。
"""

from __future__ import annotations

from typing import Sequence

from ..autorietveld.model import AXIAL_PROFILE_KEY, HistogramSpec, PhaseSpec, RefinementStage

# 【GSAS 側の判定をそのまま使う】: 「温度差があるか」は**バックエンドに依らない入力の性質**で、
#   ここで別実装を持つと 2 つの経路が別々の条件で段を出すようになる。翻訳が違うのは段の**中身**。
from ..autorietveld.recipe import has_temperature_difference

from .fitrange import DEFAULT_RESTRICT_D_MIN
from .flags import HEAVY_COORDS, SHARED_UISO

__all__ = ["build_topas_recipe"]


def build_topas_recipe(
    histograms: Sequence[HistogramSpec],
    phases: Sequence[PhaseSpec],
    *,
    background_coeffs: int = 6,
) -> tuple[RefinementStage, ...]:
    """TOPAS 向けの適応段階解放レシピを組む。

    :param histograms: 観測ヒストグラム仕様 (放射源で分岐する)
    :param phases: 相仕様 (占有率の宣言があれば占有率段を挟む)
    """
    angular = [i for i, h in enumerate(histograms) if not h.radiation.is_tof]
    measured = [i for i in angular if histograms[i].instrument_profile is not None]
    #: TCHZ が広がりの全部を担う (= 装置分解能を実測していない) ヒストグラム
    free_width = [i for i in angular if i not in measured]
    free_xray = [i for i in free_width if histograms[i].radiation.is_xray]

    stages: list[RefinementStage] = [
        RefinementStage(
            label="S0 scale+background",
            flags={"background": {"coeffs": background_coeffs}, "scale": True},
            note="まずスケールと背景だけを合わせる",
        )
    ]

    # 【TOPAS では最優先】: 汎用初期値のピーク幅を実測へ寄せてから格子を触る。
    #   TOF は装置由来のプロファイルが較正済みなので解放しない (GSAS 経路 T4 の教訓と同じ)。
    #   実測分解能で固定したヒストグラムは TCHZ を動かさず、試料の広がり (サイズ/歪み) で合わせる。
    width: dict[str, object] = {}
    if free_width:
        width["profile"] = {
            i: ["W"] if histograms[i].radiation.is_xray else ["U", "V", "W"] for i in free_width
        }
    if measured:
        width["size_strain"] = True
    if width:
        stages.append(
            RefinementStage(
                label="S1 profile",
                flags=width,
                note="先にピーク幅を合わせる (X 線は定数項 W だけ; 実測分解能があればサイズ/歪み)",
            )
        )

    stages.append(
        RefinementStage(
            label="S2 cell+displacement",
            flags={"cell": True, "displacement": {i: ["Shift"] for i in range(len(histograms))}},
            note="ピーク位置 (格子 + ゼロ点)",
        )
    )
    if any(h.cell_layers is not None and h.cell_layers.refine_displacement for h in histograms):
        # 【電池セルの層の位置】 (`HistogramSpec.cell_layers`): 入射面の変位 s₀ を格子の直後に解く。
        #   ゼロ点 ze の段とは分ける — stagepolicy の revert の単位を分け、変位で悪化してもゼロ点の
        #   改善まで巻き戻さないため (Bruker の参照も ze と s₀ を両方解く; 角度依存が違うので両立する)。
        #   s₀ を固定した (系列で固定する量) スタックしか無ければ出さない (解放先の無い no-op 段)。
        stages.append(
            RefinementStage(
                label="S2c cell_displacement",
                flags={"cell_displacement": True},
                note="電池セルの入射面の変位 (層の位置は厚みの累積から従属)",
            )
        )

    if len(histograms) > 1 and has_temperature_difference(histograms):
        # 【温度差】: 構造としての格子は 1 つだが、実効セルはヒストグラムごとに違う
        #   (M7 T3 は X 線 295 K / 中性子 10 K)。共有セルを 1 本で妥協させると**両方が
        #   同じくらい悪くなる**ので、格子を合わせた直後に per-xdd のずれを許す。
        #   単一ヒストグラムでは格子と縮退するので出さない (`apply_stage` が落とす段)。
        stages.append(
            RefinementStage(
                label="S2b hydrostatic_strain",
                flags={"hydrostatic_strain": True},
                note="ヒストグラム間の温度差を per-xdd の実効セルで吸収する",
            )
        )

    # 【相分率の段は出さない】: GSAS 経路の「相分率を構造より先に分離する」(M7 T4 の教訓) は、
    #   TOPAS では **S0 で既に済んでいる** — 相ごとの ``scale`` が相分率そのもので、S0 が
    #   それを解放しているからである (和=1 の拘束も `MVW` の正規化があるので存在しない)。
    #   ここで ``{"scale": True, "phase_fraction_sum": True}`` の段を置くと、**何も変わらない
    #   段が「相分率を分離した」という顔で段列に残る** (実測 T4 で rwp・gof・n_params が
    #   ビット同一の no-op)。段列が嘘をつくくらいなら出さない。
    #
    # 【「分離を本当にやる」も測ったが効かなかった】: S0 を「背景のみ」→「+ 相分率」の 2 段に
    #   割って軌跡を変える案を T4 で実測したところ、**A 案と全段で一致した**
    #   (背景のみ 266.57 → 相分率を足して 27.4417 = 一括で合わせた S0 と同値。最終も
    #   19.2525 / 67.6165 で変わらず)。背景と相分率はこの系では**分けるほど縮退していない**。
    #   再発明を防ぐために負けた案として残す (`docs/benchmark/m12-topas/README.md`)。

    shape: dict[str, object] = {}
    if free_xray:
        shape["profile_lorentzian"] = True
    if any(
        i not in measured
        or AXIAL_PROFILE_KEY not in histograms[i].instrument_profile.values  # type: ignore[union-attr]
        for i in angular
    ):
        shape["profile_asymmetry"] = True
    if len(angular) < len(histograms):
        # 【TOF の幅も TOPAS では解放する】: GSAS 経路は「TOF 装置プロファイルは較正済みなので
        #   精密化しない」だったが、**TOPAS は装置ファイルの σ を読まない** — 幅の初期値は
        #   相対分解能から置いた粗い当て推量である (α/β は装置ファイルから写せるが、幅の
        #   sig-0/1/2 は関数形が違う)。出発点が違うので**同じ教訓が逆向きに効く**
        #   (T4 でこの段を外すと TOF 2 本の内訳が目に見えて崩れる)。
        shape["tof_profile"] = True
    if shape:
        stages.append(
            RefinementStage(
                label="S3 peak_shape",
                flags=shape,
                note="ピーク形状を構造より先に完成させる (X 線のローレンツ成分・軸発散・TOF の幅)",
            )
        )

    if histograms and all(h.radiation.is_xray for h in histograms):
        # 【重い原子から】 (R27): X 線の強度を支配する原子の位置が合わないうちに軽い原子を
        #   動かすと、重い原子のずれを軽い原子が吸う。中性子が混ざるときは分けない — 酸素など
        #   X 線で弱い原子も中性子では強く散乱し、後回しにすると逆に悪化しうる (T3-joint 実測)。
        #   分けられない構造では engine が落とす (`drop_redundant_heavy_coords`)。
        stages.append(
            RefinementStage(
                label="S4a coords_heavy",
                flags={"coords": HEAVY_COORDS},
                note="散乱の強い原子 (原子番号が相の最大の半分以上) の座標だけ",
            )
        )
    stages.append(
        RefinementStage(label="S4 coords", flags={"coords": True}, note="原子座標 (自由軸のみ)")
    )
    # 【占有率の段は宣言があるときだけ】: `apply_stage` は**宣言されたサイトだけ**解放する
    #   (全サイト一斉解放はスケール因子と縮退して占有率 1 超の非物理解へ行くため)。
    #   宣言が無ければ解放対象がゼロ = 構造的な no-op なので、段そのものを出さない。
    #   等値・和の拘束も占有率の宣言である (GSAS 側 `build_recipe` と同じ条件)。抜けると
    #   拘束を張った占有率が**一度も解放されない**まま完走する。
    if any(
        p.free_occupancy_labels or p.mixed_occupancy_groups
        or p.occupancy_equiv_groups or p.occupancy_sum_groups
        for p in phases
    ):
        stages.append(
            RefinementStage(
                label="S5 occupancy",
                flags={"occupancy": True},
                note="占有率 (中性子は Uiso より先 — 散乱長コントラストが効く)",
            )
        )
    stages.append(
        RefinementStage(
            label="S6 uiso_shared",
            flags={"uiso": SHARED_UISO},
            note="ADP は全原子で 1 個から始める (サイト別は scale・占有率と強く相関する)",
        )
    )
    stages.append(RefinementStage(label="S7 uiso", flags={"uiso": True}, note="等方性 ADP (原子別)"))

    if angular:
        # 【ここまでは低角だけ、ここから全域】 (`topas.fitrange`): 出発格子が 1〜3% ずれていても
        #   誤った指数付けで止まらないように。背景は範囲が変わると合わせ直しになる。
        stages = [
            RefinementStage(
                label=s.label, note=s.note, flags={**s.flags, "restrict_d_min": DEFAULT_RESTRICT_D_MIN}
            )
            for s in stages
        ]
        stages.append(
            RefinementStage(
                label="S8 full_range",
                flags={"background": {"coeffs": background_coeffs}, "scale": True},
                note="低角だけで合わせたモデルを全域へ広げる (以後の Rwp はここが基準)",
            )
        )
    if free_xray:
        stages.append(
            RefinementStage(
                label="S9 profile_width",
                flags={"profile": {i: ["U", "V", "W"] for i in free_xray}},
                note="省いていた Gaussian の角度依存 (U,V) を戻す — 構造が合ってから",
            )
        )
    return tuple(stages)
