---
name: operando-diagnose
description: operando/in situ 系列 Rietveld の結果を疑い、モデルの誤り (欠落相・対称性・データ品質) を見つけて改訂する。MCP ツール (assess_data_quality / check_phase_set / repair_frames / sequential_rietveld の residual_report) を駆動し、Rwp が良好なまま物理的に誤っている描像を検出する。insitu skill が「進める」のに対し本 skill は「疑う」。相集合の変更・対称性変更・構造改訂はユーザー承認を挟む。
---

# tsumugin: operando 系列の診断・モデル改訂 (③ 判断層)

あなた (Claude) が**判断者 ③** として、**得られた系列結果を疑う**。
`insitu` skill が「回して新相を足す」のに対し、本 skill は
**「モデルの誤りを見つけて改訂する」**。両者は併用し、`insitu` の結果を本 skill に渡すのが標準動線。

設計: `docs/design/operando-diagnosis/architecture.md`。

## なぜこの skill があるか — **Rwp では原理的に検出できない誤りが実在した**

実データ (K₂Mn[Fe(CN)₆] 放射光電気化学 operando, 247 フレーム) で最も重大だった失敗は、
**フィット統計がすべて良好なまま物理的に誤った描像**を得たことだった:

- 充電域を cubic+tetra の 2 相に限定した (「放電相 mono は充電時に存在しない」という**一見妥当な**判断)。
- 転移端に残る monoclinic の強度を、**計量の近い tetragonal が肩代わり**した。
- 結果:「tetragonal が増減を繰り返す」非物理な描像 (`0.42→0.17→0.70→0.04→0.63`)。
- **Rwp は終始 ~8% と良好**。GOF も validity も警告を出さない。
- 全 3 相を入れ直すと単一ドーム (`0→0.58→0`) に収束 = 正解。
- **発見者は人間の物理的直感**だった (「一度増えてから減るのは妥当か?」)。

計量が近い相 (本系は mono/cubic/tetra が全て cubic 派生) は**互いの強度を吸収し合う**。
**だから ③ が要る**。この失敗を再現可能な形で埋め込むのが本 skill の目的である。

## 使う MCP ツール (②)

| ツール | 役割 | 出力 |
|---|---|---|
| `assess_data_quality` | データ品質 | `is_subtracted`/`confidence`/`reasons`/`suggested_two_theta_limit` |
| `sequential_rietveld` | 系列実行 | フレーム別 Rwp/格子/相分率 + **`residual_report`** + **出版値** (`phase_weight_fractions`±`phase_weight_fraction_esd`/`cell_esd`) + 占有率・Uiso (`atom_occupancy`/`atom_uiso` ± `_esd`・`clamped_atom_params`) をフレーム毎に同梱 |
| `check_phase_set` | 相集合 | `is_complete`/`union`/`frames_with_missing` + 相ごとの `turning_points`/`flagged` + `seed_pinned`/`seed_pinned_frames` + `fractions_frozen`/`frozen_fraction_frames` |
| `repair_frames` | 不連続の修復 | `repairs` (採用のみ; **修復後の出版値** `phase_weight_fractions`±`phase_weight_fraction_esd`/`cell_esd` と占有率・Uiso を修復フレーム毎に同梱)/`needs_model_revision`/`ledger_entries`。`target_frames` で対象を明示指定 (張り付き/凍結フレームはこれでしか到達できない)。修復試行の成果物は `gpx_dir` (`gpx_dir=`/`save_gpx=` を受ける) |
| `anchored_sequential` | 系統ブロックの解き直し (M10) | アンカー起点の双方向精密化 + `crossovers[].total_bic` で相集合を **bic 選定** (相数を抑制)。前方単一パス由来の系統汚染 (偽相全域・esd 発散・全相 flagged) を根治する → J6 |
| `align_echem` | 電気化学突合 (J8) | BioLogic `.mpr` + フレーム時刻 (一定ケイデンス or 明示 epoch) → per-frame の電位/状態 (rest/charge/discharge)。転移点を充放電イベントと突合 |
| `alkali_budget` | クーロメトリー整合 (J9, FR-318) | `.mpr` + 活物質質量 + 式量 + x₀ → per-frame 総アルカリ量目標。`charge_constraint` 経由で `alkali_x_xrd` vs `alkali_x_echem` の乖離 = 不可逆容量/相集合誤りの独立検出器 |
| `identify_and_add_phase` | 相同定 | 物質化した PhaseSpec 候補 (CIF パス) + 根拠 + `prealign_basis`。**`known_phases`** (現行相の spec + `refined_cell`) と実 `wavelength` を渡すこと — 渡さないと支配相の陰の少数相を拾えず、返る CIF も DFT 格子のまま (`"skipped"`) になる。**波長が判らない/TOF なら `wavelength=None` を明示的に渡す** (省略すると既定 Cu Kα1 で異方 re-score が誤走する; `None` は波長依存の段を両方止める) |
| `auto_rietveld` | 単一フレーム再フィット | `residual_report` + 出版値 (重量分率 ± esd・`cell_esd`) 同梱 |
| `discriminate` | 固溶体 vs 二相判別 (FR-313, J10) | 1 区間を単相・格子連続 (A) と端成分 2 相・分率変化 (B) の 2 仮説で精密化し `verdict` (`solid_solution`/`two_phase`/`undecided`) + `delta_evidence` + `adjudicated_by` + `nested_delta_evidence`。僅差は nested 物理尤度で再裁定 (#76) |

**②は判断しない・返すだけ**。判断はあなたがする。

## 手順

### 1. データ品質を先に問う (J1) — **精密化を始める前に**

`assess_data_quality(path, data_format=..., excluded_regions=[...])`。

**`is_subtracted=True` なら、系列を回す前に生データの有無をユーザーに確認する**。
背景減算済 + esd=√I はノイズ底を過大重みし、**同一モデルで Rwp 26% → 生+背景精密化 6.7%**
になった。**fit ではなく重み付けの問題**である。ここが最大のレバーで、気づかず回すと
全フレームの Rwp が無意味に高いまま「収束しない」と延々誤診する。

`suggested_two_theta_limit` を得る際は**寄生ピーク窓を `excluded_regions` で必ず渡す**
(渡さないとセル由来の反射を信号終端と拾い上限が押し出される — 実測 38.1°)。

### 2. 系列を回す

`sequential_rietveld` (`insitu` skill と同じ)。**`instrument` spec を明示する**
(省略すると**実験室 X 線 Bragg-Brentano・背景 6 項**の便宜既定になり、放射光データは扱えない)。

```python
sequential_rietveld(
    frames=[{"data_path": f, "axis_value": i, "data_format": "XYE",
             "two_theta_limits": [2.4, 18.0],
             "excluded_regions": [[6.6, 7.6]]} for i, f in enumerate(files)],
    initial_phases=[{"structure_path": "mono.cif", "phase_name": "mono", "refine_cell": False}, ...],
    instrument={"path": "kmnfe.instprm", "radiation": "xray_synchrotron",
                "geometry": "debye_scherrer", "background_coeffs": 18,
                "auto_freeze_minor_cells": 0.2},
    warm_start_fractions=True, two_theta_limits=[2.4, 18.0],
)
```

| `instrument` キー | 意味 |
|---|---|
| `path` / `paths` | 装置ファイル (系列共通 / フレーム毎に 1:1) |
| `radiation` | `xray_lab` / `xray_synchrotron` / `neutron_cw` / `neutron_tof` |
| `geometry` | `bragg_brentano` / `debye_scherrer` |
| `background_coeffs` | 背景項数 (既定 6)。実測で **18 が最良** の系があった (26%→6.7% の一部) |
| `auto_freeze_minor_cells` | **`phase_fractions` (= Scale) 基準の閾値 (float, 例 0.2)。bool ではない** — **Scale** が閾値未満の相のセルを自動凍結する (解放すると計量相関で発散・分率崩壊)。`True` は `float(True)==1.0` = 全相凍結になるため ② が拒否する。**`instrument` の中に置く** (tool の kwarg ではない)。⚠ **wt% ではない → 下記** |
| `backend` | 精密化エンジン (省略 = GSAS-II / `"topas"`)。**疑う側の使いどころ**: GSAS の系列で出た描像がエンジン依存でないかを、同じ相集合で TOPAS 系列を回して確かめる (傾向が一致するか; エンジン依存の系統差は報告する)。**修復 (`repair_frames`) は系列と同じ `backend` で回す** — 別エンジンの Rwp と比べると採否の判断が無効になる。`frames[].backend` で混在を検算する。TOPAS は `absorber_layers` を受けない (error で止まる。`charge_constraint` は両エンジンで効く) — 詳細は `insitu` skill の「どのエンジンで系列を回すか」 |
| `cell_layers` | **電池セルの層補正** (TOPAS 専用; `insitu` skill 1‴)。**修復 (`repair_frames`) は系列と同じ `cell_layers` を `instrument` に入れて回す** (外すと修復だけ層補正なしのモデルで解かれる)。層に書いてよいのは `phases` の相、層に必須なのは系列で使った相 — `anchored_sequential` と同じ「電極層に全相」の書き方をそのまま渡せる (#289) |
| `background_peaks` / `fixed_zero_deg` | **系列で固定する量** (TOPAS 専用, #249 — `insitu` skill の「系列で固定する量」)。**修復 (`repair_frames`) は系列と同じ固定値を `instrument` に入れて回す** — 外すと修復だけ別のモデル (背景ピーク無し・ゼロ点が自由) で解かれ、元フレームの Rwp と比べた採否がモデルの違いで決まる。相の固定値 (`fixed_preferred_orientation` / `fixed_crystallite_size_nm`) も同じ `phases` を渡す |

> `refine_cell=False` は **`PhaseSpec` のキー** (相ごとの手動凍結。手動が自動に優先)。
> `auto_freeze_minor_cells` とは階層が違うので混同しないこと。

> ### ⚠ 分率の閾値は**すべて Scale 基準** — wt% で考えて数字を決めない
>
> `auto_freeze_minor_cells` (`instrument` spec) と `phase_id.frac_min` が比較する相分率は
> `phase_fractions` (**HAP Scale の Σ=1 正規化値**) であり、**`phase_weight_fractions` (wt%) では
> ない**。この skill は「出版値は wt%・Scale を wt% として報告するな」と繰り返し言うが、
> **閾値の座標系だけは Scale のまま**である。
>
> 実測 K₂Mn[Fe(CN)₆] (cubic 1103.4 / tetra 517.8 amu):
> `Scale {cubic 0.75, tetra 0.25}` = `wt% {cubic 86.5, tetra 13.5}`。
> 「tetra は 13.5 wt% で少数相だから `auto_freeze_minor_cells=0.15`」と決めると、実際の比較は
> **Scale 0.25 ≥ 0.15** → **tetra のセルは解放されたまま**で #80 の発散が起きる (凍結したいなら
> Scale 基準で 0.3 等)。**答えが basis で割れる**ので、閾値を決める前に
> `frames[i]["phase_fractions"]` (Scale) を実際に見ること。質量の重い相ほど Scale は wt% より
> 小さく出る。
>
> `phase_id` の `frac_min` (新相採用の最小分率, 既定 0.02) も **Scale** 基準である。
> `check_phase_set` / `repair_frames` の分率系の閾値 (`min_amplitude` / `frac_delta`) も同じく
> Scale 基準である (各ツールの出力 `fraction_basis` がそれを明示する)。

> ### 各フレームの fit は**全部保存されている** (2026-08-20 規定) — 疑うときの一次資料
>
> 系列を回すと、フレーム 1 枚ごと (+ 棄却された相追加トライアル・M10 の採られなかった方向)
> の `.gpx` が run ディレクトリに残る。場所は返り値の **`gpx_dir`**、フレーム別は
> **`frames[].gpx_path`**、索引は `manifest.jsonl` (役割・相・Rwp)。
>
> **本 skill が疑う対象の多くは Rwp に現れない**ので、数値の表だけを見ていても切り分けられない。
> 疑わしいフレームは fit そのものを開く/`mem_density` を掛ける — その入力がこれである。
> `save_gpx=false` にすると**この一次資料が残らない**ので、診断目的の系列では止めないこと。
>
> `repair_frames` の修復試行 (左右両方・**棄却されたものも**) は**別の run ディレクトリ**に残る
> (返り値の `gpx_dir`。`repair_frames` も `gpx_dir=` / `save_gpx=` を受ける)。棄却された修復の fit は
> `ledger_entries` の `insitu_repair_rejected` 行の `gpx_path` — `needs_model_revision` のフレームが
> なぜ warm-start で直らなかったかは、その fit を開いて見る (良好な近傍が無く**試せなかった**
> フレームは `insitu_repair_no_neighbour` 行で、fit は無い)。
>
> 置き場所に書けないと (読み取り専用の共有ディスク等) run ディレクトリごと**一時領域へ退避**し、
> 系列の **`warnings` の先頭**に `成果物の保存先: <理由>` の行が出る (`repair_frames` は
> `ledger_entries` の `m9_gpx_fallback` 行)。この行があったら一次資料は %TEMP% の中で OS の掃除で
> 消えうる — 疑う作業に入る前に書ける場所へ移し、報告にも退避を書く。

### 3. 疑う — **ここからが本 skill の主眼**

**実行順 ≠ J 番号順**。J ラベルは識別子であり付番順ではない — 本節の**記載順が実行順**である:

`J5 → J2/J3 → J6 → J4 → J8 → J9`

#### J5 相集合の完全性 ★最重要

`check_phase_set(result)`:

- **`is_complete=False`** → 「**除外した相の強度を、計量の近い別の相が肩代わりしていないか**」
  を疑う。**和集合で再フィットし、相分率を比較する**。**Rwp が良くても信じない**。
- **`flagged=True` (分率が非単調に振動)** → **J7**: 物理的に妥当かを問う。
  単調な転移 (A→B→C) が自然な系で分率が増減を繰り返すなら、**まず artifact を疑う**。
  実データではこれが唯一の手がかりだった。
- **分率が動かなかったフレーム (2 つの指紋)** → **そのフレームの分率を報告に使わない**。
  どちらも「分率精密化がそのフレームで一度も動いていない」ことを意味し、**Rwp は平凡なまま**
  (実測 8.4-8.5%) で `is_complete` にも非単調フラグにも出ない (**張り付きは「平坦」であって
  振動ではない**)。**厳密な一致だけが指紋**である。実測 (K2Mn[Fe(CN)6] 247 フレーム) では
  9 フレームが張り付き、**うち 6 連続が転移ドーム頂点の直前**にあったため、報告したドームの
  位置と高さが信用できなくなった。**両方を見ること**:

  | フラグ | 意味 | いつ出るか |
  |---|---|---|
  | `seed_pinned` / `seed_pinned_frames` | 分率が等分 seed (1/相数; 2 相なら 0.500/0.500) に厳密一致 | **分率ウォームスタートが効いていない** (`warm_start_fractions=False`・フレーム 0・種が渡らなかった) |
  | `fractions_frozen` / `frozen_fraction_frames` | 分率が**直前フレームの値**に厳密一致 | ウォームスタート下で**そのフレームの分率精密化が死んでいる** (種の値をそのまま返した)。値が 1/n でないので `seed_pinned` には**出ない** |

  → **両方のフレーム番号を集めて 1 回の `repair_frames` 呼び出しで修復する** (`target_frames`):

  ```python
  cps = check_phase_set(result)
  suspect = sorted({f["frame"] for f in cps["seed_pinned_frames"]}
                   | {f["frame"] for f in cps["frozen_fraction_frames"]})
  repair_frames(result, frames, phases,
                target_frames=suspect,          # ★これが無いと張り付きには到達できない
                instrument={...},               # 系列と同じ装置設定
                two_theta_limits=[2.4, 18.0])   # ★系列を精密化したのと同じレンジ
  ```

  - **`target_frames` は必須**。省略すると `repair_frames` は Rwp/分率の**ジャンプ**を探すが、
    張り付きは定義上「平坦」なので**どの閾値でも拾えない** — `discontinuities=[]`/`repairs=[]`
    = 「直すものは無い」が返る。**直前に「信用するな」と言われたフレームに対して、である**。
  - **疑わしいフレームは 1 回の呼び出しで全て渡す**。指定フレームは互いに warm-start 元から
    除外されるため、**1 つずつ呼ぶと両隣も張り付いた区間 (実測 125-130 の 6 連続) で欠陥を
    持つ隣から種を貰い**、欠陥を引き継いだまま「修復成功」になる。
  - **張り付いたフレームを黙って捨てない** — 可視化して物理的解釈の対象から外す判断を
    ユーザーに示すこと。

#### J2/J3 残差から欠落相・対称性低下を仮説化

各フレームの `residual_report`:

- **`top_features` の + 残差** (obs > calc) = **未説明ピーク** = 欠落相の候補。
  2θ から d 値を出し、**d 比**で格子型を推定する (実データでは 5.7°/10.9° の +残差 →
  d=5.258/3.729/2.640 の比から **cubic Fm-3m を独立同定**できた)。
- **強度比のズレ・ピーク分裂** → **対称性低下**の候補 (実データでは深充電の (220)/(400) 比
  ズレ → **Mn³⁺ Jahn-Teller 正方晶**。実 CIF で c/a_pc=1.054 = 5.4% 伸長)。
  部分群の候補を提示し**承認を得る**。
- **`baseline_numerator_fraction` が大きい** → 「モデルでは下げられない」= **データ側の問題**。
  **手順 1 に戻る** (相を足して誤魔化さない)。

#### J6 系統ブロックの再構成

```python
repair_frames(result, frames, phases,
              instrument={...},              # 系列と同じ装置設定
              two_theta_limits=[2.4, 18.0])  # ★系列を精密化したのと同じレンジ
```

- **`two_theta_limits` は必ず系列と同じ値を渡す**。省略すると修復試行だけが全域で走り、採用規則
  `rwp_after < rwp_before - rwp_tol` が**異なるデータ域の Rwp を比較**する。**エラーは出ず、
  無効な比較のまま「修復成功」が採用される**。「呼べるが黙って間違う」は「呼べない」より悪い。
- **`phases` には系列で使われている全相を渡す** (`appearances` の自動追加相を含む)。
  欠けるとツールがエラーにする — 黙って相を落として「修復成功」にしないため。
- `repairs` は Rwp 改善時のみ採用済 (規則なので自律)。
- **`needs_model_revision` はモデルの欠陥**。近傍 warm-start では直らない (両隣も同欠陥)。
  相集合/セル解放を**再構成**する (実データ: pure-mono ブロックは単相 mono+セル解放で
  9.1-10.7% → **6.5-8.1%**)。

**系全体が「前方単一パス由来の系統ブロック」で汚染されているとき (転移域で偽相が全域に湧く・
分率 0 近傍で esd 発散・`check_phase_set` が全相 flagged) は、フレーム単位の修復でなく
`anchored_sequential` で解き直す** (M10)。前方単一パスは初期フレーム依存 + 転移域セル汚染で脆く、
これらは**その脆さが生む病理**であって個別フレームの欠陥ではない。M10 は信頼フレーム (アンカー)
起点の双方向精密化 + **相集合の違う区間を Rwp でなく bic で選定**するため、相数が抑制され偽相が
全域に広がらない。`crossovers[].total_bic` で相数選定を検算できる。呼び方は `insitu` skill 手順 3′。

**bic でも nm 級の幅広い「相」が背景の合わせ残しを吸って勝つ** (#290; 実系列 180 フレーム中 36)。疑うときは
`anchor_config: {"admissibility": true}` (既定 OFF) で相ごとの admissibility を掛ける — 結晶子 ≥ 5 nm・格子が
軸ごとに区間を挟むアンカーの値の範囲 ±5%・争点の相 (両アンカーに共通でない相) は > 1 wt% かつ > 3 esd
(`min_weight_fraction` は **wt% 基準** — Scale 基準の `auto_freeze_minor_cells` とは座標系が違う)。
`crossovers[].rejected` に不採用の理由、`frames[i].inadmissible` が非空のフレームは**「収束せず」** —
相分率を結論に使わず、連続するブロックなら相集合/アンカーを見直す (J5/J6)。OFF で回した系列でも、
`crossovers[].validity_failures` の `adopted: true` の行と、`warnings` の「Uiso が発散した側」で同じ病理が分かる (#210)。

> ⚠ これは実際に起きた: per-frame 3 相固定 fit が **Rwp 8% のまま**、計量の近い tetragonal に
> 残留 monoclinic の強度を肩代わりさせ「tetra が増減する」非物理描像を生成した。当時 M10 は
> ② 未露出 (Issue #97) で使えず、③ はこれを「モデルの欠陥」と誤報告した。今は使える。

#### J4 参照構造の供給

**手組みモデルを信用しない**。実データでは手組み正方晶の**歪み方向が逆**で、
実験 tetra CIF (I4/mmm) の投入が決定打だった。MP かユーザー提供 CIF を優先する。

#### J8 電気化学との突合

BioLogic `.mpr` があるなら **`align_echem` で回折フレームを充放電曲線へ整列**し、各フレームの
電位・状態 (rest/charge/discharge) を得る。転移点 (相分率シグモイド onset/midpoint, 手順 3 の
`parametric_fit`) を電気化学イベントと突合する — **相転移が充放電と整合するか**が物理的妥当性の
決定的な傍証になる (実測 K₂Mn[Fe(CN)₆]: tetra JT ドームの頂点フレームが**充電カットオフ 2.100 V**
のフレームと一致し、転移の実在を裏付けた)。

```python
align_echem("K-10.mpr", offset_s=22.1, interval_s=283.0, n_frames=247)
# -> frames[]{frame, time_h, voltage_v, state, in_span} + curve 概要
```

- フレーム時刻は (a) `frame_epoch_s` (POSIX 秒の明示列)、または (b) **一定ケイデンス**
  `offset_s`+`interval_s`+`n_frames` で与える。operando は固定間隔取得が普通なので (b) が既定。
- `state` は Ns ステップ毎の正味 ΔQ から導出 (電流列不要)。範囲外フレームは `in_span=False`。
- **`.mpr` が無いとき**は分率の振動が多段酸化還元か artifact かは **dQ/dV 無しでは決まらない**ので
  **未確定と書く**。V-t / dQ/dV をユーザーに要求する (電圧を捏造しない)。

#### J9 クーロメトリー整合 (FR-318) — **アルカリ量収支で相集合と分率を検算する**

`alkali_budget` (MPR + 活物質質量 + 式量 + x₀) で per-frame の総アルカリ量目標を作り、
`charge_constraint` を付けて系列を回すと、各フレームに `alkali_x_xrd` (XRD 由来のモル平均) と
`alkali_x_echem` (クーロメトリー目標)・`alkali_residual` (差) が付く。**電気量は独立測定**なので:

- **`alkali_residual` の系統的ドリフト** = 不可逆容量/副反応 (電子がアルカリ挿抜以外に消費) の兆候。
  Rwp には出ない誤りの独立検出器 — J5 の「肩代わり」も総アルカリ量では隠しきれないことが多い。
- **`alkali_feasibility="infeasible"`** = クーロメトリー目標が相組成の凸包の外 = **相集合か x₀ が
  誤っている**強いシグナル (多相域の不可逆容量検出器)。J5 の相欠落仮説と突き合わせる。
- **アンカー `ab_check.delta_rwp` の超過警告** → x₀ 校正の**提案**が ledger に出る
  (`fr318_x0_calibration_proposal`, applied=False)。**採用はユーザー承認** (提案≠適用)。
- 数値の basis に注意: `alkali_x_xrd` は**重量分率を式量で割ったモル平均** (Scale でも wt% 単純平均
  でもない)。単相域では占有率×多重度/Z そのもの。

### 4. 改訂は必ず承認を挟む (ModelAction)

相の追加/除外・対称性変更・セル解放方針の変更は**ユーザー承認後に適用**し、
**Rwp 改善 ∧ 物理妥当性維持**で受理、外れれば**可逆棄却** (P2 非破壊・ledger 追記)。
**提案≠適用**。

### 5. 因果を確定させる

「直った」で終わらせない。**単一変数の統制実験**で真因を特定する。

> 実例: Rwp 66% を「プロファイル初期値のせい」と誤診し W=180 を入れた (68% — 効いていない
> 手がかりを無視した)。統制実験で真因は **CIF 空間群設定バグ**と判明:
> 正しい CIF は W=1→19.94% / W=180→26.14%、壊れた CIF は W=1→75.10% / W=180→72.48%。
> **手で入れた W=180 はむしろ悪化させていた**。

### 6. 報告

**Rwp と併せて、相集合の完全性をどう確認したかを必ず書く**。未確定は未確定と書く。
**成果物の置き場所 (`gpx_dir`) を書く** — 疑った根拠を人間が開いて確かめられるようにする。

> ⚠ **`phase_fractions` は Scale であって重量分率 (wt%) ではない** — 出版値・定量相分析には
> **`phase_weight_fractions` ± `phase_weight_fraction_esd`** を使う (手順 7)。

### 7. 定量値を報告する — **`phase_fractions` は wt% ではない**

**`phase_fractions` は Scale (HAP Scale を和=1 に正規化した値) であって重量分率ではない**。
Scale は単位胞の散乱能に対する比例係数であり、**単位胞質量が相間で異なると重量分率と乖離する**。

> 実測 (K₂Mn[Fe(CN)₆]): cubic 1103.4 amu vs tetra 517.8 amu → **同じ fit で 65.6 Scale% が
> 実際には 47.2 wt%** (この点で 1.39 倍の誤り)。「tetra ドーム頂点 65.6%」と報告した数値は誤りだった。
>
> **乖離の大きさはフレーム毎に違う** (実測: fr112 1.62 / fr120 1.48 / fr124 1.41 / fr126 1.39 倍)。
> 大きさを決めるのは相の**単位胞質量比** (ここでは 2.13 倍) と**そのフレームの分率**である。
> ⚠ **単一の換算係数は存在しない — Scale に係数を掛けて wt% を作ってはならない**。
> 必ず `phase_weight_fractions` を読むこと。

| キー | 何か | 使いどころ |
|---|---|---|
| `phase_fractions` | **Scale** の正規化値 | **同一 basis 内の相対比較のみ** (新相の有意性・張り付き検出)。**転移の追跡には使えない** (下記) |
| `phase_weight_fractions` | **重量 (質量) 分率** (GSAS `calcMassFracs` が精密化占有率込みで算出) | **出版値・定量相分析はこちら**。転移温度もこちら基準 |
| `phase_weight_fraction_esd` | 重量分率の esd (共分散から伝播) | **出版には esd 必須** |
| `cell_esd` | 格子 esd (a,b,c,α,β,γ) | 同上 (esd 無しの格子は出版できない)。**3 状態を区別する → 下記** |

#### `cell_esd` の 3 状態 — `0.0` と `null` は**意味が違う**

```json
"cell_esd": {"mono":  [0.0133, 0.0177, 0.0109, 0.0, 0.1300, 0.0],
             "cubic": [null, null, null, null, null, null]}
```

| 値 | 意味 | どう報告するか |
|---|---|---|
| `>0` | 解放して精密化した項の su | `a = 10.0316(133)` |
| `0.0` | **対称拘束で厳密に固定** (monoclinic の α/γ = 90° 等) | 90° は定義値。esd を付けない |
| `null` | **そのフレームで格子を解放していない** — `refine_cell=False` / `auto_freeze_minor_cells` による凍結・セル段の revert・未精密化 | 「参照値に固定 (not refined)」と書く。**esd を付けてはならない** (値は入力 CIF 由来であってこのデータから決まっていない) |
| 相ごと欠落 | 抽出できなかった (共分散構造の異常) | 出版せず原因を調べる |

⚠ **「0 なら固定」と推論しないこと** — 解放した相の中にも真の `0.0` (対称拘束) がある。
凍結は `null` でしか判らない。`auto_freeze_minor_cells` は**あなたが相を名指ししなくても**
Scale が閾値未満の相を凍結するので、**どの相が凍結されたかは `cell_esd` の `null` で読む**
(`auto_rietveld` の `stages[].note` の `auto_frozen_cells=` にも出る)。

**「Scale は相対比較なら安全」は転移推定には当てはまらない**: `parametric_fit` の転移温度は
「曲線が**絶対レベル** 0.50 (midpoint) / 0.10 (onset) を横切る軸値」であり、y 軸が Scale か
wt% かで交差位置が動く。**Scale から転移温度を出さないこと**。

> 実測 (K₂Mn[Fe(CN)₆] tetra 充電域): **同じ精密化**から Scale は「midpoint 9.515 h」を、
> wt% は「**転移なし**」を出した。Scale が midpoint と呼んだ点は実際には **34.0 wt%** だった。

`parametric_fit` は既定で重量分率基準 (`basis="weight"`)、返り値の **`fraction_basis`** に
どちらで出したかが入る。**`"weight"` でなければ報告しない**。`basis="scale"` は診断専用。

これらを返すツール (**どれも同じキー名**):

| ツール | どこに |
|---|---|
| `sequential_rietveld` | `result["frames"][i]` (フレーム毎) |
| `repair_frames` | `out["repairs"][j]` (**修復したフレーム毎**) |
| `auto_rietveld` | 結果直下 |

> **修復したフレームは `repairs[]` の値で置き換えて報告する** — `result["frames"][i]` は
> **修復前**の値のままである (`repair_frames` は非破壊で元の系列を書き換えない)。
> **成果物 (`gpx_path`) も同じ** — 修復後の fit は `repairs[j]["gpx_path"]` にある
> (`frames[i]["gpx_path"]` は修復前の fit)。MEM を掛ける/開き直すときは取り違えないこと。
> 試したが棄却された修復の fit は `ledger_entries` の `insitu_repair_rejected` 行の `gpx_path` に
> ある (`repairs[]` には現れない。`needs_model_revision` のうち近傍が無く試せなかったフレームには
> fit が無い)。
> `target_frames` で名指しするのは `check_phase_set` が「信用するな」と言ったフレームであり、
> 実測ではそれが**転移ドーム頂点の直前 (125-130) = 報告の主要値そのもの**だった。

空 dict = その精密化から値が得られなかった (共分散なし/未収束) の意味で、**esd=0 ではない**。

### 8. 固溶体 vs 二相反応を判別する (J10, FR-313) — **転移域の描像を確定する前に**

ある区間で格子が動く/相分率が動くように見えるとき、それが **固溶体** (単相の格子が連続変化)
なのか **二相反応** (端成分 2 相の分率が変化) なのかは、Rwp を見比べても決まらない
(両モデルが近い Rwp を出す = 僅差)。`discriminate` に判定させる。

```
discriminate(
    series={"data_paths": [...frame files...], },  # または {two_theta, intensities}
    initial_phases=[{"phase_ref": "...", "lattice": {...}, "structure_ref": "<CIF パス>"}],
    frame_range=[start, end],
    data_format="XYE",              # data_paths のとき
    config={"nested_arbitration": {}},   # 僅差を nested 物理尤度で再裁定 (#76) するなら付ける
)
```

- **`structure_ref`** (実 CIF パス) を各相に入れる。`identify_and_add_phase` の出力 CIF や
  `convert_pattern` の出力を渡せる。入れないと格子/scale のみの判別 (プレースホルダ構造) になる。
- `structure_ref` の CIF は GSAS が読む前に**特殊位置へ吸着**される (4 桁の 1/3 を GSAS-II は
  一般位置 = 多重度 3 倍と読み、Rwp は良いまま組成が壊れる)。`warnings` の
  「特殊位置へ吸着した原子 …」は**入力 CIF の桁が足りなかった**記録 (入力 CIF は書き換えない)、
  「特殊位置への吸着を見送った …」は**多重度を保証できていない**記録 — 後者が出たら理由
  (対称操作ループ欠落・H-M 名の設定接尾辞など) を CIF 側で直してから判別を読む。
- 端成分 2 相は **同構造・別格子** が前提 (`phase_ref` 共有)。異構造 2 相反応はスコープ外。
- `verdict` が `undecided` のときは **確定を主張しない**。`escalations` に理由 (僅差/両仮説高 R/
  比較不能) が入る。僅差なら `config.nested_arbitration` を付けて再裁定を試す —
  `adjudicated_by` が `nested`/`laplace` になり `nested_delta_evidence` (BIC 等価スケール) で
  解消できたか読む。それでも undecided なら人間の確認を要求する。

## 禁止事項

- **Rwp が良いことを根拠に相集合を正しいと結論しない** (J5/J7 の失敗は Rwp 8% で起きた)。
- **`phase_fractions` (Scale) を wt% として報告しない** (実測 1.39-1.62 倍誤る。**倍率はフレーム
  毎に違うので換算係数で直せない**)。定量相分析の出版値は
  `phase_weight_fractions` ± `phase_weight_fraction_esd`。
- **閾値を「期待した数字」に合わせて調整しない**。②/① の助言器は提案のみ、実測値を報告する。
- **系統ブロックを近傍 warm-start で「直そう」としない** (両隣も同欠陥 = 無効)。
- **「対策を入れたら直った」で因果を確定させない**。
- **残差を説明するためだけに相を足さない**。`baseline_numerator_fraction` が大きいときは
  データ側の問題であり、相追加は誤魔化しになる。

## 権限境界

| 判断 | 決定論コア (自律) | ③ (あなた/ユーザー) |
|---|---|---|
| データ品質の検出・2θ 上限の提案 | ✅ 提示のみ | ✅ 生データの要求はユーザーへ |
| 不連続フレームの近傍 warm-start 修復 | ✅ 自律 (Rwp 改善時のみ採用・ledger) | `needs_model_revision` を判断 |
| **新相の自動追加** (`phase_id` 有効時) | 🟡 **受理基準で自律採用する** (frac∧Rwp∧validity) | ✅ **`appearances` を監査**し化学妥当性を確認・疑わしきはユーザー承認 |
| 相集合の完全性 (相の**欠落**) | ❌ **原理的に不可** | ✅ **あなたが疑う** |
| **③ が判断して**相を追加/除外・対称性変更・構造改訂 | ❌ | ✅ **ユーザー承認必須** |

> **注意**: `sequential_rietveld` に `phase_id` を渡すと、**コアは承認なしに相を追加する**
> (受理基準を満たす場合のみ・可逆棄却つき — `insitu` skill と同じ挙動)。「相集合は自分が
> 変えない限り不変」と思い込まないこと。**`appearances` を必ず読み**、追加された相が化学的に
> 妥当か・未指数ピークを説明するかを ③ が判断する。承認が要るのは**あなたが判断して行う**
> 改訂 (相の追加/除外・対称性変更・構造改訂) である。

**なぜ相の欠落は自律検出できないか**: 受理基準は「**追加された相が残差を説明するか**」しか見ない。
欠落相は**その視野の外**にあり、しかも欠けた相の強度は計量の近い別相が肩代わりして Rwp を保つ。
**統計量では検出できない。③ が疑う以外に手段が無い。**

## 前提

- GSAS-II (GSASIIscriptable) が導入されていること。未導入なら該当ツールが error を返す。
- 相同定は Materials Project キーを使う (`.env` の `MATERIALS_PROJECT_API` を自動読込, #51)。
  無い場合は CIF を直接指定する運用に切り替える。
