# M10 admissibility の閾値の較正 (#290)

`AnchorConfig` の admissibility (既定 OFF; ON のときの閾値: 結晶子 ≥ 5 nm・争点の相 > 1 wt% かつ > 3 esd・格子 ±5%) が、
**ゴースト相を BIC で採る病理を止めつつ、真の少数相をどこまで残すか**を合成データで測った。

## 方法

- 生成: `prereg_eval.synth_gsas.simulate_pattern` (GSAS-II calc-only, 放射光 Debye–Scherrer `sync_ds`、
  最大計数 1e5 の Poisson 雑音)。真値 = ZnO 主相 + FeS2 (pyrite) 少数相 wt ∈ {0 (不在), 0.5, 1, 2, 5, 10}%、
  雑音の種 4 つ。
- 2 条件: **clean** (モデルの不一致なし) と **amorphous_hump** (真値の側に幅 8° の非晶質のこぶ = 精密化が
  知らない系統的な背景の合わせ残し。実系列でゴーストが吸っていたもの)。
- 精密化 (GSAS-II): ZnO 単相と ZnO+FeS2 の 2 相を同じレシピ (scale+背景 6 項 → cell → U,V,W →
  size/mustrain, `bound_size_strain`) で。M10 と同じ固定母数 BIC (`frame_bic`) の差 ΔBIC = 2 相 − 1 相と、
  2 相側への `frame_inadmissibility` を記録 (有意性は M10 と同じく争点の相 FeS2 だけ — コミット済みの行は
  全相を検めた版で取ったが、ZnO が理由に出た行は 0 件なので結果は同じ)。
- 再現: `PYTHONPATH=src CAL_MISMATCH=amorphous_hump python docs/benchmark/m10-admissibility/calib_admissibility.py <out>`
  (`CAL_MISMATCH=` で clean)。既定の格子 (6 水準 × 種 4) で `<out>/rows_<条件>.json` を書く。コミット済みの生の行は
  `rows_clean.json` / `rows_amorphous_hump.json`。

## 結果 (FeS2 を含む 2 相パスが admissible だった数 / 4)

| 真の FeS2 | clean: BIC が 2 相を採る | clean: admissible | hump: BIC が 2 相を採る | hump: admissible | 弾いた理由 |
|---|---|---|---|---|---|
| 0 (不在) | 0/4 (ΔBIC ≈ +90) | 0/4 | **4/4** (ΔBIC −2400〜−4200) | **0/4** | 下限 wt% (4/4)・サイズ 1 nm (2/4) |
| 0.5 wt% | 4/4 | 0/4 | 4/4 | 0/4 | 下限 wt% |
| 1 wt% | 4/4 | 2/4 | 4/4 | 3/4 | 下限ちょうど (clean)・サイズ崩壊 (hump 1/4) |
| 2 wt% | 4/4 | 4/4 | 4/4 | 4/4 | — |
| 5 wt% | 4/4 | 4/4 | 4/4 | 4/4 | — |
| 10 wt% | 4/4 | 4/4 | 4/4 | 4/4 | — |

## 読み

- **誤検出**: 背景に合わせ残しがあると、存在しない相を BIC は 4/4 で採る (Issue #290 の機構の再現)。
  admissibility は 4/4 を弾いた。ゴーストの wt は 0.17–0.27% (esd 0.20–0.29%) で、**下限 1 wt% と 3σ の
  どちらでも単独で弾ける**。サイズ下限は 2/4 で独立に効いた (ゴーストは幅を自由にして背景を吸う)。
- **検出力**: 真の相は ≥ 2 wt% で 24/24 残る。1 wt% は境界 (5/8)、0.5 wt% は**下限が落とす** (clean では
  0.49 ± 0.02 wt% = 25σ で統計的には有意)。つまり既定の検出限界は 3σ ではなく **1 wt% の下限**で決まる。
  下限を残すのは、実データの esd は √I 重みで過小になりがち (GoF ≪ 1 の系がある; #262) で、3σ だけでは
  esd の過小評価をそのまま通すため。clean で 0.5 wt% を検出したい系は `min_weight_fraction` を下げる。
- **真の相でも弾かれる**: レシピが悪い (背景 12 項から始める等) と真の 5 wt% FeS2 でもサイズが下限クランプ
  1 nm・mustrain −2×10¹² に発散し、サイズ下限で非許容になった。これは fit が非物理なのであって閾値の
  誤りではない — 直すのはレシピ。
- **格子のずれ (5%)** はこの合成では較正できていない (ゴーストの格子は動かなかった)。既定は実系列の値
  (暴走 ~10% の単斜晶 a=11.05–11.2 Å vs 10.1 Å) と、1 区間 (隣接アンカー間) での固溶体の格子変化が
  通常数 % 以内であることから置いた。2 wt% で a が 2.5% ずれた正方晶は格子でなく有意性で弾かれる。
