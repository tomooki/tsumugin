---
name: analyze
description: 粉末回折 (X線/中性子) の全自動 Rietveld 解析を閉ループで進める。MCP 4 ツール (propose_data_preprocessing でデータレンジ/背景項数/除外領域候補を測って決めてから auto_rietveld / propose_next_actions / refine_with_revisions) を反復駆動し、SafeAction (背景/母数解放) は自律適用、ModelAction (データリミット/相追加削除/構造改訂/混合占有) は判断してユーザー承認を挟む。Rwp/GOF と物理妥当性でチュートリアル同等を目指す。
---

# tsumugin: Agentic Rietveld 解析 (③ 判断層)

あなた (Claude) が**判断者 ③** として、tsumugin の MCP 3 ツールを反復駆動し、フィット結果を
観測して次手を決め再実行する閉ループ解析を行う。ライブラリは決定論コア (①) と薄い MCP (②) を
提供し、**開放的判断 (R3) と構造改訂・事前知識 (R5) はあなたが担う**。

設計: `docs/design/m8-agentic-loop/architecture.md` / 手順詳細: M7 `AGENT_PLAYBOOK.md` §8。

## 使う MCP ツール (②)

| ツール | 役割 | 入出力 |
|---|---|---|
| `auto_rietveld` | 計器 (実行) | histograms/phases spec (JSON) → 段階別/最終 Rwp・格子・validity・**spec ハンドル**。任意で `stages` (追加段階, 下記) / `max_cyc` / **`search` (レシピ探索, 下記)** / **`multistart` (収束確認, 下記)** |
| `propose_data_preprocessing` | 計器 (提案) | 観測ファイルパス → **データレンジ / 背景項数 / 除外領域候補** (下記「精密化する前に」) |
| `propose_next_actions` | 計器 (診断) | 直前結果 + 残差シグネチャ → `ActionProposal[]` (rationale/priority/**safe**) |
| `refine_with_revisions` | アクチュエータ | spec + あなたが決めた `AnalysisAction[]` → 改訂適用して再実行。`stages`/`max_cyc`/`backend` も同様に渡せる |
| `export_claims_csv` | 出力 | 結果の `gpx_path` + 出力先の絶対パス → gpx の隣の出版状態から、値ごとに**出版状態の列付き**の CSV (下記「出版状態」) |
| `list_refinement_backends` | 計器 (可用性) | (引数なし) → 各精密化エンジンの `available` と解決パス。`backend` を渡す**前に**呼ぶ |

閉ループ丸ごと (agentic_analyze) は MCP に**無い**。回すのはあなた。

## 精密化成果物 (.gpx) は**既定で全部保存される** (2026-08-20 規定)

**何もしなくても保存される。** `auto_rietveld` / `refine_with_revisions` を呼ぶたびに、
その精密化の `.gpx` が 1 つ残る (改訂を 5 回回せば 5 つ)。

- **どこに**: 既定は**観測データ隣接** `<data_dir>/tsumugin_gpx/run-<日時>/`。
  `gpx_dir="..."` で**根**を指定できる (環境変数 `TSUMUGIN_GPX_DIR` より強い)。
  ⚠ 単発ツールは**呼び出しごとに独立した `run-<日時>/`** を作る (同じ `gpx_dir` を渡し続けると
  改訂の履歴が同じ根の下に時刻順で並ぶ)。1 つの run ディレクトリにまとまるのは
  系列解析 (`sequential_rietveld` / `anchored_sequential`) と、探索 (`search`) / 収束確認
  (`multistart`) を渡した 1 回の呼び出しである — 全候補 (`candidate_<名前>.gpx`) と全開始点
  (`f<開始点番号 4 桁>_multistart.gpx`, 例 `f0000_multistart.gpx`) が並び、`gpx_dir` /
  `save_gpx` はそれら全部に効く。各成果物のパスは `search.candidates[].gpx_path` /
  `convergence.multistart.starts[].gpx_path` (負けた候補・別ベイスンへ落ちた開始点を開くとき)。
- **どこを見る**: 返り値の **`gpx_path`** (TOPAS は `project_path`)。run ディレクトリの
  `manifest.jsonl` が「役割・相・Rwp」の索引 (1 行 1 成果物)。
- **頼んだ場所に置かれなかったとき**: 置き場所 (`gpx_dir` / データ隣接) に書けないと
  (読み取り専用の共有ディスク等) 成果物は**一時領域へ退避**され、`auto_rietveld` /
  `refine_with_revisions` の返り値 **`warnings`** に `成果物の保存先: <理由>` の行が出る
  (退避が無ければ空リスト)。探索 (`search`) / 収束確認 (`multistart`) でも同じ行が最上位の
  `warnings` に出る (元は `search.warnings` / `convergence.warnings` にあり、候補・開始点の
  成果物すべてが同じ一時 run ディレクトリにある。全候補が失敗した error でも出る)。
  **この行があったら `gpx_path` (TOPAS は `project_path`) は %TEMP% の中**であり、
  OS の掃除で消えうる — 報告には「指定した場所」ではなく「一時領域へ退避した」と理由ごと書き、
  残すべき成果物は書ける場所へ移す (または書ける `gpx_dir` を渡して回し直す)。
  行が無ければ成果物は頼んだ場所にある。
- **何に使う**: **MEM 系ツール (`mem_density` / `mem_rietveld_iterate`) の入力はこれ**。
  以前は ② から精密化済み gpx を作る経路が無く、`mem-model-fix` skill は呼び出せなかった。
- **止めたいとき**: `save_gpx=false`。⚠ **既定で止めない** — 保存しなかった精密化は
  検算できない (段の無言 no-op も、後からの再プロットも、MEM も、fit そのものを要求する)。

**報告するときは `gpx_path` を添える** — 数字だけ渡されても人間は確認できない。

## 出版状態 — **報告に載せる値は `publishable_values` から取る** (fit-then-judge 1A)

`auto_rietveld` (単発・`search`・`multistart`) と `refine_with_revisions` の返り値には、値ごとの
出版状態が付く。**Rwp では見えない誤り** (欠落相・化学的にあり得ない構造・初期値で割れた値) を
出版前に止めるための型で、フィット自体は変わらない。

| キー | 中身 |
|---|---|
| `publishable_values` | **出版してよい値だけ** `{キー: {value, esd, unit, scope, determinacy}}`。⚠ `scope` が `relative_within_sample` の値 (内部標準の宣言が無い格子) は**同じ試料・同じ測定の中の比・差にだけ**有効 — 絶対値として報告しない。キーは `cell:<相>.a`・`coord:<相>.<原子>.x`・`uiso:<相>.<原子>`・`occupancy:…`・`weight_fraction:<相>.wt`・`microstructure:…`・`profile:hist0.U` |
| `claims` | 全値の状態。`determinacy` (`exact`/`determined`/`locally_stable`/`esd_only`/`undetermined_esd`/`initial_value_dependent`/`unconverged`)・`provenance` (`refined`/`symmetry`/`input`/`pruned`/`clamped` (上下限に達して境界値で止まった)。**空 `[]` は出自不明** — TOPAS 経路など、最終の共分散が無い)・`checks` (検査ごとに `pass`/`fail`/`unevaluated`)・`gate` (止めている判断要求)・`witnesses` (根拠)・`publishable` |
| `judgment_requests` | 決まらなかったこと・検査できなかったこと。`blocking`・`blocks` (止めた値)・`trigger`・`evidence`・`default` (既定ポリシー D の回答 = 常に `hold`) |
| `claims_sidecar` | 精密化済み gpx の隣に書いた `<名前>.claims.json` (gpx の内容ハッシュ付き)。書かなかったときは `claims_sidecar_reason` に理由 |

**報告の書き方**:
- 値は **`publishable_values` に載っているものだけ**を数値として書く。
- 載っていない値は、`claims[キー]` の `determinacy`・`gate`・`checks` を添えて**「決まっていない /
  検査できなかった」**として書く (例: 「O1 の座標は初期値で割れた — `initial_value_dependent`」
  「相集合の完全性を検査できなかった — `phase_set_completeness: unevaluated`」)。
- `judgment_requests` を報告に並べる (`blocking: true` を先に)。**あなたが閉じてはならない** —
  止めが外れるのはデータが決めたとき (要求がそもそも出ない) だけで、人が回答する経路はまだ無い。
- 表で渡すときは **`export_claims_csv(gpx_path, path)`** を使う (`gpx_path` は返り値のそれをそのまま、
  `path` は絶対パス。既存ファイルは上書きしない)。出版状態は gpx の隣の sidecar (gpx の中身のハッシュで
  照合) から読むので、`save_gpx=false` で回した結果や上書きされた gpx からは作れない (error が返る)。全行が状態の列を持つので、出版不可の値が
  素の数値として紛れ込まない。
- ⛔ `refined_cells`・`atom_coords`・`cell_esd` などの**平文のフィールドは互換のために残っているだけ**で、
  そこから数値を拾って報告・出版してはならない (状態が落ちる)。
- **占有率・Uiso を原子ごとに見る**とき (解放が効いたか・発散していないか・系列へ渡す値の確認) は
  `atom_occupancy` / `atom_uiso` と `atom_occupancy_esd` / `atom_uiso_esd` (`{相: {原子ラベル: 値}}`) を読む。
  `validity.checks` の文字列から逆算しない。**esd が `null` の値は精密化で決まっていない** (解放していない・
  段が取り消された) — 出発値のことがあるので精密化値として扱わない。**esd が正でも、上下限で止まった値**
  (占有率 0 / 1.0 など) は精密化結果ではない。GSAS は `claims` の `provenance` の `clamped`
  (= `clamped_parameters`) で分かる。**TOPAS はどちらも埋まらない** — 値が境界と一致していないかを自分で見て、
  段の `note` の `LIMIT_MIN_…` / `LIMIT_MAX_…` を確かめる。TOPAS で受理された段が 1 つも無いと 4 つとも空になる。
  占有率と Uiso は相関するので必ず対で見る。
  異方性の原子は `atom_uiso` にキーが無い。報告に載せる値は上のとおり `publishable_values` から取る。
- `determined` は**収束確認 (`multistart`) を回したときだけ**付く (全開始点が kσ 以内で一致した値)。
  `locally_stable` は**初期値プローブ (`initial_value_probe`) を回したときだけ**付く (最終状態から ±δ の
  2 開始点で戻った値。「近くからは戻る」であって大域的に決まったとは言わない — `determined` より弱い)。
  どちらも回していなければ、対称性で決まる値 (`exact`) を除き最良でも `esd_only` — それ自体は出版を止めない。
- 結晶化学の検査 (短すぎる結合・結合原子価和・電荷中性) は pymatgen が要る。無い・構造を組めない
  ときは `unevaluated` で、構造の値 (座標・Uiso・占有率) は出版されない — 黙って通す経路は無い。
- `claims` が `null` のときは出版状態を作れなかった (理由は `warnings`)。`publishable_values` は空で、
  出版できる値は無い。

## どの精密化エンジンで回すか (`backend`)

既定は **`"gsasii"`** (GSAS-II)。M12 から **`"topas"`** (Bruker TOPAS) も選べる。

**手順**: `list_refinement_backends` → 目的のエンジンの `available` が `true` であることを確認 →
`auto_rietveld(..., backend="topas")`。返り値の `backend` キーで**実際にどちらで回ったか**を検算する。
`backend` を取るのは `auto_rietveld` / `refine_with_revisions` / **`discriminate`** の 3 つ。
operando 経路 (`sequential_rietveld` / `anchored_sequential` / `repair_frames`) は **`instrument`
spec の `backend` キー**で選ぶ (`insitu` skill の「どのエンジンで系列を回すか」)。

**TOPAS を選ぶのはこういうとき**:

- GSAS-II で異方的な線幅・微細構造が乗り切らず、TOPAS 固有のモデルが要る。
- **バックエンド間の独立確認を取りたい** — 同じデータと同じ構造から 2 つの独立実装が同じ格子・
  同じ相分率に落ちれば、大域最適の強い傍証になる (`multistart` の初期値摂動より強い。実装の
  バグまで含めて独立だから)。**食い違ったらどちらかが間違っている**ので、Rwp が低い方を
  黙って採らずに原因を追うこと。

**してはならないこと**:

- ⛔ **仮説やフレームを跨いで `backend` を切り替える**。Rwp/BIC の比較が成り立たなくなる。
  比較するなら全部を同じエンジンで回し直す。

**判別 (`discriminate`) を TOPAS で回すとき**: 固溶体 vs 二相の判別は Δevidence (BIC 差) の
比較なので、**区間の中でエンジンを混ぜてはならない**。使いどころは「GSAS で出た判定が
エンジン依存でないことを確かめる」— 区間全体を `backend="topas"` でもう一度通し、`verdict` が
一致するかを見る。**食い違ったらどちらかが間違っている**ので、Δevidence が大きい方を黙って
採らずに原因を追うこと。各相の `structure_ref` (実 CIF) は両エンジンとも同じものを読む
(TOPAS 側も実構造で判別する。簡約モデルでの代替はしない)。
- ⛔ `available` を確認せずに `backend` を渡す。未導入なら `{"error","error_type"}` が返る。
- ⛔ 綴りを推測して渡す。未知の名前は**既定へ落とさずエラーになる** (意図と違うエンジンで
  回った結果に気づけなくなるのを防ぐため)。

**TOPAS 経路の制約** (知らないと詰まる):

- **`search` (レシピ探索) と `multistart` (収束確認) は TOPAS では回らない** (意図した制限)。
  `backend: "topas"` と併用すると `error_type: "UnsupportedBackendCombination"` が返る — 探索・
  収束確認は候補ごとに GSAS-II 駆動の runner を組むので、黙って通すと**頼んだのと違うエンジンで
  回った結果**になるため。したがって TOPAS の値に `determined` は付かない。収束を確かめたいときは
  **同じ spec を `backend: "gsasii"` + `multistart` で回し、TOPAS の単発と同じ解に落ちるかを見る**
  (エンジン間の一致は初期値摂動より強い傍証、下記「TOPAS を選ぶのはこういうとき」)。
- **異方性の `size_strain` (`"uniaxial"` / `"generalized"`) は TOPAS では回らない** (意図した制限)。
  TOPAS 版は等方の `CS_L`/`Strain_L` だけで、異方型を指定した段は精密化の前に
  `error_type: "UnsupportedStageFlagError"` で止まる。異方的な線幅が要るなら GSAS 経路で回す。
- **TOPAS の既定の段列** (2026-12-22 から): 低角 (d ≥ 1.34 Å) だけで scale+背景 → 幅 → 格子+ゼロ点
  → ピーク形状 → 重い原子の座標 (X 線だけの解析) → 全原子の座標 → (宣言があれば占有率) → 全原子共有の ADP → 原子別 ADP、`full_range` 段で全域へ
  広げ、最後に X 線の U,V を戻す。続けて最終検査 (`F1`/`F2` の行) が走る。
  - **`full_range` 段で Rwp が上がるのは正常** (合わせるデータが増えた)。`note` に「フィット範囲を変更」と
    出る。その前後の Rwp を比べない
  - **`size_strain` は既定では出ない**。TCHZ の x·tanθ・y/cosθ と歪み・サイズは同じ式なので、装置
    分解能を測っていない解析では値が決まらない。⚠ **それより前の TOPAS 結果の結晶子サイズ・微小歪みは
    引用しない**。必要なら下の `instrument_profile` を与えて回し直す
  - **`final_checks` を読む** (返り値。`false` で省ける・GSAS に渡すとエラー):
    `pawley.gap` = 構造モデルを直せば縮みうる Rwp、`pawley.rwp` = 形状・背景・雑音で決まる残り。
    **gap が小さい (目安 0.3 ポイント) のに Rwp が高いなら、原子を動かしても無駄** — 背景・ピーク
    形状・欠けた相を疑う。gap が大きいなら構造側 (選択配向・占有率・欠けた原子・空間群) を疑う。
    `occupancy_adp_correlations` に載った占有率は、ADP を妥当な値で固定した解析と比べてから使う。
    `false_minimum.adopted=true` は途中の解が偽の極小だったことを意味する (採用済み・対処不要)
  - 自分で段を書くとき: `{"uiso": "shared"}` (全原子で 1 つの ADP)・
    `{"profile": {"0": ["W"], "1": ["U","V","W"]}}` (ヒストグラム別)・`{"restrict_d_min": 1.34}`
    (**その段だけ** d がこれより長い反射に絞る。書かない段は全域)・`{"coords": "heavy"}`
    (原子番号が相の最大の半分以上の原子の座標だけ。**後に必ず `{"coords": true}` の段を置く**)。
    4 つとも TOPAS 専用。元素を 1 つずつ解くなら両エンジンで `{"coords": 0}` (最も重い元素)、
    `{"coords": 1}` … — **番号は 0 から**
    **最後の段まで `restrict_d_min` を付けたままにしない** — 全域で受理された段が無い解析は失敗
    (Rwp = null) として返る
- **`instrument_profile` (標準試料で測った装置分解能) が使える** (2026-12-22 から; CW のみ)。与えると
  TCHZ を全段固定し、既定の段列が `size_strain` を出す = **サイズ/歪みを引用できる唯一の経路**。
  作り方: 標準試料を `auto_rietveld(backend="topas")` で回し、結果の `hist_profile[i]` から
  `U,V,W,X,Y,Zero,Simple_Axial_Model` を抜いて `{"instrument_profile": {"values": {…}}}` に入れる
  (GSAS の `calibrate_instrument` の値も使えるが、`SH/L` は TOPAS の軸発散と別の量なので写らず、
  軸発散は解き直す)。結果の警告に「感度の外」「下限」と出たサイズ/歪みは「見えない」とだけ書く。
- **実験室 X 線の偏光因子は装置ファイルの `Polariz.` から組む** (2026-12-02)。`Polariz.:0.5`
  (モノクロメータ無し・Kβ フィルタのみ) → `LP_Factor(0)`、グラファイトモノクロメータ相当
  (≈0.555) → 26.4°、`Polariz.:1` → Lorentz のみ。GSAS-II と同じ式になる。`Polariz.` が無い
  装置ファイルは `TopasInputError` で止まる (GSAS-II もそのファイルでは精密化できない)。
  ⚠ **それ以前の TOPAS 結果は装置に関係なく `LP_Factor(26.4)` で精密化していた** —
  フィルタのみの装置で回した古い TOPAS 結果は回し直す (占有率・Uiso が強度の 2θ 依存を吸収する)。
- **相集合の完全性 (`phase_set_completeness`) は単一 CW ヒストグラムなら TOPAS でも評価される**
  (2026-12-02)。採用状態を `iters 0` で評価し直して残差・反射位置・幅を取り、その Rwp が報告値と
  相対 1% 以内で一致したときだけ使う (外れれば `validity.warnings` に「相集合の完全性の証人」の理由が出て
  未評価のまま)。それ以前の TOPAS 結果は常に未評価だった。joint・TOF は従来どおり未評価。
  ⚠ **それでも TOPAS の `publishable_values` は現状まだ空**である — TOPAS 経路は最終の共分散と
  変数の対応を結果に載せないので、全値の `provenance` が空 (出自不明) で出版条件を満たさない。
  TOPAS の値を報告するときは `claims` の `checks` (相集合の完全性・結晶化学) を添え、
  「出自を検査できない経路の値」として書く。系列 (`sequential_rietveld` 等を TOPAS で回す) では
  各フレームで評価し直しの tc.exe が 1 回増え、残差 S/N による新相トリガが TOPAS でも働く。

- `.gpx` が存在しないので **MEM 系ツール (`mem_density` 等) は使えない**。結果の `gpx_path` は
  空文字になり、成果物は **`project_path`** (INP/.out/results.txt を入れたディレクトリ) に出る。
  **保存の既定・引数は GSAS と同じ** — `gpx_dir` / `save_gpx` がそのまま効き、既定で
  `<data_dir>/tsumugin_gpx/run-<日時>/<データ名>/` に残って `manifest.jsonl` にも
  `backend: "topas"` の行が入る (2026-08-20 規定)。**見るキーだけが `gpx_path` → `project_path`
  に変わる**ので、報告や引き継ぎで取り違えないこと。
- **精密化後の構造・装置プロファイル・計算パターンは結果のキーで受け取る** (#294。`.out` を
  自分で読んだり `iters 0` で再評価したりしない):
  - **構造を CIF で渡す・報告する**とき → **`exported_cifs[相]`** (成果物の中の `refined_<相>.cif`。
    結果に載せた格子・座標・占有率・Uiso そのもの)。保存しない解析 (`save_gpx: false`) では空
  - **標準試料で決めた装置プロファイルを次へ渡す**とき → **`hist_profile[i]`** の `U,V,W,X,Y`
    (**GSAS の語彙と単位** — TOPAS の x/y は換算時に X/Y へ入れ替え済み)・`Zero`・
    `Simple_Axial_Model` (軸発散のフィラメント長 [mm]。GSAS の `SH/L` とは別の量 — SH/L へ写さない)。
    多相で相ごとの値が違うと `hist_profile` に U..Y は無く、**`phase_profile[相]["h<i>"]`** にある
  - **fit の図 (観測・計算・差・相ごとの分解) を作る**とき → **`fit_pattern_paths[i]`** (タブ区切り、
    見出し `#x yobs ycalc ydiff weight ycalc_nonphase ycalc[相]…`。`ycalc_nonphase` = 背景など相以外)
- **相の指定 (`phases[]`) は GSAS と同じ意味で効く**: `refine_cell` (副相の格子固定) /
  `frozen_coord_labels` / `free_uiso_labels` / `frozen_uiso_labels` (少数相の ADP 凍結) /
  `mixed_occupancy_groups` / `free_occupancy_labels` / `occupancy_equiv_groups` /
  `occupancy_sum_groups` (親 = Σ子。親を共有する複数の組も可 — 下記) / `position_equiv_groups`。
  凍結できたかの確かめ方:
  全相の Uiso を凍結した uiso 段は GSAS と同じく `note` に **`uiso_frozen_all`** が付く。一部の
  相・原子だけなら、凍結した原子は結果の `atom_uiso_esd` が **`null`** になる (`atom_uiso` には
  固定した値がそのまま出る。GSAS も同じ)。⚠ 段が取り消されても全原子が `null` になるので、uiso 段が
  受理され、**解放したつもりの原子には esd が付いている**ことも合わせて見る。格子を固定した相の `cell_esd` は **`null` × 6** になる
  (0 ではない — 「精密化して 0 に決まった」とは読まない)。
  ⚠ **2026-10-09 より前の TOPAS 経路はこれらを黙って無視していた** (`occupancy_sum_groups` は
  「親 = Σ子」でなく「和 = 1」で張っていた)。凍結・拘束を指定した**古い TOPAS 結果は回し直す**
  — 指定したつもりの凍結が効いていない。
  - TOPAS は意味を決められない指定を**精密化の段を回す前に** `error_type: "InvalidPhaseSpecError"`
    で止める: 相に無い原子ラベル / 1 変数に束ねた組 (混合占有の beq・座標の結束) の一部だけを
    凍結 / サイト対称の違う原子の座標の結束 / `format_hint` が CIF 以外 / GSAS 経路だけの
    `uiso_equiv_groups` (Uiso の等値の組)・`fix_polar_origin` (極性方向の原点固定)。エラー文が指定を
    名指しするので**直して回し直す** (相に無いラベル等の**ラベルの誤りは GSAS でも同じく
    精密化の前に止まる** (手順 1) — エンジンを替えても直らない)。
    **TOPAS では張れない形は GSAS で回す** (同じエラーで止まる): 3 原子以上の混合占有 (x と 1-x の
    2 原子形だけ) / 1 原子が 2 つの占有率拘束に入る形のうち、同じ原子が 2 つの組の子になる・
    ある組の子が別の組の親になる (入れ子)・混合占有や等値の組と重なる形 (INP は原子ごとに占有率を
    1 つの式で書く。GSAS は全拘束を同時に満たす。1 つの拘束にまとめると別のモデルになる)。
    **和の組の親を複数の組で共有する形は TOPAS でも張れる** — H/D ミキシング (親水 O に共位置の
    D/H 対を 2 組置き、各対を親水 O の和の組にする) の
    `"occupancy_sum_groups": [["Ow","DOw1","HOw1"],["Ow","DOw2","HOw2"]]` は GSAS と同じ自由度
    (5 原子 − 2 拘束 = 3) で両方の和を満たすので、**GSAS へ回さなくてよい**。各対は
    `"position_equiv_groups": [["DOw1","HOw1"],["DOw2","HOw2"]]` で共位置に結束する (結束しないと
    座標段で D と H が別々に動き、共位置の H/D 対でなくなる)。D/H の原子は CIF に置いてから渡す
    (足すのは構造の編集なので `edit_cif` の `add` — ユーザー承認を挟む)。
    入力ファイルから INP を組めないとき (装置ファイルに波長が無い・CIF に空間群や原子ループが
    無い等) は `error_type: "TopasInputError"` — エラー文が原因を名指すので入力を直す。
  - 相の `temperature` は**どちらのエンジンも読まない**。ヒストグラム間の温度差は
    `histograms[].temperature` に入れる。
- **ヒストグラムの指定 (`histograms[]`) のうち TOPAS が読まないものは精密化の前に
  `error_type: "TopasInputError"` で止まる** (エラー文がヒストグラムの索引と欄を名指す。該当する欄は
  1 度に全部並ぶ): `absorption` (吸収の**初期値** — 0 以外。TOPAS の `absorption` 段は µR=0.5 から
  始める) / `profile_bounds`
  (装置パラメータの物理拘束) / `bank` (2 以降 — TOPAS はバンクを選べない。省略・1 は通る) /
  `absorber_layers` (operando セルの吸収層)。これらが要る解析は **GSAS で回す** (`bank` は
  そのバンクだけのファイルにして渡してもよい)。**複数バンクのファイル** (BANK が 2 本以上の FXYE・
  同じキーが繰り返す `.instprm`) も `TopasInputError` で止まる — TOPAS の読み手は FXYE の全バンクを
  1 本に連結し、`.instprm` は最後のバンクの値で上書きするので、`bank` を省いても 1 にしても
  GSAS と同じデータにならない。⚠ **2026-10-27 より前の TOPAS 経路はこの 4 欄
  (`absorber_layers` 以外) を黙って捨てて完走していた** — 装置分解能を固定したつもりの古い TOPAS
  結果は U,V,W が解放されていた・2 番目のバンクを頼んだ結果は先頭のバンクを解いていたので、
  **回し直す**。同じ意味で効くのは `two_theta_limits` / `excluded_regions` / `weight` /
  `temperature` / `data_format` と装置ファイル。
- **固定値として与える量 (TOPAS 専用, #249)** — operando 系列で「セル・装置に由来する量は系列で共通、
  試料の量だけフレームごとに動かす」ための入力。**GSAS 経路は精密化の前に拒否する**
  (`UnsupportedHistogramSpecError` / `InvalidPhaseSpecError` — GSAS で要るなら除外窓・段の解放で代える)。
  - `histograms[]` の `background_peaks`: `[{"position": °2θ, "fwhm": °2θ, "area": 積分強度,
    "lorentzian_fraction": 0-1}]` — 窓材など**位置・幅・強度がフレームに依らない**ピーク。観測パターンの
    空間に足す固定の擬 Voigt で、**精密化変数を増やさない** (LP 因子・スケール・Kα2 を受けない —
    二重線に見えるなら 2 本で与える)。除外窓と違いその 2θ を捨てずに済む。CW のみ
  - `histograms[]` の `fixed_zero_deg`: ゼロ点 [°2θ] をこの値で固定 (`displacement` 段も解放しない)。CW のみ
  - `phases[]` の `fixed_preferred_orientation`: 選択配向の球面調和係数を固定 (`preferred_orientation` 段も
    その相は解放しない)。`{"order": 4, "coefficients": {"y20": …, …}}` を**手で組まない** —
    下の結果の `preferred_orientation` をそのまま渡す (項の組は空間群で決まる)
  - `phases[]` の `fixed_crystallite_size_nm`: 結晶子サイズ [nm] を固定。`size_strain` 段はその相の
    **microstrain だけ**を解放する (size と microstrain が縮退する系の切り分け)。CW のみ
  - 値の取り方: 代表フレームを `auto_rietveld(backend="topas")` で `displacement` /
    `preferred_orientation` / `size_strain` の段込みで回し、結果の **`hist_profile[i].Zero`**・
    **`preferred_orientation[相]["h<i>"]`**・**`crystallite_size_nm[相]["h<i>"]`** を読む
    (TOPAS 経路だけが埋める。GSAS の size は `hap_size` [µm] で単位が違う)。系列への渡し方は `insitu` skill
- 段階フラグは**全て翻訳できる**が、条件が合わない指定は**明示的に失敗して revert される**
  (黙って無視されない)。段の `note` に `UnsupportedStageFlagError` が出る。
  - `hydrostatic_strain` は **joint (複数ヒストグラム) 専用**。単一ヒストグラムでは格子
    そのものと縮退するので失敗する。**ヒストグラムごとに測定温度が違うとき**
    (`histograms[].temperature` を入れたとき) は既定レシピが自動で 1 段入れる — 格子は
    共有したまま xdd ごとの実効セルを許す量なので、温度差があるのに入れないと**両方の
    ヒストグラムが同じくらい悪くなる**。**張った ε は結果の `cell_strain`**
    (相名 → `"<軸>_h<索引>"` → 値) に出る — `refined_cells` は構造としての 1 本のセルなので
    そこからは読めない。ε が箱 (±2%) に張り付いていたら物理的に怪しい (温度差 285 K でも
    0.3% 程度) ので、段が「効いた」ことと合わせて必ず値を見ること。
  - `absorption` は**反射光学系 (Bragg-Brentano) では失敗する** — 円筒吸収の式を平板試料に
    当てないため。透過/Debye-Scherrer で使うこと。
  - `size_strain` は**その相・ヒストグラムの TCHZ を同時に凍結する** (両方を解くと値が決まらない)。
    `instrument_profile` 無しで段を足すと、固定されるのは**測った装置分解能でなくその時点の合わせ込み**
    なので、値は引用できない (警告が出る)。
  - `size_strain` は **TOF ヒストグラムには張らない** (角度分散のモデルなので TOF には
    対応物が無い)。混在 joint では非 TOF にだけ張り、全 TOF なら失敗する。TOF の粒径/
    微小歪みは `tof_profile` (幅の d/d² 項) が担う。
- **`phase_fraction_sum` は未対応** — GSAS には要るが **TOPAS には概念が無い**。相ごとの
  `scale` が相分率そのもので、`MVW` が重量分率を正規化して返すため和=1 の拘束が存在しない。
  相分率を動かしたいなら `scale` を解放する (既定レシピは S0 で解放済み)。指定すると
  段が明示的に失敗する。
- **`zero_offset` は未対応** — ゼロ点だけを解放する GSAS 経路のフラグ (汎用テンプレートの
  部品として追加)。TOPAS では未翻訳で、指定すると段が明示的に失敗する。TOPAS の
  `profile_lorentzian` は x,y だけでゼロ点を含まない (GSAS の `profile_lorentzian: true` は
  X,Y,Zero) ことにも注意。**`profile_lorentzian` のキー列** (例 `["X","Y"]`) も TOPAS では
  未対応で、true/false のみ。キー列を渡すと**精密化の前に呼び出し全体が拒否され** error dict が
  返る (段が失敗する `zero_offset` とは現れ方が違う)。
- **`cell_phases` は未対応**・**`preferred_orientation_phases` は未対応**・**`occupancy_phases` は未対応** — 格子/選択配向/占有率を解放する相を
  絞る GSAS 経路のフラグ (テンプレートの部品)。TOPAS では未翻訳で、指定すると段が明示的に失敗する。
- `preferred_orientation` (球面調和) と `absorption` は**既定レシピに入っていない** opt-in 段。
  残差にまだ系統的なピーク強度ズレが残るときだけ `stages` に足す。
  **TOPAS の球面調和は 8 次まで** (#292: tc.exe は 10 次以上で異常終了する — 立方晶に限らない)。
  10 以上を渡すと精密化の前に呼び出し全体が `UnsupportedStageFlagError` の error dict で返る。
- **失敗で revert した段は `validity.warnings` と結果の `failed_stages` に出る** (両エンジン。GSAS の
  計算の失敗・`gate:*`、tc.exe の異常終了、有限でない Rwp。`段 '…' は失敗 (error) したため revert しました`)。
  「試して悪化した」段 (`worse`) は含まない。出たらその段の解放は結果に入っていない — 「効かなかった」と
  読まない。例外の型 (`TopasRunError` 等) は文の末尾にある。
- **`validity.checks` の `TCHZ ガウス幅² ≥ 0`** (#291): TOPAS の TCHZ は幅を `Sqrt(Abs(…))` で
  計算するので、幅² が負の U,V,W でも当てはまってしまう。`profile` 段は w に「測定範囲で幅² ≥ 0」
  の下限を張る。装置ファイルの種が負なら精密化の前に直し、`validity.warnings` に
  `種付けした TCHZ のガウス幅² が … で負です` と出る (装置ファイルを確かめる)。検査が落ちるのは
  **w を固定したまま u/v を動かした段** (`profile: ["U"]` 等) — w も解放する。⛔ 落ちた結果を
  標準試料からの装置プロファイル決定 (#170) に使わない。
- **段は直前に受理した段の精密化値から始まる** (GSAS 経路で gpx が値を持ち越すのと同じ)。
  ⚠ **2026-10-09 (#218) より前の TOPAS 結果は毎段 CIF の出発値から解き直していた**ので、
  同じ入力でも Rwp が違う (T4 既定 67.6% → 33.0%)。**古い manifest の TOPAS 値と新しい値を
  直接比べない**。
- **CIF に対称操作ループが無いとき**は TOPAS の `Sg/` から補完する (初回だけ tc.exe を余分に
  1 回起動する)。補完できないと **`error_type: "TopasSymmetryError"`** で止まる — CIF に
  `_symmetry_equiv_pos_as_xyz` (または `_space_group_symop_operation_xyz`) のループを足すか、
  空間群記号が正しいかを確かめる。⛔ 対称操作の無いまま回す手段を探さない (座標が凍結され、
  特殊位置の多重度も壊れて単位胞に存在しない原子が増える)。
- **`seed_profile`** (TOPAS 専用の引数): TOPAS は装置ファイルのプロファイル (Caglioti U,V,W)
  を自分では読まないので、tsumugin が TCHZ の初期値へ換算して渡す (**種付け**)。
  **既定 (省略/null) は種付けあり** (#221)。**放射光では桁で効く** (実測 T4: 32.74 → 20.13%)。
  CW 中性子・ラボ X 線ではほぼ変わらない (garnet 5.557 → 5.557% / T1 10.454 → 10.452%)。
  通常は**指定しない**。装置ファイルの U,V,W が明らかにおかしい (別装置のものを流用した等) と
  きだけ `seed_profile: false` で汎用初期値から始める。
  `backend="gsasii"` に `true`/`false` を渡すとエラーになる (GSAS は常に装置ファイルの値から
  始めるので選べない) — GSAS では指定しない。
  ⚠ **`specs` ハンドルには載らない**。`false` を明示して得た結果へ `refine_with_revisions` で
  改訂を回すときは**そちらにも同じ値を渡すこと** — 渡し忘れると既定 (種付けあり) のフィットに
  なり、Rwp の変化が改訂の効果に見えてしまう。
- **TOPAS は既定で 1 スレッドで走る** (`list_refinement_backends` の `topas.threads`)。
  tc.exe はスレッド数で結果が変わる — 同一入力の T4 が 43.49 / 67.62 / 29.29% に散らばった
  実測 (2026-08) があり、**Rwp が実行ごとに変わると段の受理判定も BIC 比較も意味を失う**ため再現性を
  取っている。環境変数 `TSUMUGIN_TOPAS_THREADS` で増やせるが、それは**再現性を捨てる選択**
  である (③ からは設定できない — ユーザー環境の話)。
- **背景項数を変えたら段列と validity を見る**: 11BM (放射光) は 6 項では背景を表せず、
  T4 の総合は 6 項 32.9% / 20 項 21.3% / 24 項 21.1% (#218 後の実測)。ただし 6 項・20 項では
  CaF2 の Uiso<0 で **validity が落ち**、24 項では通る — **Rwp が下がったことだけで項数を
  決めない**。`background_coeffs` を変えたら**段列の `reverted` と `validity` を必ず見る**
  (総合 Rwp だけを見ていると、どの段が効いた/落ちたのかが分からない)。
- **段の note `bound_refit=N` / `bound_hits=N` (GSAS)**: N 個の変数が上下限 (格子・変位・サイズ/歪みの箱、
  占有率 0–1、`profile_bounds`) の外へ出たので、境界値で凍結して残りを精密化し直した。段の Rwp と格子は
  どちらも**境界値で止めた後**の状態の値で、保存 gpx と一致する。境界値は「データが決めた値」では
  ないので、精密化結果として報告せず、箱かモデルのどちらが違うかを先に確かめる。
  validity の警告「変数が上下限に達して凍結された後、残りの N 段がすべて revert された」が出たら、
  その後の段のパラメータは**出発値のまま** (Rwp には現れない)。止まった変数は出力の `clamped_parameters` にある。占有率などを結果として報告しない。
- **段の note `lm_retry=N` (GSAS)**: 1 回目の精密化が失敗し、初期 λ を上げた再試行で通った。失敗の理由は台帳
  `m7_stage_lm_retry` にある。
- **段の note `cell_held=<相>` (GSAS)**: その相の格子が発散して段が失敗したので、**その相の格子だけ**止めて
  同じ段をやり直した (#190)。他の相の格子・プロファイル・座標は通常どおり精密化されている。止めた相は
  `cell_esd` が `null` で、`validity.warnings` に「格子は段 … で発散したため固定したまま」と出る —
  **その相の格子を結果として報告しない**。まずその相が本当にあるか (相分率・残差) を疑い、あるなら出発格子を
  見直す。`stability.bound_cell` を狭めても発散は止まらない (箱は精密化の後に丸めるだけ)。
  `cell_hold_reverted` は、どの相を止めても通らず段ごと捨てたという意味。
  止めたまま終わった相は結果の `held_cells` に並ぶ。系列の新相追加 (`sequential_rietveld`) は、候補の相が
  ここに入る試行を受理しない — 余分な相を足しても、他の相が解けた分だけ Rwp は良くなるため。
  **手で相を足して比べるときも同じ**: 足した相が `held_cells` にあれば、Rwp の改善をその相の証拠にしない。
- **段の note `size_pinned=N` / `revert_reason: "gate:size_clamp"` (GSAS)**: GSAS は Size を
  `[0.001, 10]` µm へ Rwp を計算した**後で**黙って丸める。engine は丸められた Size を置き直し
  (1/Size が 0 を跨いだ = 分解能に埋もれた大結晶 → 10 µm) て凍結し、同じ段を回し直す。
  `size_pinned` は「その相・ヒストグラムのサイズ広がりはデータから決まらなかった」という意味で、
  **その Size を結晶子サイズとして報告しない**。`gate:size_clamp` は置き直しても丸めが残った段
  (段ごと revert)。validity の警告 `…Mustrain;i=… <0` は試料の Lorentzian 幅が負という意味で、
  装置プロファイルが広すぎるか Size と縮退している (revert はしない; 微小歪みとして報告しない)。

## joint (複数ヒストグラム) を読むとき

`final_rwp` は**全ヒストグラム込みの総合値**で、内訳は結果の **`histogram_rwp`** (入力の
`histograms` と同じ索引順) にある。

- **総合値だけを見ない**。放射源ごとに当てはまりが大きく違うのが普通で、総合値が下がっていても
  片方が悪化していることがある。次に何を触るかは内訳を見ないと決められない。
- 内訳が大きく偏っているとき (例: X 線 8% に対し中性子 14%) は、悪い方の**装置モデル**を疑う。
  相分率や座標をいじる前に、その放射源の波長・ゼロ点・ピーク幅・光学系補正を確認する。
- `histogram_rwp` が**空**なら内訳が取れていない (バックエンドが出していない)。総合値だけで
  判断せざるを得ないことを明示して報告する。

## 手順

0. **前処理を測って決める** (`propose_data_preprocessing`, 下記「精密化する前に」)。
   手で決めた背景項数/データリミットは次のデータで壊れる。
1. **入力を組み立てる** (AGENT_PLAYBOOK §1): データ/装置ファイルから `Radiation`・`Geometry`・
   `data_format` を判定し `HistogramSpec`/`PhaseSpec` の JSON を作る。CIF が無い相は
   `identify_phases` (元素一覧 → 単相ランキング) で候補構造を得る。
   - **装置ファイル (`instrument_path`) が無い / 正しいか分からないときは `instrument` skill**。
     `create_instrument_params` で作り (観測データ・プリセット・波長のいずれからでも)、
     **`inspect_instrument_params` で精密化前に検査する** — 放射源の取り違えと Kα2 の不整合は
     Rwp を見ても原因に辿り着けない類の誤りで、後段の全段階を壊す。
   - **多相なら少数相の ADP を凍結する** (#189/#211)。`PhaseSpec` の `free_uiso_labels` は
     **書かない (null) = 全原子解放 / `[]` = その相を丸ごと凍結 / 列挙 = その原子だけ**の 3 値で、
     一部だけ凍結するなら `frozen_uiso_labels`。少数相の Uiso を自由にすると発散して
     **散乱しないのに重量分率だけ大きい「幽霊相」**になる (#209)。⚠ `[]` と null は別の意味。
     凍結できたかは `stages[]` の uiso 段の `note` に **`uiso_frozen_all`** が出るかで確かめる。
     **`noop` だけで `uiso_frozen_all` が無い段は凍結ではなく無言失敗の疑い** (段が何も
     精密化できていない) — 両者は rwp/n_params がビット同一なのでここでしか区別できない。
   - **spec の JSON は「書かない / null = 既定 (未指定)」**。とりわけ `"refine_cell": null` は
     既定の**精密化する**であって凍結ではない — 格子を固定したい相だけ `false` を明示する。
     `histograms`/`phases` の各キーと `stability`/`search_config` では、型の違う値 (真偽値に
     文字列 `"false"`、ラベル列に裸の文字列 `"O7"`、組の列に平坦な `["Fe1","Al1"]`
     [正しくは `[["Fe1","Al1"]]`]、`two_theta_limits` に 3 要素) は **error dict** で返るので、
     `error` を読んで直して呼び直す。⚠ 系列の `frames` (FrameSpec) はまだこの検査を通らない —
     そちらは型を自分で確かめてから渡す。
   - **測定温度はヒストグラムに入れる**: ヒストグラムごとに測定温度が違う joint (例 X 線 295 K +
     中性子 10 K) は各 `histograms[].temperature` に K で入れる — 既定レシピが温度差の静水圧歪み
     Dij を解放する。**入ったかは `stages[]` で確かめる**: GSAS は格子の段の `note` に「温度差」、
     TOPAS は `S2b hydrostatic_strain` 段が出る (その段が `reverted` なら吸収できていない)。
     出ていなければ温度が効く場所に入っていない (片方のヒストグラムだけ・相の側)。
     ⛔ 相の `temperature` はどのエンジンも読まないメタデータで、入れても精密化は何も変わらない
     (`specs` の各相に `"temperature": null` が見えても埋めない)。`ReviseStructure` で改訂
     しようとするとエラーになる。
   - **相の指定が名指す原子ラベルは CIF の `_atom_site_label` と完全一致で書く** (前後の空白・
     大小も区別する。配列の所に文字列を書くと 1 文字ずつ別のラベルとして読まれる)。相に無いラベル /
     相の中で 2 原子以上を指すラベル / 異なる 2 原子に満たない組 (`[["O1"]]`・`[["O1","O1"]]`) は、
     **どちらのエンジンでも精密化の前に** `error_type: "InvalidPhaseSpecError"` で返る — エラー文が
     近いラベル (`'Pb '` → `['Pb']`) と相の原子ラベル一覧 (40 件まで) を添えるので、それに合わせて
     直して回し直す。⚠ 2026-10-09 より前の GSAS 経路は
     凍結 (`frozen_*`) と座標の等値 (`position_equiv_groups`) の綴り違いを**黙って飛ばして完走**して
     いた (凍結したつもりで凍結されていない)。解放 (`free_*`)・占有率の組 (混合・等値・和) の綴り違いは
     その段ごと revert されていた (`free_uiso_labels` なら Uiso が 1 つも精密化されない)。該当する古い
     結果は回し直す。
   - **CIF の原子ラベル (`_atom_site_label`) は相の中で一意であること**。GSAS は原子ごとの
     精密化フラグをラベルの**先頭の一致**にしか付けないので、同じラベルの 2 番目以降の原子は
     座標・Uiso・占有率が出発値のまま黙って凍結され、Rwp にも validity にも出ない (結果の
     `atom_*` もラベルで潰れる)。GSAS 経路は精密化の前に
     **`error_type: "DuplicateAtomLabelError"`** で止める (エラー文に重複ラベルと原子の番号が
     並ぶ。TOPAS 経路も同じ error_type で拒否する)。直し方: 重複が**対称等価な原子の P1 展開**なら
     非対称単位の CIF (空間群付き) を取り直す — 改名して P1 のまま回すとセル 6 変数と全原子が
     独立に解放され、擬高対称の構造では精密化が壊れる。**別サイトがたまたま同名**なら、原本を
     上書きせず別ファイルに書き出して一意に改名し (例 `O1` → `O1a`/`O1b`)、改名の対応を報告する。
   - **原点の選択が 2 通りある空間群** (Fd-3m・Fd-3・Pn-3m・I41/amd・P4/nmm・Fddd 等 24 群) は
     設定で構造が変わる (#293)。TOPAS は記号だけなら原点 1、GSAS は原点 2 と読むので、**TOPAS 経路は**
     設定記号 (`:1`/`:2`、ICSD の末尾 `S`/`Z`) も反転を含む対称操作ループも無い CIF を**精密化の前に
     `error_type: "OriginChoiceError"`** で止める。**GSAS 経路は GSAS が別の構造を作ると実測で
     確かめた書き方だけ**止める: 原点 1 と明示 (`:1`/`S`) したのにループが無い・Pn-3 の原点 1・番号の
     無い `F d -3 m S` + ループ・番号の無い詰めた記号に印 (`Fd-3m:2` → GSAS は黙って P 1)。直し方:
     CIF の出典 (DB の設定欄・原論文) で原点を確かめ、H-M 記号の末尾に ` :1`/` :2` を空白区切りの
     綴りで付けるか (`F d -3 m :2`)、反転を含む完全な対称操作ループを足す — 原点 2 へ変換するのが確実。
     ⛔ 座標を見て推測で付けない — 原点 1 の 8a と原点 2 の 16c のように **どちらの設定でも
     成り立つ別の構造**がある。⚠ 2026-11-21 より前に TOPAS で Fd-3m 等を設定記号なしで回した
     結果は、原点 2 の CIF なら別の構造だった。**組み込みの分解能標準 Si** (`standard="Si"`) も
     GSAS では Si を 16c として計算していた (強度だけが違う) — どちらも回し直す。
   - **相数が事前に分からない未知試料**は `identify_pattern` (M11 統一同定) を使う。1 相受理する
     ごとに残差からその寄与を減算し、**残差 S/N < 5σ になるまで**積み上げる (単相なら 1 相で停止、
     多相なら複数相)。`accepted[]` の各相の CIF/formula を `PhaseSpec` に配線して精密化へ進む
     (提案のみ・採否は ③)。外部形式の生データは手順 0 で `convert_pattern` して渡す。
2. **`auto_rietveld` を呼ぶ**。返る `specs` ハンドルを保持する。
3. **結果を読む**: `final_rwp`/`final_gof` (`excluded_regions` を使った GSAS の fit では `final_rwp` が小さく出るので、
   **`rwp_included`** = 残した点だけの Rwp を使う, #192)、`validity.passed` と項目別 `checks`、`stages[*].reverted`。
   目標に届いていれば **3′ の収束確認へ進む** (Rwp が良いことは収束したことではない)。
   ⚠ **`validity.passed` は原子間距離を見ていない** — 見るのは格子の参照からのずれ・Uiso・占有率・
   相分率の和・収束だけ。座標を解放した構造が C–N が 1 Å を切るような**化学的にあり得ない結合**に
   なっていても `validity.passed` は true のまま。**`validity.warnings` に「原子どうしが近すぎます」が
   出たら** (どんな化学でもあり得ない近さの対がある, #198) その相の座標・Uiso・占有率を報告しない —
   座標を解放した段を外すか、重い原子だけに絞って回し直す。出なくても結合が正しい証明ではない:
   閾値は緩く、結合距離・結合原子価和・電荷中性は `claims` の
   `crystal_chemistry` (`short_contact` 等) が検査し、fail なら構造の値は `publishable_values` に
   載らない。**構造を報告する前に `claims` の `checks.crystal_chemistry` を必ず見る**
   (分けてある理由: 結晶化学は pymatgen と入力 CIF の対称操作を要し、M9/M10 の受理判定が使う
   `validity` をそれに依存させない — `docs/design/fit-then-judge/p1-1a-architecture.md`)。
3′. **収束を確認する** (`multistart`, 下記「収束を確認する」)。**手順を決めたあとに**、初期値を
   振って同じ解へ戻るかを見る。`convergence.structure_is_corroborated` が true なら解を採用してよい。
   割れたクラスの値 (`undetermined_by_initial_values`) は**報告するが出版しない**。
4. **`propose_next_actions` を呼ぶ** (残差シグネチャは結果と観測から見積もる)。各提案の `safe` を見る。
   - `result` は **`specs` ごと**渡す。`features` は `[{"hist_id": 0, ...}]` で、当てはまるものだけ入れる:
     `low_freq_bg_residual` / `n_background_coeffs` / `bg_extrema_count` (背景)、`fwhm_ratio` (幅)、
     `asymmetry_residual` (非対称)、`intensity_bias` (選択配向)、`unindexed_peak_frac` (相不足)、
     `edge_low_snr` (端の低 S/N)。`n_background_coeffs` は省くと `specs` の値になる。線種も `specs` から補う。
   - **Uiso が負・0.5 Å² 超・null の原子があるとき** (`atom_uiso` を見る): `diverged_uiso_atoms: [["相名", "ラベル"]]`
     → その原子を解放から外す `RestrictUiso` が返る。
   - **吸収が負に振れた・決まらないとき**: `absorption_uncertain: true` → 解放・0 固定・(`specs` に書いた
     正の吸収があれば) その値での固定の `SetAbsorption` が別々に返る。1 つずつ試して比べる。物理値が分かるなら `value` に入れて `refine: false` で固定する
     (0 以外の値は GSAS だけ。TOPAS は拒否する)。反射光学系 (Bragg-Brentano) には効かないので提案も
     適用もされない。吸収の解放段は全ヒストグラム共通で、固定に戻すと段ごと外れる。⚠ 吸収の精密化値は結果に出ないので、負かどうかは
     この経路では読めない — 値を見たいときは `gpx_path` を開く。
   - `warnings` は使われなかった入力、`failed_proposals` は返せなかった提案。**提案が空でも、まずここを見る**。
5. **次手を判断する** (権限境界):
   - **`safe=True` (SafeAction)** — 背景増項 `AdjustBackground` / 母数追加解放 `ReleaseParams` /
     Uiso 解放の限定 `RestrictUiso` / 吸収の固定・解放 `SetAbsorption` は
     採用してよい。適用後 Rwp が改善せず・validity を壊すなら**戻す** (過剰適合ガード)。
   - **`safe=False` (ModelAction)** — 下表の判断を要する手。**あなたが結晶学・化学の文脈で決め**、
     **構造改訂 (`ReviseStructure`)・相追加 (`AddPhase`) は必ずユーザー承認を挟む**。
6. **`refine_with_revisions`** に採った Action を渡して再実行。`specs` を持ち回り 3 へ戻る。
7. 目標 Rwp 到達 / 改善停滞 / 反復上限で終了し、最良結果と申し送り (未適用 ModelAction) を
   報告する。**値は `publishable_values` から書き、`judgment_requests` を並べる** (上記「出版状態」)。
   **最良結果の `gpx_path` を必ず添える** (上記「精密化成果物」) — 反復の各回が
   1 つずつ保存されているので、採用した fit がどれかを名指ししないと人間は開けない。

## 権限境界 (architecture.md §4.5 — 厳守)

| 判断 | 自律してよい | ユーザー承認を挟む |
|---|---|---|
| 背景増項・母数追加解放・停止 | ✅ | — |
| 保守的初期リミット (setup) | ✅ (提案を採用) | 大きく切るなら確認 |
| データリミット精密化 | — | 🟡 切り位置を提示して確認 |
| 相の追加/削除・混合占有割当 | — | ✅ 候補と根拠を示し承認 |
| 構造改訂 (空間群/原子/原点)・事前知識 | — | ✅ 変更内容を示し承認 |

**なぜ**: 残差からは原因が一意に決まらない (同じ残差が複数原因と両立)。パラメトリックで
自己検証可能な手だけ自律し、構造・相・事前知識に踏み込む手は人間の承認下で行う。

## 受理基準

各改訂は **Rwp 改善 ∧ `validity.passed` 維持** を満たすときのみ採用する。**最終解の採用は
それに加えて収束確認** (`multistart` の `convergence.structure_is_corroborated`) を見る —
Rwp と validity は単発の性質しか見ておらず、**同じ手順が別の初期値から別の答えを出すことを
検出できない** (実測: T1 は validity pass のまま結晶子サイズ 1 nm へ潰れた開始点がある)。Rwp が下がっても
Uiso<0・占有率逸脱・格子逸脱を生む手は過剰適合として棄却する。データリミット変更は観測集合が
変わり Rwp 比較不能なので、別に妥当性で評価する。

## 失敗時 (AGENT_PLAYBOOK §6)

Rwp 停滞→構造/空間群を確認 (ReviseStructure 候補)、占有率発散→混合占有制約 (SetMixedOccupancy)、
座標段階でセル発散→特殊位置の座標解放を避ける、TOF/放射光の高止まり→データリミット、
未指数ピーク→相追加 (AddPhase, 相同定へ)。いずれも ModelAction はユーザー承認を挟む。

## 精密化する前に — データレンジ/背景項数/除外領域を**測って決める** (`propose_data_preprocessing`)

**手で決めた前処理は次のデータで壊れる。** 実測された 2 件:

- CaTeO3 の **背景 24 項**は人が決めた定数だった。データが変われば適正項数も変わる。
- **T4 (NAC+CaF2) の非収束の主因は「データリミット未設定」だった** — 高角のノイズ支配域が
  点数で最小二乗を支配し、フィットを平坦化させていた。`two_theta_limits` を入れて解消した。

```json
{"path": "data/t4.fxye", "data_format": "FXYE",
 "phases": [{"structure_path": "nac.cif", "phase_name": "NAC"}], "wavelength": 0.4137}
```

| いつ使うか | 読むキー | 貼り先 |
|---|---|---|
| **精密化を始める前** (既定の一手にしてよい) | `two_theta_range.two_theta_limits` | `HistogramSpec.two_theta_limits` / `FrameSpec` 同名 |
| Rwp が高止まりし残差が背景のうねりに見える | `background_terms.recommended` / `candidates` | `auto_rietveld(background_coeffs=)` |
| 相で説明できない**鋭い孤立**ピークがある (検出器スパイク/宇宙線/試料ホルダ) | `excluded_region_candidates.candidates[]` | `HistogramSpec.excluded_regions` (**承認を得てから**) |
| 背景係数が `undetermined_parameters` に載った | `background_terms` | 項数が多すぎないか検算する |

**⛔ 除外領域は勝手に適用しない。** `requires_human_approval` は常に true。除外は解析の解釈を
変える操作であり、**未知相のピークをアーチファクトとして消せば相同定を殺す**。候補は
ユーザーに提示して承認を得ること。**通常幅の未説明ピークは除外候補ではなく「相が足りない」証拠**
であり、そちらは `identify_pattern` / `residual_report` の担当である。

- **`phases` を渡すこと。** 渡さないと「どの相でも説明できない」の判定ができず偽陽性が増える
  (`note` に警告が出る)。`auto_rietveld` に渡した `phases` と、結果の `refined_cells` を
  `refined_cell` として貼れる。
- **放射光/中性子では `wavelength` を必ず渡す。** 判らないなら `null` — 推測させない
  (誤波長の反射位置で「説明済み」判定が丸ごと誤る)。何を使ったかは `explained_source`
  (`phases`/`explicit`/`none`/`unavailable`/`wavelength_unknown`) で確認する。
- **承認済みの除外区間は `excluded_regions` 引数で戻す。** 上限判定から外れる (寄生ピークを
  混ぜると上限がそこまで押し出される)。ツールは自分の提案候補を自分のレンジ判定へ流し込まない。
- `assess_data_quality` (背景減算検出 + 上限 1 値) とは契約が違う。**下限/上限の組**が要るとき、
  esd を noise 推定に使いたいとき、切り詰めすぎのガードが要るときは本ツールを使う。

**レンジを変えたら Rwp は前の値と比較できない** (観測集合が変わる)。`search` の候補比較でも
同じ規則が効いている (下記「選択規則」3)。

## 精密化段階を追加する (`stages` / `max_cyc`)

`auto_rietveld`/`refine_with_revisions` は既定の 7 段階レシピ (`build_recipe`) の末尾に**追加段階**を
足せる (`stages` 引数, Issue #101)。既定レシピが試さない knob は ③ が明示的に足す必要がある:

```json
{"stages": [{"label": "S9 absorption", "flags": {"absorption": true}, "note": "弱吸収試料"}]}
```

| どの knob がいつ効くか | `flags` |
|---|---|
| X 線 (実験室/放射光) の残差が高止まり (CaTeO3 型: U,V,W だけでは形状に合わない) | `{"profile_lorentzian": true}` |
| TOF 中性子/放射光の残差が高止まり (XND T4 型) | `{"tof_profile": true}` |
| 選択配向が疑われる系統的 obs>calc | `{"preferred_orientation": 4}` (球面調和の次数。下の注意) |
| 試料吸収が強い (透過配置の弱吸収試料) | `{"absorption": true}` |
| サイズ/微小歪みの型を変える (異方) | `{"size_strain": "uniaxial"}` / `"generalized"` (X 線限定・**GSAS 経路のみ** — TOPAS は等方だけ) |
| 出発格子が実際と 2〜3% ずれているかもしれない (TOPAS の既定は対応済み。自分で段を書くとき) | `{"restrict_d_min": 1.34, …}` (**TOPAS 経路のみ**) |
| 原子別の ADP が負・発散する | `{"uiso": "shared"}` (**TOPAS 経路のみ**) |

**`preferred_orientation` の値**: `true` (= 4) か 2 以上の偶数 = 球面調和の次数。変数の数は次数と対称性で
決まり、低対称ほど多い (増えた `n_params` に見合う改善かを見る)。対称性によっては解く係数が無い次数があり
(立方晶の 2 次)、GSAS 経路ではその段が相の名前付きで失敗する — 次数を上げるか
`preferred_orientation_phases` でその相を外す。`1` は March–Dollase (GSAS 経路のみ・軸は [001] 固定) で、
立方晶の配向には使わない。ほかの値は精密化の前に拒否される。**#188 の修正前の GSAS 経路は、どの次数を
指定しても March–Dollase だった** — 以前の選択配向の結果は回し直す。

**追加段階も revert ガードが効く** — 悪化すれば当該段階だけ棄却され、他段階には影響しない
(既定レシピと同じ安全網)。まず 1 段だけ足して試し、`stages[*].reverted` で効いたか確認する。

`stages` は `auto_rietveld` が返す `specs` ハンドルにも同梱される (`specs["stages"]`) ので、
`refine_with_revisions` を反復するときは持ち回ること (省略すると追加段階が消える)。

`max_cyc` (既定 12) は各段階の最大精密化サイクル数。収束が遅い/振動する系で増やす。

## どのレシピで回すかを**測って決める** (`search`)

**単一のレシピは全データで勝てない。** 実測 Rwp (10 案 × 4 データ, 2026-07-30。既定集合の
固定候補のみ抜粋。全表は `docs/benchmark/stable-baseline-recipe/FINDINGS.md`):

| データ | `default` | `sizestrain_last` | `polish` | `serious1` | 採用 | チュートリアル |
|---|---|---|---|---|---|---|
| T1 fluoroapatite | 9.81 | 9.73 | 9.67 | 10.60 | `polish` | 10.38 |
| T2 garnet | 4.33 | 4.33 | 4.33 | 4.32 | `serious1` | 5.18 |
| T3 PbSO4 joint | 6.66 | 5.98 | 6.66 | 6.18 | `sizestrain_last` | 6.71 |
| CaTeO3 | 12.20 | 12.20 | 12.20 | 12.19 | `polish` | 9.40 |

**採用手順はデータ毎に違う。** ⚠ 採用は **Rwp 単独では決まらない** — 下の「選択規則」のとおり
収束 → 妥当性 → Rwp の階層で、同点近傍 (0.1 ポイント以内) は BIC が裁定する。CaTeO3 が
その例で、Rwp 最小は `serious1` (12.19) だが差が同点域なので BIC で `polish` が採られている。
T1 も `sizestrain_last` の 9.73 は**未収束**なので Rwp では上に来ない (§2.1 実測)。

段の順序を*当てる*ことはできない (試料変位段の配置 4 通り × 4 データで、どの配置でも 1 つ以上が
落ちた)。**候補を独立に実行して測り、規則で選ぶ**:

```json
{"search": true}
```

| いつ使うか | 指定 | 効果 |
|---|---|---|
| **単一フレームの本気解析** (既定の一手にしてよい) | `"search": true` | 既定集合 `default` / `sizestrain_last` / `polish` / `serious1` / `adaptive` を実行して最良を採る |
| 候補を絞りたい (時間/失敗した候補の除外) | `"search": ["default", "polish"]` | 指定した候補だけ |
| **探索で勝ったレシピで反復を続けたい** | `"search": ["polish"]` | そのレシピ 1 本で回す (② で既定レシピを置換する唯一の JSON 経路) |
| 同点や割れ方の判定を変えたい | `"search_config": {"rwp_tie_eps": 0.1, "disagreement_rwp_eps": 0.5}` | 同点近傍は **BIC** で裁定 / 僅差で答えが割れたら警告 |

⚠ **`"search": true` は「選べる候補全部」ではない。** 既定集合は実測で選んだ 5 本で、
`serious` (2 周) は**測定で支配された**ため既定から外してある (回すと時間だけ 1.4 倍かかる)。
名指し (`"search": ["serious"]`) では今も選べる。

**`stability` は全候補に効く** (#191)。候補が自分の定義として変えた項目 (`polish` の最終研磨など) だけが候補側で、
ほかは渡した値になる。2027-01-03 より前の探索では `polish` にだけ渡した `stability` が効いていなかったので、
`stability` を付けて `polish` が勝った古い結果は回し直す。**多相では `sizestrain_last` は立たない**
(既定の段列が同じになる。`warnings` にそう出る)。

**⛔ operando (`sequential_rietveld` / `anchored_sequential`) では使わない。** フレーム数 ×
候補数の積は時間予算に収まらない。時間を安定性と引き換えにできるのは単一フレーム解析だけである。

### 選択規則 (読み方)

1. **収束**していない候補は落とす — Rwp が改善したことは収束を意味しない
2. **物理妥当性 fail** は降格する (**除外はしない**。所見付きで候補表に残る)
3. **観測集合 (データレンジ) が違う候補**は Rwp/BIC では上に来られない — 勝てるのは
   「収束した/妥当だった」という点だけ。χ² は観測点数に比例するので、**データを捨てた候補は
   BIC で必ず勝ってしまう** (実測 T1: レンジを切った候補が BIC 17875→16785 で既知最良を
   Rwp 差 0.019 で "上回った")
4. 残りから Rwp 最良
5. **Rwp 差 < 0.1 ポイントは BIC で裁定** — 候補は母数が違うので Rwp 比較は不公平

返り値の `search` を必ず読む:

| キー | 読み方 |
|---|---|
| `selected` / `selection_reason` | 採用候補と、`rwp` で勝ったのか `bic` で裁定されたのか |
| `candidates[].tier_label` | `収束∧妥当` / `収束∧妥当性fail` / `未収束∧…` / `実行失敗` |
| `convergence_fallback` | **true なら全候補が未収束**でフィルタを外して選んだ = 信頼度が低い |
| `candidates[].candidate.stability` / `.stages_digest` | その候補が実際に回った条件 (既定から変えた項目だけ) と段列の指紋。指紋が同じなら段列は同じで、Rwp の差は条件の差 |
| `candidates[].failed_stages` | 計算が成り立たずに捨てられた段。**順位には効かない**ので、採用候補にあれば「打ち切られた fit が勝った」可能性を疑い、失敗の理由 (`stages[].note`) を先に読む |
| `order_dependent` + `warnings` | **true なら Rwp は僅差なのに格子/相分率が割れている** |

`order_dependent` が立ったら、その解は**順序依存**である。Rwp を報告して終わらせず、
**追加測定 (`propose_discriminating_measurements`) か手動確認をユーザーに提案する**こと。
`convergence_fallback` が立ったら `max_cyc` を増やす / `stability.require_convergence` +
`extra_cycles` を足す / データレンジを疑う。

`final_rwp` 以下は**採用候補の結果**であり、`specs` も採用候補の入力 (適応候補が変えたレンジ/
背景を含む) が返る。そのまま `refine_with_revisions` へ持ち回れば同じ土俵で継続できる。

### 同じ答えに収束したかを読む (`search.agreement`)

**Rwp が近いことは同じ解に来たことを意味しない。** 実測 (T3): `serious` と `adaptive` は
Rwp 差 0.361 なのに格子が 0.161% 違う — 精密化された esd より桁で大きい。`search.agreement` は
全候補を総当たりで突き合わせ、**構造 (格子・座標・占有率) が同じ解か**を esd スケールで判定する。

| キー | 読み方 |
|---|---|
| `is_corroborated` | **経路の違う 2 手順以上が同じ解に来た**か = 収束の傍証 |
| `corroboration_reason` | 傍証にならなかった**理由** (下表)。`false` だけでは行動できない |
| `n_distinct_trajectories` vs `n_comparable` | 前者が小さいなら「N 案回したが実質 M 経路」 |
| `basins[].is_clique` | `false` なら鎖 (a≈b≈c だが a≉c) = clique より弱い証拠 |
| `pairs[].verdict` | `SAME_SOLUTION` / `SAME_ON_SHARED_SUBSET` / `DIFFERENT` / `UNDETERMINED` / `INCOMPARABLE` |
| `pairs[].classes[].worst` | **不一致の犯人**を名指す (どの相のどの軸/原子か) |

| `corroboration_reason` | 次にすること |
|---|---|
| `insufficient_procedures` | 候補が少なすぎる。`search` に候補を足す |
| `all_trajectories_duplicate` | **閾値を緩めるのではなく、別の手順を足す**。実効経路が重複している (revert される段だけが違う候補は同じ道を歩いている) |
| `no_independent_agreement` | 一致した対が重複手順どうしだった。経路の違う候補を入れる |
| `basin_too_small` | 全候補が別の解に落ちた = **順序依存が強い**。`propose_discriminating_measurements` か手動確認をユーザーに提案する |

⚠ `UNDETERMINED` は「一致しなかった」**ではない** — esd も許容差も判断材料が無い状態である。
これを「一致」とも「不一致」とも報告してはならない。esd が取れていない (段が revert された /
そのパラメータを解放していない) ことのほうが情報なので、そちらを報告する。

⚠ `profile` と `uiso` の不一致は既定では `SAME_SOLUTION` を妨げない。U/V/W はほぼ平坦な相関谷に
あり (実測 `V×W r=−0.959`)、手順ごとに谷の別の点へ落ちるのが正常だからである。**構造が同じで
プロファイルだけ違うのは矛盾ではない**ので、そう報告すること。

## テンプレートを候補に加える (`"template"`, fit-then-judge 1B)

**固定順のテンプレート**を探索の 1 候補として回す。pass 1 (段 0–4 の前処理 fit) で判断を決め
(格子を凍結する相・背景の項数・対象相・Uiso のまとめ方・オフセット)、**静的なレシピと相の指定に
コンパイル**して本番の fit (pass 2) を回す。他の候補と**同じ選択規則**で比べられ、勝ったときだけ採用される。

```json
{"search": ["default", "polish", "serious1", "template"], "template": {}}
```

⚠ **既定の集合 (`"search": true`) には入っていない** — 効果をまだ測っていない (P2)。名指しで加える。

| いつ使うか | いつ使わないか |
|---|---|
| 既定の候補が**共通に**破綻するとき (副相の格子が発散する・座標が暴走する) / 比較のための 1 候補として | **範囲外**: 中性子 (CW/TOF)・joint (ヒストグラム 2 本以上)・`backend: "topas"`・operando。呼び出し全体が `error_type: "TemplateScopeError"` になる |

**宣言** (`template`。すべて省略可 = 宣言なし。綴り違い・型違いは error dict):

| キー | 効くもの | 宣言しないと |
|---|---|---|
| `instrument_calibrated` | 装置関数 (U,V,W,X,Y・非対称) が標準試料由来なら幅を試料広がり (Size/Mustrain) として読む | 幅は装置関数込みで精密化し、試料広がりは解放しない |
| `internal_standard` | 同一試料内の内部標準の相名。標準の格子を固定し、対象相から外し、精密化した格子を `scope: absolute` にする (Bragg-Brentano では **Zero が有意でないと検定できたときだけ** — 有意・検定できなかったときは relative のまま。Debye-Scherrer は Zero を精密化するので常に) | 格子は `relative_within_sample` |
| `target_phase` | 構造を精密化する相 | 積分計算強度が最大の相 |
| `zero_calibrated` | 装置ファイルの Zero が較正値か。Bragg-Brentano では Zero を装置値に固定するので、格子に `declared:zero_calibrated` が付く | — |

宣言は fit の設定を変えるが**判断要求を閉じない** — 対象相を宣言しても、強度が僅差なら
`target_phase_ambiguous` が出る。宣言に依存した値は `provenance` に `declared:<キー>` が付く。

**返り値の読み方** (テンプレートが採用されたとき):
- `template_version` と `template_derivation` — pass 1 が**何を見てどう決めたか** (`evidence` の
  `cell`・`target_phase`・`background` (Hamilton 検定の表)・`zero_offset`・`uiso`・`effective_dof`)。
  `status: "unevaluated"` の項目は判断できずに既定側を採った (検定の fit が回らなかった等) — そう報告する。
- 判断要求 `target_phase_ambiguous` (blocking: 全相の構造値を止める) と `zero_offset_significant`
  (非 blocking: Shift だけでは足りず Zero が効いている。格子は相対値のまま) — **閉じてはならない**。
- `specs.phases` は**テンプレートがコンパイルした相の指定** (非対象相の構造凍結・Uiso の組・極性原点) で、
  目印 `template_version` が付く。⛔ `refine_with_revisions` や再度の `auto_rietveld` に**渡せない**
  (error dict になる — テンプレートの段列と切り離すと別の手順になる)。改訂するなら**元の phases** で
  `auto_rietveld(search=[..., "template"])` を回し直す。
- `stages` (追加段階) とは併用できない (テンプレートは段列そのものをコンパイルする)。

## 初期値プローブ (`initial_value_probe`) — 「近くから戻るか」を安く確かめる

```json
{"initial_value_probe": {"cell_frac": 0.001, "coord_jitter_ang": 0.05}}
```

返した fit の**保存済み gpx** から、解放されている格子と座標だけを ±δ 振った 2 開始点で精密化し直し、
両方で kσ 以内に戻った値に `locally_stable` を付ける (割れた値は `initial_value_dependent`)。
単発・`search`・`multistart` のどの経路でも頼める。結果は返り値の `initial_value_probe`
(`complete`・`rwp`・`errors`・`reason`)。

- `save_gpx: false` の呼び出しでは回さない (`reason` に理由)。回らなかった・失敗した開始点があれば
  証人は付かない (`complete: false`) — 「戻った」とは数えない。
- **振った値にだけ**証人が付く: 格子 (`cell_frac` が 0 なら付かない) と実際に動かした座標。Uiso・占有率・プロファイル・
  分率は振っていないので `locally_stable` にならない (割れたら `initial_value_dependent` には落ちる)。座標の変位は
  一致の許容幅を超えていないと証人にならない (`coord_jitter_ang` は 0 か 0.02 Å より大きい値 — 間は error dict)。
  esd が大きく 3σ の帯が変位を超える座標にも付かない。結束した座標 (例 (x,x,x)・(x,2x,z)) は組ごと振る (最も動く軸が
  `coord_jitter_ang`)。従属側は係数比ぶんしか動かないので、変位が許容幅に届かない軸には証人が付かない (例: (x,2x,z) の x は
  半分)。両方の開始点が収束していることも要る。
- 収束確認 (`multistart`) の代わりではない — あちらは遠くから同じ答えに来るかを見る (`determined`)。

## 収束を確認する (`multistart`) — **規定の標準経路**

**手順を最適化しただけでは、その解が最適化問題の答えなのか出発点の答えなのかが分からない。**
実測 (T1 fluoroapatite, 同一手順の 3 開始点):

| start | Rwp | 結晶子サイズ | 微小歪み |
|---|---|---|---|
| 0 | 12.54 | 0.176 µm | 229 |
| 1 | **9.67** | 0.284 µm | 572 |
| 2 | 19.59 | **0.0010 µm (1 nm)** | 1447 |

同じ手順・同じデータで、初期格子を ±0.7% 振っただけでこうなる。**単発の Rwp 9.67 を見ても
これは見えない。**

```json
{"search": true, "multistart": {"n_starts": 5, "coord_jitter_ang": 0.05, "jobs": 5}}
```

**順序が本質**: `multistart` を渡すと ② は必ず**手順最適化 (Phase A) → 収束確認 (Phase B)** の
順で回す。逆順・片方だけは意味を成さない — 決めていない手順を確認しても、何を確認したのか
言えない。開始点は独立なので `jobs = n_starts` で**壁時計は 1 開始点分**になる (ただしその
1 開始点は平均ではなく**最悪**。摂動された開始点は無摂動より数倍長くかかる)。

| キー | 既定 | 何のためか |
|---|---|---|
| `n_starts` | 5 | 開始点数。**奇数**にすると格子グリッドの中央が無摂動になり基準点が入る |
| `lattice_frac` | 0.007 | 格子摂動の幅 (±0.7%)。⚠ これは ② の既定。① の `run_multistart_rietveld` を `config` なしで直接呼ぶと `PerturbationSpec` の既定 **±2%** (座標摂動 0) になる — ① で同じ確認を再現するなら値を明示する |
| `coord_jitter_ang` | 0.05 | 座標摂動の振幅 (Å)。**0 にすると構造の局所解を試験しない** (格子軸だけの試験になる) |
| `jitter_seed` | 0 | 摂動の種 (固定 = 再現する) |
| `jobs` | 開始点数 | 並列度 |

摂動は**精密化するパラメータだけ**に掛かる — `refine_cell=False` の相の格子と
`frozen_coord_labels` の原子は振らない (振ると摂動値がそのまま残り、偽の分岐として
`undetermined_by_initial_values` に出る)。全相を格子凍結して `coord_jitter_ang: 0` にすると
開始点が全部同じ入力になり、収束確認は**何も試験しない** (`structure_is_corroborated: false`、
`convergence.multistart.perturbation_applied: false`、warnings に「何も試験していない」)。
全クラスが AGREE でもこの場合は採用しない — 座標摂動を戻すか、凍結を見直す。

⚠ **`stages` (追加段階) とは併用できない** (error dict になる)。収束確認は候補を**名前**で
手順を固定するので追加段階を運べない — 追加段階を試すなら `search` 単独で、収束確認するなら
`stages` なしで呼ぶ。

### 返り値の読み方 — **単一の bool を headline にしない**

| キー | 読み方 |
|---|---|
| `convergence.structure_is_corroborated` | **格子・座標・占有率が収束したか = 解を採用してよいかの判断** |
| `convergence.class_convergence` | クラスごとの収束。**何をすべきか**はここで決まる |
| `convergence.undetermined_by_initial_values` | 開始点間で esd を超えて割れた値 = **出版してはならない値** |
| `convergence.is_corroborated` | 全クラスの厳密 AND。縮退のあるデータでは滅多に真にならない (参考) |
| `convergence.adopted_recipe` | Phase A が採用した手順 (何を確認したのか) |

**同じ「収束しなかった」でも処方が違う** — 実測で T1 は**歪**で、T3 は**格子**で割れる:

| 割れたクラス | 意味 | 次にすること |
|---|---|---|
| `microstructure` (サイズ/微小歪み) | ピーク幅を支配するパラメータどうしの**縮退**。手順では解けない | 標準試料で装置分解能を固定する (`propose_data_preprocessing` ではなく別途校正)。それまでは**値を出さない** |
| `cell` | 目的関数が平坦で格子を決める情報が足りない (Rwp 差 0.1 ポイントで格子が割れる) | `propose_discriminating_measurements` (追加測定) か高角側/別波長の検討をユーザーに提案 |
| `coord` | 構造そのものが割れている | **解を採用しない**。空間群/初期構造を疑う (`mem-model-fix` skill) |
| `occupancy` | 混合占有の分離が効いていない | コントラストのあるヒストグラム (中性子) の追加を提案 |

### ⛔ してはならないこと

- **閾値を緩めて「収束した」ことにしない。** 縮退は手順でも閾値でも解けない。緩めるのは
  「決まっていない」を「決まった」に書き換える操作であり、esd が付いているだけに
  読み手は決まった値として受け取る。**最悪の失敗形**である。
- **`undetermined_by_initial_values` に挙がった値を報告書・出版値に載せない。** 所見として
  「初期値依存のため未決定」と書く。値を書くなら必ずこの但し書きを付ける。
- **`structure_is_corroborated: false` を「解析失敗」と報告しない。** 何が割れたのかが情報
  であり、上の表がそのまま次の手になる。
- **⛔ operando (`sequential_rietveld` / `anchored_sequential`) では使わない。** `search` と
  同じ理由 — フレーム数 × 開始点数は時間予算に収まらない。

### プロファイル (U/V/W, X/Y) が割れたとき

**構造と歪が収束していれば、プロファイルは最良フィットを選ぶだけでよい。** 装置側の nuisance
であり値そのものを出版しない。Rwp のばらつきは所見として報告する (恒常的なら装置分解能の
固定を検討する材料になる)。

決定の根拠と実測: `docs/design/stable-baseline-recipe/STANDARD-PROCEDURE.md` /
`docs/benchmark/stable-baseline-recipe/PHASE-B-FINDINGS.md`。

## 段が「黙って壊れている」を疑う (`stability`)

**Rwp が改善したことは、その段が収束したことを意味しない。** GSAS は
`Maximum shift/esd = 258` を出しながら「改善した」段を通す (実測)。同様に、rwp が動かないのは
「効かなかった」のか「そもそも何も精密化していない」のかを Rwp からは区別できない。
`auto_rietveld`/`refine_with_revisions` の `stability` 引数で診断ゲートを有効にする:

```json
{"stability": {"require_convergence": true, "max_shift_esd": 1.0, "extra_cycles": 2,
               "detect_noop_stages": true, "record_weak_vars": true,
               "report_undetermined": true, "record_correlations": true}}
```

| いつ使うか | キー | 効果 |
|---|---|---|
| 段が進むほど結果が不安定・後段が壊れる | `require_convergence` (+ `max_shift_esd`/`extra_cycles`) | 未収束段は**追加サイクルで回し直し**、駄目なら revert |
| ある段から Rwp が全く動かない (段列が死んでいる疑い) | `detect_noop_stages` | n_params 不変 + rwp/gof ビット同一の段を警告 (**revert はしない**) |
| どのパラメータが決まっていないか知りたい / 出版前 | `report_undetermined` | 最終収束後の `esd >= 値` を `undetermined_parameters` に**所見として報告** (凍結しない) |
| どの段でどのパラメータが暴れたか追いたい | `record_weak_vars` | 各段の弱い変数を ledger に**記録するだけ** |
| 段の順序を疑っている / 何と何が縛られているか知りたい | `record_correlations` (+ `corr_threshold`) | \|r\|≥閾値 のペアを記録 (**検出のみ・自動凍結しない**) |

結果は `stages[*].note` (`unconverged` / `noop` / `extra_cycles=N`) に出る。
**既定 (未指定) は現行と完全に同一の挙動**なので、まず既定で回し、疑いが出てから足すこと。
未知のキーは黙って無視されず error dict になる (綴り間違いで「有効にしたつもり」にならない)。

## 「決まらなかったパラメータ」をどう読むか (`report_undetermined`)

`undetermined_parameters` (`esd >= |値|` = 標準不確かさが値そのものより大きい) は**失敗では
なく所見**である。「このデータ・このモデルではこのパラメータは決まらない」という情報であり、
握り潰すと NaCuHCF の Ow 判別 (占有率が Na>1 / O<0 に発散したこと自体が決め手だった) と
同種の診断信号を失う。**まず報告し、原因を疑うこと**:

| 何が載っているか | 疑うこと |
|---|---|
| 特定の原子の `AUiso` / `Afrac` | その原子は本当に要るか / 別サイトと縮退していないか (`compare_structure_models`) |
| プロファイル係数 (`U`/`V`/`W`/`X`/`Y`) | データがその項を分離できるだけの分解能・角度域を持っているか (`assess_data_quality`) |
| 背景係数 | 背景項数が多すぎる (`propose_data_preprocessing` の `background_terms` で検算する) |
| ほぼ全変数 | 段が実は収束していない (`require_convergence` を足す) / 相集合が間違っている (`check_phase_set`) |

- **`undetermined_exempt` は「決まっている」ではない。** 座標シフト (`dAx/dAy/dAz`) は
  そのサイクルでの**シフト量**で、収束するほど分母が 0 に近づくため比が構造的に発散する
  (よく決まっている座標ほど大きくなる = 向きが逆)。判定できないので別列に分けてある。
  座標の不確かさを見たいときは `cell_esd` や gpx の座標 esd を見ること。
- **凍結して消してはいけない。** 報告のあとに何をするかは ③ とユーザーの判断であって、
  ツールが黙って母数を削る対象ではない (提案 ≠ 適用)。

### どうしても凍結したいとき

| いつ使うか | キー | 効果 |
|---|---|---|
| 出版用に「決まらない変数を固定した最終値」が欲しい | `polish_frozen_undetermined` (要 `report_undetermined`) | 報告された変数を凍結して**もう 1 回**精密化し再報告 |
| 段が収束しない / 悪条件で進めない | `rescue_freeze_on_failure` | **未収束か `SVD0>0` のときだけ**最弱を 1 個凍結して再試行 |
| 上でも駄目・条件数が進行を妨げている | `prune_weak_vars_each_stage` | 受理された段のたびに永続凍結 (**最終手段**) |

**⚠ `polish_frozen_undetermined` を使ったら、その `final_rwp` は「一部の変数を凍結した fit」の
値である。** 拘束なしの run と同じ列に並べる前に `final_polish` (`applied` / `frozen` /
`rwp_before` → `rwp_after`) と `frozen_parameters` を必ず報告に含めること。

**⚠ `prune_weak_vars_each_stage` は不可逆なラチェットである。** 途中段階の大きな esd は
「決まらない」ではなく「まだ決まっていない」だけ (座標がずれた段階の Uiso など) で、そこで
凍結すると後段で本来決まるようになっても二度と解放されない。実測: 背景 6 項が S1 完了時に
全部凍り、`n_params` が S2 で 10 → 4 のまま最後まで走った (最終 Rwp も悪化)。
**まず `rescue_freeze_on_failure` を試すこと。**

## 格子や試料変位が暴走するとき (箱拘束 — 同じ `stability` 引数)

格子が桁で飛ぶ・試料変位が装置的にあり得ない値まで走る、といった発散は**数値的事故**であって
情報ではない。**装置・幾何パラメータにだけ**箱拘束を張って止められる:

```json
{"stability": {"bound_cell": 0.05, "bound_displacement": 5000.0, "bound_size_strain": true}}
```

| いつ使うか | キー | 効果 |
|---|---|---|
| 格子が初期値から大きく離れて発散する | `bound_cell` (相対幅, 例 0.05 = ±5%) | 逆格子成分 `A0,A1,A2` を初期値の ±X% に制限 (精密化の**後**に丸める。`Invalid metric tensor` のような計算中の発散は止まらない — そちらは自動のやり直し `cell_held=` を読む) |
| 試料変位が暴走して格子が変位を肩代わりする | `bound_displacement` (µm) | `Shift` / `DisplaceX,Y` を ±この値に制限 |
| Size/Mustrain が 0 や負へ抜けてピーク幅が発散する | `bound_size_strain` (+ `max_size`/`max_mustrain`) | 等方 Size/Mustrain に正値下限と**十分緩い**上限 |

**⚠ 占有率・Uiso・座標を拘束するキーは存在しない。意図的に作っていない。** 構造パラメータの
異常値は「モデルが間違っている」という**診断信号**である。実証: NaCuHCF の model5 は占有率が
Na>1 / O<0 に発散したこと自体が「Ow が必要」の決め手で、[0,1] に拘束していれば model5 は
「一見まとも」になり model6 と判別できなかった。**占有率や Uiso が非物理なら拘束するのではなく
モデルを疑い**、`mem-model-fix` skill へ引き継ぐこと。

**上限は物理的必要値を十分上回る値にする。** 低い上限は境界不安定を生み「偽の"改善せず"」を
作る (NaCuHCF: ADP の上限を上げたら ND Rwp 18.0→14.7%)。既定 (`max_size` 1e4 µm /
`max_mustrain` 1e5) は実在値を桁で上回っている — 締めるより先に、なぜそこまで走るのかを疑う。

**境界に当たったら握り潰さずに報告される**: `stages[*].note` の `bound_hits=N` と ledger の
`m7_stage_bound_hit` (変数名・どちら側・箱の値・理由)。境界到達は「箱が間違っている」か
「モデルが間違っている」かのどちらかなので、**当たったこと自体を所見として扱う**こと。

## restraint (bond/ChemComp) を実際に効かせる (`enable_restraints`)

**`bond_restraints` / `chem_comp_restraints` を渡しただけでは拘束は効かない。** この
バージョンの GSAS-II は headless (プログレスダイアログなし) では restraint の penalty を
最小二乗の目的関数から外すため、登録はされるが χ² に入らない。効かせるには:

```json
{"stability": {"enable_restraints": true, "report_undetermined": true}}
```

- **`report_undetermined` との併用が必須** (単独指定は error dict)。拘束は実質的に母数を
  増やすので、**何が決まらなかったかを見ないまま**回すことは認めていない。
  ⚠ 凍結 (`prune_weak_vars_each_stage`) を足す必要は**ない** — 拘束下で毎段凍結すると
  母数が不可逆に痩せる (実測: 背景 6 項が S1 で全部凍り n_params 10→4)。
- 効いているかは **同じ拘束をターゲット違いで 2 回回して結果が変わるか**で確かめる
  (変わらなければ効いていない)。

### 拘束を効かせたときに **どの Rwp を読むか**

GSAS が返す Rwp は penalty 込みの値になる (残差ベクトルに penalty が連結されるため)。
tsumugin は**データ項と penalty を分離**して返すので、読む列を間違えないこと:

| キー | 意味 | 使い道 |
|---|---|---|
| `final_rwp` / `stages[*].rwp` | **データ項のみの Rwp** | **これが出版値**。拘束の有無に関わらず「観測パターンへの合わなさ」だけを表す。拘束なしの run とそのまま比較してよい |
| `final_rwp_penalized` / `stages[*].rwp_penalized` | penalty 込みの GSAS 生値 (拘束なしなら `null`) | 最小二乗が実際に最小化している目的関数。**出版しない** |
| `final_restraint_penalty` | penalty の絶対量 (`RestraintSum`) | 重みが過大かの判断材料 |

- **段の受理/revert は `rwp` (データ項) で判定される。** 拘束は「引く力」であって適合の悪化では
  ないので、penalty の増減で段を revert してはならない (分離前は bond weight 1e5 で
  Rwp 3558 = **全段 revert** した)。
- **`final_rwp_penalized` − `final_rwp` が大きい = 拘束がモデルを強く引いている。** 拘束が
  データと争っている状態なので、`weight` を下げるか、そもそも拘束が正しいかを疑うこと。
- **`final_gof` は penalty 込みのまま**である (拘束付き精密化では拘束項を観測と自由度の
  双方に数えるのが慣行)。**これは分け忘れではなく警報として残してある** — 拘束がデータと
  争うと `final_rwp` が穏やかでも GOF が跳ねる (実測: 誤ったターゲット + weight 1e5 で
  `final_rwp` 33.07 に対し `final_gof` 1641.8)。**Rwp だけ見て「拘束は無害だった」と
  結論しないこと。**
- 分離の材料 (`rwp_data` / `rwp_penalized` / `restraint_sum`) は段ごとに ledger
  `m7_stage_restraint_split` にも残る。

## 構造改訂が要るとき → `mem-model-fix` skill

Rwp は収束したが **物理妥当性 fail・占有率発散・構造の誤りが疑われる**とき、残差だけでは「どこを
どう直すか」が一意に決まらない。**MEM (電子/核密度) で未モデル散乱を空間的に可視化して構造を修正
する** `mem-model-fix` skill (`plugins/tsumugin/skills/mem-model-fix/SKILL.md`, `/mem-fix`) へ引き継ぐ。
MCP `mem_density` → `propose_structure_revisions` → `edit_cif` → `refine_with_revisions` を駆動し、
欠損原子/分割サイト/占有率誤り/水素を判断する (構造編集はユーザー承認・Rwp 改善∧妥当性維持で受理)。
