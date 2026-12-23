# TopasAId の規則と Tsumugin の対応表

TopasAId (Durham University ほか、MIT) がまとめた TOPAS 解析の規則 166 件を、Tsumugin での扱いに分類した表。
原文 (英語) は同梱してある。規則の理由や細かい数値を知りたいときだけ開く。

- [R1–R83: Rietveld の進め方](../third_party/topasaid/references/27-rietveld-workflow-conventions.md)
- [FI1–FI23・IN1–IN26: ピークフィットと指数付け](../third_party/topasaid/references/29-indexing-workflow-conventions.md)
- [SM1–SM33: 相の検索と照合](../third_party/topasaid/references/search-match-conventions.md)

**使うときの決まり**

- **原文と食い違うときは、この対応表を優先する。** 原文は TOPAS を直接操作する人と TopasAId のスクリプトに向けて
  書かれている。Tsumugin で測って採らなかった規則もある。
- **INP を手で書かない・編集しない。** 原文の INP の断片やマクロは写さず、Tsumugin の JSON の MCP ツールだけを使う。
  INP は Tsumugin が生成する。
- 原文の `TOPASAID_DIR/…` は、利用者が別に入れた TopasAId を指す。Tsumugin には入っていない。
- 相の追加・削除、構造の改訂、占有率の割り当ては、規則に書いてあってもユーザーの承認を取ってから行う。

**分類**

| 分類 | 意味 |
|---|---|
| 実装済み | 該当する経路では、指定しなくても働く。根拠のコード位置 (`src/tsumugin/` から) を添えた |
| 可能 | 既定では働かない。段フラグか引数で指定すればできる。書き方を添えた |
| 未対応 | その機能が無い。規則どおりにできたとは言わない |
| 不採用 | 検討したうえで採っていない。理由を添えた |
| 対象外 | TopasAId の運用やスクリプトに固有で、Tsumugin には当てはまる場面が無い |

断りの無い限り `backend="topas"` の経路の話である。GSAS 経路でだけできるものは、そう書いた。
⚠ `backend` を省くと GSAS-II で回る。比べる解析どうしでは、必ず同じ `backend` を渡す。「部分的」と書いた行は、
規則の一部だけを満たす。対応の確認は 2026-12-23 の `main` (PR #308 まで) と、上流のコミット `e28dcff` に対して行った。
[M12 のベンチマーク](../../../docs/benchmark/m12-topas/README.md)が引く規則番号は、それより前の上流コミット `06ce124b` のもの。

## 集計

| | 実装済み | 可能 | 未対応 | 不採用 | 対象外 | 計 |
|---|---|---|---|---|---|---|
| R | 38 | 19 | 14 | 3 | 9 | 83 |
| FI | 1 | 0 | 19 | 2 | 1 | 23 |
| IN | 0 | 0 | 26 | 0 | 0 | 26 |
| SM | 5 | 4 | 18 | 0 | 7 | 34 |
| **計** | 44 | 23 | 77 | 5 | 17 | 166 |

指数付けと、ピークリストを作るためのピークフィットは、機能そのものが無い。FI と IN のほとんどが未対応なのはそのため。

## R: Rietveld の進め方

### 装置とピーク形状

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| R1 | 実装済み | 波長を推測しない。装置ファイルに波長が無ければ止まる (`topas/instrument.py::_emission_lines`)。手がかりは `read_pattern_metadata(data_path=…)` と `list_instrument_presets()` で探し、無ければユーザーに聞く。⚠ `propose_data_preprocessing(wavelength=…)`・`identify_and_add_phase(wavelength=…)`・`sequential_rietveld(phase_id=…)` の `wavelength` と、session を取るツールは、省略すると Cu Kα1 とみなす |
| R2 | 実装済み | 偏光因子は装置ファイルの `Polariz.` から組み、無ければ止まる (`topas/instrument.py::lab_lp_factor_line`)。角度を推測せずユーザーに聞き、`create_instrument_params(polarization=…)` で書く。⚠ **このツールは `polarization` を省くと既定値 (実験室 0.7・放射光 0.95) を黙って書く**ので、必ず渡す |
| R3 | 未対応 | 可変スリットの強度補正は無い。可変スリットで測ったデータかをユーザーに確かめ、そうなら強度に由来する値 (ADP・占有率・重量分率) が偏りうると伝える |
| R4 | 不採用 | 理由: 解析的な Cu Kα の放射プロファイルを実測で比べると、Rwp の差は 0.02〜0.03 ポイントしかない。一方で装置ファイルの波長を上書きし、格子が 6×10⁻⁵ 動く。波長は装置ファイルの値を使う (R1 を優先) |
| R5 | 実装済み | INP の先頭の統計行は自動で入る (`topas/inp.py::_header`) |
| R6 | 実装済み | 軸発散の非対称は `S3 peak_shape` で解く (`topas/recipe.py::build_topas_recipe`)。実測の装置分解能が軸発散の値を持つときは固定する |
| R7 | 実装済み | TCHZ が既定の形 (`topas/instrument.py::tchz_line`)。放射プロファイルの組は使わない (R4) |
| R8 | 未対応 | TCHZ を外し、サイズと歪みだけで合わせる形は無い。規則の後半 (TCHZ と同時に解かない) は守っていて、同時に解いた結果には警告が付く |
| R9 | 可能 | 標準試料で測った分解能を `histograms[].instrument_profile` に入れて `auto_rietveld(histograms=…, backend="topas")`。TCHZ を固定し、サイズと歪みの段が既定の段列に入る。**サイズと歪みを引用できるのはこの経路だけ** |
| R10 | 未対応 | 基本パラメータ法は無い |
| R11 | 実装済み | ピーク形状は相のブロックの中に書かれる (`topas/inp.py::_str_block`)。利用者が置き場所を気にする必要は無い |
| R12 | 実装済み | 部分的。放射光も TCHZ で合わせる。始めの幅は装置ファイルの係数から取る (`topas/instrument.py::histogram_to_topas`)。Voigt 関数の選択肢は無い |

### 範囲・ADP・占有率

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| R13 | 実装済み | 低角 (d ≥ 1.343 Å、Cu で約 70°) だけで合わせてから、`S8 full_range` で全域へ広げる (`topas/fitrange.py::restricted_limits`)。残る反射が 20 本に満たないときは狭めない。自分で段を書くなら `{"restrict_d_min": 1.34}`。最後の段には付けない |
| R14 | 可能 | 最初の反射から下限を決める計算は無い。`propose_data_preprocessing(path=…)` の提案を見て、`histograms[].two_theta_limits` に入れる。この提案の下限は低角の裾の終わりで、「最初の反射の 2° 手前」ではない |
| R83 | 実装済み | 範囲を広げる段で背景の係数を解き直す (`topas/recipe.py::build_topas_recipe`) |
| R15 | 実装済み | 部分的。全原子で 1 つの ADP から始め、次に原子別へ進む (`topas/recipe.py::build_topas_recipe`)。元素ごとの段と異方性 ADP は無い |
| R16 | 可能 | 透過配置の試料吸収なら `{"absorption": true}` の段を足す: `auto_rietveld(stages=…, backend="topas")`。反射配置 (Bragg-Brentano) では止まる。表面粗さと可変スリットの補正は無い (R3) |
| R17 | 実装済み | 負の ADP を 0 に丸めず、妥当性の不合格として出す (`autorietveld/validity.py::check_validity`)。−5〜20 Å² の範囲は設けていない |
| R73 | 実装済み | 占有率は、相の宣言 (`phases[].free_occupancy_labels` など) があるときだけ解く (`topas/recipe.py::build_topas_recipe`) |
| R74 | 未対応 | データが占有率に鈍いことを知らせる警告は無い。散乱のコントラストと esd を見て自分で判断し、ユーザーに伝える |
| R75 | 可能 | `phases[].mixed_occupancy_groups` で宣言して `auto_rietveld(phases=…, backend="topas")`。TOPAS は 2 原子の組だけで、占有率は 0〜1 に収める (規則の −0.1〜1.1 ではない)。3 種以上は GSAS 経路で回す |
| R76 | 可能 | 分裂サイトは `phases[].occupancy_sum_groups` で和を決める: `auto_rietveld(phases=…, backend="topas")`。座標は別々に解かれる。何を解くかはユーザーに確かめる |
| R77 | 実装済み | 占有率と ADP の相関が 80% 以上の組を `final_checks.occupancy_adp_correlations` に出す (`topas/finalize.py::occupancy_adp_correlations`)。載った占有率は、ADP を固定した解析と比べてから使う |
| R78 | 未対応 | 同じ位置にある原子を自動では束ねず、警告も出さない。占有率を解く前に CIF を見て、R75・R76 の宣言を付ける |

### 解く順番

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| R18 | 実装済み | 常に段階を踏む (`topas/recipe.py::build_topas_recipe`)。最初から全部を解くことはしない |
| R19 | 実装済み | スケールと背景、幅、格子とゼロ点の順に解く (`topas/recipe.py::build_topas_recipe`)。格子は背景と同時ではなく、その 2 つ後の段 |
| R20 | 未対応 | スケールの初期値を手で決める引数は無い。計算と観測のピークが重ならないなら、格子の初期値を直す |
| R21 | 未対応 | 収束を助けるためにピークを人工的に広げる手段は無い |
| R22 | 可能 | 多項式の項数は `auto_rietveld(background_coeffs=12, backend="topas")`、幅の広いこぶは `histograms[].background_peaks` (形は固定)。低角で立ち上がる 1/x の項は 0 に固定してある |
| R23 | 実装済み | TOPAS ではゼロ点だけを解き、試料変位は同時に解かない。範囲は ±0.5° (`topas/instrument.py::ZERO_POINT_LIMIT_DEG`) |
| R24 | 実装済み | 長さ 1%・角度 1° を超える格子の移動に警告する (`topas/finalize.py::cell_drift_warnings`) |
| R25 | 実装済み | ピーク形状を格子の後、座標の前に解く (`topas/recipe.py::build_topas_recipe`)。幅が広がりすぎた解は R39 の検査で調べる |
| R26 | 可能 | 選択配向は既定では試さない。必要なら `{"preferred_orientation": 4}` の段を足す: `auto_rietveld(stages=…, backend="topas")`。足した段は既定の段列の後ろに付くので、座標より前には試せない |
| R27 | 実装済み | X 線だけの解析で、原子番号が相の最大の半分以上の原子を先に解く (`topas/flags.py::HEAVY_COORDS`、PR #308 でマージ済み)。効果は小さい。中性子が混ざる解析では分けない |
| R28 | 未対応 | 部分的。軽い原子は重い原子の後に解くが、全域へ広げる前に解く。規則は「全域へ広げた後」としている。この違いの良し悪しは測っていない |
| R29 | 可能 | ⚠ **有機・分子性の構造でも、既定では座標を解く。** 固定するなら `phases[].frozen_coord_labels` に全原子を入れて `auto_rietveld(phases=…, backend="topas")`。距離・角度の拘束を渡す引数は MCP に無い (GSAS 経路の Python の関数にはある)。剛体と z-matrix も無い |
| R30 | 実装済み | 省いていた Gaussian 幅の U,V を最後に戻す (`topas/recipe.py::build_topas_recipe`) |
| R31 | 実装済み | 最後に Pawley と同じ考えで到達可能な Rwp を測り、`final_checks.pawley` に出す (`topas/engine.py::_pawley_comparison`)。採用する解は変えない。解析の最初に Pawley で格子を確かめることはできない |

### 図・張り付き・偽の極小

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| R32 | 実装済み | 部分的。最後に受理した段の観測・計算・相ごとの寄与をファイルに残す (`topas/result_export.py::collect_pattern_outputs`、結果の `fit_pattern_paths`)。途中の段の図と反射位置は残さない |
| R33 | 対象外 | TopasAId の描画スクリプトの使い分け。Tsumugin は図を描かず、`fit_pattern_paths` の数値を渡す |
| R34 | 未対応 | 反射位置の印は出力に無い |
| R35 | 未対応 | 部分的。結晶子サイズが 500 nm を超えると「感度の外」と警告する。規則のように 9999 に固定して解き直すことはしない。警告の付いた値は引用しない |
| R36 | 未対応 | 部分的。歪みが下限に張り付くと警告するが、固定して解き直すことはしない |
| R37 | 対象外 | INP の書き方の規則。上下限は Tsumugin が決めて書く |
| R38 | 実装済み | 前の段の値を引き継ぎ、解いた値を初期値へ戻さない (`topas/carry.py::carry_refined_values`) |
| R39 | 実装済み | ピーク形状を小さい値へ戻して解き直し、良い方を採る (`topas/finalize.py::reset_peak_shape`)。結果は `final_checks.false_minimum` |
| R40 | 実装済み | 戻した段を、後の段が受理された後でもう一度試す (`topas/finalize.py::retest_stages`)。段列に入れなかったもの (選択配向など) は試さない |
| R41 | 可能 | TOPAS 経路は等方の広がりだけ。異方性は GSAS 経路で `{"size_strain": "uniaxial"}` か `{"size_strain": "generalized"}` の段を足す: `auto_rietveld(stages=…, backend="gsasii")` |
| R42 | 可能 | GSAS 経路の `{"size_strain": "generalized"}` が Stephens と同じ考えのモデル: `auto_rietveld(stages=…, backend="gsasii")`。TOPAS の Stephens マクロは使えない |
| R43 | 可能 | March-Dollase は GSAS 経路の `{"preferred_orientation": 1}` だけ。TOPAS 経路は偶数次 (8 次まで) の球面調和: `auto_rietveld(stages=…, backend="topas")` |
| R44 | 可能 | `propose_data_preprocessing(path=…)` の候補を見て、ユーザーの承認を取ってから `histograms[].excluded_regions` に入れる |

### ファイルの扱いと報告

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| R45 | 対象外 | INP を VS Code で開く運用。Tsumugin は INP を人に編集させない |
| R46 | 実装済み | 段ごとに値を引き継いで INP を作り直す (`topas/carry.py::carry_refined_values`)。`.out` を写す作業は要らない |
| R47 | 対象外 | INP を使い回すときの注意。Tsumugin は毎回作り直す |
| R48 | 対象外 | TopasAId が作る HTML を開く運用 |
| R49 | 対象外 | 同じく HTML の一覧を出す運用。Tsumugin では採用した解析の `gpx_path` を報告に添える |
| R50 | 不採用 | 理由: TOPAS のインストール先にあるファイルを上書きする。解析の道具が、利用者の TOPAS の設定に触れないようにしている |
| R51 | 実装済み | 反射は採用した解と同じモデルから作る (`topas/engine.py::_pawley_comparison`)。手で並べない |
| R52 | 対象外 | 報告に日付を書く。Tsumugin は報告書を作らないので、書く人が従えばよい |
| R53 | 未対応 | 母数の数は段ごとに `stages[].n_params` に出る。構造と非構造の内訳は出ない |
| R54 | 実装済み | 座標と esd は `atom_coords`・`atom_coord_esd` に出る (`topas/engine.py::_atom_coord_maps`)。報告には `publishable_values` にある値だけを書く |
| R79 | 実装済み | 部分的。解いていない占有率は esd が `null` になる (`topas/engine.py::_atom_scalar_maps`)。固定した値の出どころ (CIF など) は報告に自分で書く |
| R55 | 実装済み | どちらの解を採ったかは `final_checks.false_minimum` に出る (`topas/engine.py::_final_check_report`) |
| R56 | 不採用 | 理由: TopasAId で解析したと書く結びの文である。Tsumugin で回した解析に付けると事実と違う |

### 定量分析と相の候補

定量分析だけのための段列は無い。下の「可能」は、通常の段列に指定を足す形になる。

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| R57 | 可能 | 選択肢の 1 つ目 (CIF の値で固定) は `phases[].frozen_uiso_labels` に全原子を入れて `auto_rietveld(phases=…, backend="topas")`。2 つ目 (全相で 1 つの ADP) は無い。`{"uiso": "shared"}` は相ごとに 1 つ |
| R58 | 可能 | 既定では座標を解く。`phases[].frozen_coord_labels` に全原子を入れて `auto_rietveld(phases=…, backend="topas")` |
| R59 | 実装済み | 部分的。TOPAS 経路は 1% (R24) を超えたときに警告するだけで、合否は変えない (`topas/finalize.py::cell_drift_warnings`)。0.5% で妥当性を不合格にするのは GSAS 経路。0.5〜1% の移動は `refined_cells` を見て自分で確かめる |
| R60 | 未対応 | 選べるのは TCHZ と、分解能を固定する形 (R9) だけ。規則が勧める (ii) と (iv) は無い |
| R61 | 可能 | 候補ごとに 1 回ずつ `auto_rietveld(histograms=…, phases=…, backend="topas")` を回す。範囲は `histograms[].two_theta_limits`、座標と ADP は R57・R58 の指定で固定する。ADP とゼロ点の範囲は変えられない |
| R62 | 可能 | 候補を 1 相ずつ合わせた Rwp だけで落とさない。残った候補は組にして `auto_rietveld(phases=…, backend="topas")` で確かめる |
| R63 | 実装済み | 部分的。系列の解析では、同定のスコアで足切りした残りを全部試し、最も良いものを足す (`insitu/engine.py::_try_add_phase`)。⚠ **受理の判定は規則と違い、既定では Rwp の相対改善 1%。** 有意性で判定する案は PR #309 (未マージ。既定は変えない) にある。単一の測定では自動で試さない |
| R64 | 実装済み | 部分的。逐次減算の同定は、背景を引いた残差を、生の計数から見積もった雑音と比べる (`reference/iterative.py::identify_pattern`)。Rietveld の候補の検査には使っていない |
| R65 | 可能 | 残った相を全部入れて `auto_rietveld(phases=…, backend="topas")`。全域への拡張は既定で行う |
| R66 | 可能 | 自動では戻さない。落とした相を足した組をもう一度 `auto_rietveld(phases=…, backend="topas")` で回して比べる |
| R67 | 可能 | 自動では消さない。格子の移動とサイズ、重量分率を見て、ユーザーの承認を取ってから `refine_with_revisions(actions=…, backend="topas")` に `RemovePhase` を渡す |
| R68 | 対象外 | 報告の書き方。Tsumugin では `warnings` と `judgment_requests` の内容を報告に書く |
| R69 | 実装済み | 重量分率と esd を `phase_weight_fractions`・`phase_weight_fraction_esd` に出す (`topas/inp.py::_str_block`) |
| R70 | 未対応 | 試料全体の元素組成は出ない |
| R71 | 対象外 | 円グラフを付ける報告の形。Tsumugin は図を描かない |

### 放射光・中性子

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| R72 | 実装済み | 装置ファイルの係数から始め (`topas/instrument.py::histogram_to_topas`)、R39 の検査では放射光の幅を実験室の 1/10 に戻す (`topas/finalize.py::_FINE_WIDTH`) |
| R80 | 実装済み | GSAS 形式の TOF データは、強度と σ をビン幅で割って読む (`reference/io.py::load_pattern_with_esd`) |
| R81 | 実装済み | 選択配向は、中性子でも X 線でも既定では試さない (`topas/recipe.py::build_topas_recipe`) |
| R82 | 実装済み | 部分的。TOF の位置の係数は装置ファイルの値に固定する (`topas/instrument.py::histogram_to_topas`)。TOPAS 経路では、どのバンクの係数も解けない |

## FI: ピークフィット

Tsumugin には、ピークを 1 本ずつフィットして指数付け用のリストを作る機能が無い。必要なら、TopasAId か TOPAS を別に使うよう
ユーザーに伝える。

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| FI1 | 実装済み | 放射線を推測しない点は R1・R2 と同じ (`topas/instrument.py::_emission_lines`)。ピークの面積だけのフィットは無い |
| FI2 | 不採用 | 理由: 相の同定では、観測から Kα2 を引く代わりに、計算側のピークに Kα2 を足す方式を採っている (`reference/kalpha.py::add_kalpha2_satellites`)。既定では働かず、同定のツールの `kalpha2` 引数で指定する (今は呼べない。SM の節を参照) |
| FI3 | 不採用 | 理由: FI2 と同じ。観測から Kα2 を引かないので、引く手順も要らない |
| FI4 | 未対応 | 同定で使うピーク検出は、最大強度の 5% を超える極大を拾うだけ。σ のしきい値も面積も無いので、弱い線を落とす |
| FI5 | 未対応 | ピークフィットが無い |
| FI6 | 未対応 | ピークフィットが無い |
| FI7 | 未対応 | ピークフィットが無い |
| FI8 | 未対応 | ピークフィットは無い。残差を Rwp ではなく場所で見る考えは、Rietveld の `residual_report(x=…, yobs=…, ycalc=…)` で使える |
| FI9 | 未対応 | 残差の形から幅の過不足を判定する機能は無い。考え方は Rietveld の残差を読むときにも役立つ |
| FI10 | 未対応 | ピークフィットが無い |
| FI11 | 未対応 | ピークフィットが無い |
| FI12 | 未対応 | 線幅の分類が無い |
| FI13 | 未対応 | 線幅の分類が無い |
| FI14 | 未対応 | 線幅の分類が無い |
| FI15 | 未対応 | 線幅の分類が無い。「線幅の系統を相と同一視しない」という注意は、残差を読むときにも当てはまる |
| FI16 | 未対応 | 線の 3 段階の分類が無い |
| FI17 | 未対応 | 線の 3 段階の分類が無い |
| FI18 | 未対応 | Kβ と W Lα の線を見分ける機能は無い。位置を手で計算して確かめる |
| FI19 | 未対応 | ピークリストが無い |
| FI20 | 未対応 | ピークフィットが無い |
| FI21 | 未対応 | ピークフィットが無い。Rietveld での同じ検査は R39 |
| FI22 | 未対応 | 不純物のピークを書き出して他の解析へ渡す機能は無い |
| FI23 | 対象外 | TopasAId の描画スクリプトの使い方 |

## IN: 指数付け

Tsumugin に指数付けの機能は無い。格子が分からない相は、指数付けを別の道具で行ってもらい、得られた構造の CIF から始める。
既知の構造どうしの比較なら `compare_structure_models(histograms=…, variants=…)` が使える (GSAS 経路、BIC で比べる)。

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| IN1 | 未対応 | 指数付けが無い |
| IN2 | 未対応 | 指数付けが無い |
| IN3 | 未対応 | 指数付けが無い |
| IN4 | 未対応 | 指数付けが無い |
| IN5 | 未対応 | 指数付けが無い |
| IN6 | 未対応 | 指数付けが無い |
| IN7 | 未対応 | 格子の候補をまとめる機能が無い |
| IN8 | 未対応 | 格子の候補を評価する機能が無い |
| IN9 | 未対応 | 既約格子で候補を比べる機能が無い |
| IN10 | 未対応 | 予測される反射の数で候補を比べる機能が無い |
| IN11 | 未対応 | 指数付けの結果から既知の格子を探す機能が無い |
| IN12 | 未対応 | 擬対称の検査が無い |
| IN13 | 未対応 | 指数付けが無い |
| IN14 | 未対応 | 指数付けが無い |
| IN15 | 未対応 | 指数付けが無い |
| IN16 | 未対応 | 超格子の検査が無い。弱い反射が説明されずに残っていないかは、`residual_report(x=…, yobs=…, ycalc=…)` で見る |
| IN17 | 未対応 | 格子の候補を Pawley で比べる機能が無い。R31 の比較は、採用した解の格子を固定して行うもの |
| IN18 | 未対応 | 格子の候補を Pawley で比べる機能が無い |
| IN19 | 未対応 | 消滅則を Pawley で調べる機能が無い |
| IN20 | 未対応 | 消滅則を表にする機能が無い |
| IN21 | 未対応 | 空間群を消滅則から選ぶ機能が無い |
| IN22 | 未対応 | 強度の統計から対称心を推定する機能が無い |
| IN23 | 未対応 | 消滅記号の確率評価が無い |
| IN24 | 未対応 | 指数付けが無い |
| IN25 | 未対応 | 指数付けが無い |
| IN26 | 未対応 | 格子の候補を Z や密度で確かめる機能は無い |

## SM: 相の検索と照合

⚠ **配布している MCP サーバでは `identify_phases`・`identify_phase_mixtures`・`identify_pattern` が使えない。** 相ライブラリの
供給元を設定する口が無く、必ず `reference_provider` のエラーが返る (2026-12-23 に確認)。下で「コアの機能」と書いたものは
コードにはあるが、この 3 つを通しては呼べない。今使えるのは、Materials Project を直接引く
`identify_and_add_phase(two_theta=…, intensity=…, elements=…, workdir=…)` と、系列の `sequential_rietveld(phase_id=…)` で、
どちらも Materials Project の API キーが要る。⚠ どちらも波長を省くと Cu Kα1 で探すので、必ず渡す (R1)。

| 規則 | 分類 | Tsumugin での扱い |
|---|---|---|
| SM1 | 実装済み | スコアは決定論的なコードが出す (`reference/scoring.py::dara_peak_score`)。手で付け直さない |
| SM2 | 対象外 | TopasAId での Claude の分担。Tsumugin での分担は `phase-id` と `analyze` の「権限境界」に従う |
| SM3 | 可能 | 元素は必ずユーザーに確かめ、`identify_and_add_phase(elements=…)` に渡す。原料と「必ず含む元素」を渡す引数は無い |
| SM4 | 実装済み | 部分的。TOPAS の実行には必ず制限時間が付く (`topas/driver.py::run_tc`)。同時に 1 つだけにする排他は無いので、TOPAS の解析を並行して頼まない |
| SM5 | 未対応 | COD は MCP から引けない。取得の予行も無い |
| SM6 | 未対応 | 安定性などで外した候補の一覧と理由は出ない |
| SM7 | 対象外 | TopasAId のライブラリのファイル名の規則 |
| SM8 | 対象外 | TopasAId のライブラリへの取り込みの規則 |
| SM9 | 対象外 | TopasAId のライブラリの一括計算の規則 |
| SM10 | 可能 | 波長は測定ごとに `identify_and_add_phase(wavelength=…)` へ渡す。装置の条件は `create_instrument_params(from_data_path=…, out_path=…, polarization=…)` で装置ファイルにする。波長も偏光も、省くと既定値が黙って使われる (R1・R2)。推測で埋めない |
| SM11 | 実装済み | 部分的。Materials Project の等価な構造は 1 つにまとめる (`mp/provider.py::_select_representatives`)。セルのずれを許した似た回折図形のまとめは無い |
| SM12 | 実装済み | コアの機能。足りない線と余分な線の両方に罰を付ける (`reference/scoring.py::dara_peak_score`)。重みは規則と違う |
| SM13 | 未対応 | 残りが多いときに、格子の範囲を広げて探し直す手順は無い |
| SM14 | 未対応 | 主相が無いことの警告と、立方晶での指数付けは無い。説明できないピークが残ることは分かる (`unknown_phase_flag`、コアの機能) |
| SM15 | 未対応 | 高温の構造や、Kβ・W Lα の線に印を付ける機能は無い |
| SM16 | 未対応 | 候補を全部入れた 1 回の TOPAS 精密化で順位を付ける手順は無い |
| SM17 | 未対応 | 最初の反射から範囲の下限を決める計算が無い (R14) |
| SM18 | 未対応 | SM16 の順位が無い |
| SM19 | 実装済み | 部分的。系列の解析では、候補を足した精密化を実際に行って判定する (`insitu/engine.py::_accept_new_phase`)。判定は Rwp の相対改善 1% と Scale の割合で、有意性ではない (R63) |
| SM19a | 未対応 | 同じ組成の多形に「その相だけの線」を求める検査は無い |
| SM20 | 未対応 | 始めに入れた相を 1 つずつ外して確かめる手順は無い |
| SM21 | 未対応 | 格子の移動とサイズによる自動の消去は無い。判断の材料と手順は R67 |
| SM22 | 未対応 | 落とした相を最後に自動で試し直す手順は無い (手動なら R66) |
| SM23 | 未対応 | 新相の受理に有意性を使っていない。残差の自己相関を考慮した有意性は PR #309 (未マージ) にあり、そこでも既定の判定は変えない |
| SM24 | 未対応 | 残差との整合で候補を先に絞る手順は無い |
| SM25 | 未対応 | 弱い相を残差から拾い直す手順は無い |
| SM26 | 可能 | 既定では選択配向を入れない。必要なときだけ R43 の段を足す: `auto_rietveld(stages=…, backend="topas")` |
| SM27 | 可能 | 相の組を変えたモデルを `compare_structure_models(histograms=…, variants=…)` で比べる (GSAS 経路)。差は σ ではなく BIC。僅差ならユーザーに聞く |
| SM28 | 未対応 | 良い組への自動の置き換えはしない。相の変更はユーザーの承認を取る |
| SM29 | 未対応 | 相ごとの信頼度 (High・Medium など) は出ない |
| SM30 | 対象外 | TopasAId の仮の設定ファイルに付ける断り書き。Tsumugin の重量分率は、esd と `publishable_values` の状態を添えて報告する |
| SM31 | 未対応 | 広いこぶを自動で知らせる機能は無い。残差で見つけたら、非晶質か未知の成分がありうると報告する |
| SM32 | 対象外 | TopasAId の手順で止まる条件。Tsumugin で聞く条件は、各 Skill の「権限境界」に従う |
| SM33 | 対象外 | TopasAId のしきい値の変え方。Tsumugin のしきい値も、1 つのデータに合わせて変えない |
