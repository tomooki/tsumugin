---
name: hypothesis-search
description: 多仮説の相同定・裁定を進める (③ 判断層)。MCP ツール (submit_analysis / list_hypotheses / compare_hypotheses / diff_hypotheses / propose_discriminating_measurements / accept_hypothesis / revert / export_gpx / list_review_queue / resolve_review_item) を駆動し、候補相集合から仮説を木探索・evidence (BIC) でランキングし、化学的妥当性 (chem_context) で非物理な相を降格し、僅差競合には判別測定 (OED) を情報利得順に提案し、エスカレーション有無を確認した上で最終選択を承認境界付きで確定して gpx に書き出す。降格は除外でなく確率補正であり、判別測定・最終採択・レビュー項目の解決はユーザー承認を挟む。
---

# tsumugin: Agentic 多仮説 相同定・裁定 (③ 判断層)

あなた (Claude) が**判断者 ③** として、未知試料の候補相集合から仮説を立て、evidence で裁定し、
僅差なら追加測定を提案し、最終選択を確定する M4 フローを駆動する。**相の物質としての妥当性
(化学) と、測定計画 (OED) を人間の判断と噛み合わせる**のが要点。

系列 (operando/温度) は `insitu`/`operando-diagnose`、単一フレーム精密化は `analyze`、未知パターン
からの相同定候補生成は `identify_phases`/`identify_pattern` (analyze skill 手順 1) を併用する。

## 使う MCP ツール (②)

| ツール | 役割 | 入出力 |
|---|---|---|
| `submit_analysis` | 探索+裁定 | 観測 (2θ/intensity) + 候補相集合 → 精密化 → evidence ランキング + `escalations` (以降のツールが使う結果を確立) |
| `list_hypotheses` | 一覧 | session の探索結果 → ranked/unknown_phase_flag/未マッチ/はっきりしない山 |
| `compare_hypotheses` | 裁定 (+化学降格) | hypothesis_ids (+ `chem_context`) → evidence/確率/close_competitor。`chem_context` で非物理相を**降格** |
| `diff_hypotheses` | 2 仮説の違い | hypothesis_a + hypothesis_b → フィット・evidence・相・格子・残差 (2θ の区間)・basin の差 (再精密化しない) |
| `propose_discriminating_measurements` | 測定計画 (OED) | (session) → 僅差競合を判別する測定を**情報利得順**に提案 (非破壊・提案のみ) |
| `accept_hypothesis` | 最終選択 | hypothesis_id + by (agent/human) → 採択。応答の `escalations` も見る (Issue #125) |
| `list_review_queue` | 確認事項の一覧 | (include_resolved) → 未解決 (既定) or 全件の ReviewItem 一覧 (投入時に自動で積まれる) |
| `resolve_review_item` | 確認事項の解決記録 | item_id + note → 解決済みへ状態遷移 (追記型・削除しない) |
| `revert` | 取消 | hypothesis_id → 採択を superseded 化 (追記型・削除しない) |
| `export_gpx` | 書き出し | hypothesis_id + path → 採択相を GSAS-II .gpx に |

②は判断しない・返すだけ。裁定と承認はあなた/ユーザーがする。

## 手順

### 1. 探索を投入する

`submit_analysis(two_theta, intensity, candidate_phase_sets)` を呼ぶ。候補相集合は
`identify_phases`/`identify_pattern` の同定結果や既知相から、**相集合の列**として組む
(単相の候補も `[相]` と 1 段入れ子にする)。

```json
[[{"phase_ref": "NaCl", "structure_ref": "cif/NaCl.cif", "lattice": {"a": 5.64, "b": 5.64, "c": 5.64}}],
 [{"phase_ref": "KCl", "structure_ref": "cif/KCl.cif", "lattice": {"a": 6.29, "b": 6.29, "c": 6.29}}]]
```

- **`structure_ref` (CIF パス) を必ず付ける**。無い相は仮の構造で計算され、順位は出るが強度が
  合わない。`warnings` に「仮の構造」と出たら、その順位で同定しない。
- GSAS-II / TOPAS が使うのは CIF と `lattice` の a/b/c だけ。角度と占有率は CIF のものを使うので、
  占有率の違う仮説を比べるときは占有率を変えた CIF を渡す (`occupancies` を書いても効かない)。
- **生の計数を、背景を引かずに渡す**。背景は相と一緒に合わせる (`background_terms` 項の多項式、既定 6)。引いてから
  渡すと計数の重みが失われる。引き終えたデータしか無いときだけ `background_terms: 0` にする。起伏の大きい背景で
  Rwp が下がらなければ 10 前後に増やして投入し直す。応答の `background_terms` が 0 なら背景は合わせていない
  (60 点未満のデータ。TOPAS は定数だけを合わせ、この指定は `error` になる)。
- **この経路の Rwp は順位付け用で、絶対値で相の正否を決めない**。線幅などは合わせないので正しい相でも 20 % 前後に
  なることがあり、逆に背景が高いと (`warnings` に出る) 間違った相でも小さく出る。当てはまりは `auto_rietveld` で確かめる。
- `warnings` に「スケールが 0 まで下がりました」と出た相は、データに無いか、初期の格子が離れすぎている。格子が疑わしければ
  直して投入し直し、消えたことだけを根拠に相を棄却しない。
- 最大値を 1 に規格化した強度では仮説の差がほとんど出ない (`close_competitor` になりやすい)。計数で渡す。
- **Kα2 を含む実験室 X 線データでは `kalpha2` を付ける** (Cu なら `{}`、他の管球は
  `{"wavelength_ratio": λ2/λ1}` が必須。Mo なら約 1.00604)。付けないと Kα2 の山が「説明できないピーク」に数えられる。
  Kα2 除去済み・放射光・中性子のデータには付けない (同じ位置の本物の未知相を見落とす)。使うのは未知相の判定だけで、
  精密化は単一波長のまま。Cu の波長で付け忘れが疑われるときは `warnings` に出る。
- 雑音の揺れや隣の線の肩と区別できない山は未知相の判定に数えず、`list_hypotheses` の
  `indistinct_observed` に載る。ピーク強度が数百カウント以下で背景も高いデータでは、なお雑音が
  `unmatched_observed` に入ることも、弱い不純物が `indistinct_observed` に落ちることもある。
  弱い計算線や Kα2 とみなして数えなかったピークは `loosely_explained_observed` に載る。そこに不純物が重なって
  いても区別できない。不純物が疑わしいときは 3 つとも見る。
- 2θ の間隔が途中で変わるデータでは、粗い区間の不純物を見落とすことがある (`warnings` に出る)。
- `unknown_phase` は、全仮説の Rwp が 30 % を超えたときにも立つ。`unmatched_observed` が空なら、説明できない
  ピークがあるのではなく Rwp が高いだけ (`all_high_r` と同じ理由)。初期の格子のずれ、背景の項数、線幅を疑う。
- 2θ は昇順で渡す。空の相集合・知らないキーは `error` になる。
- 1 回に 1 パターン。複数ヒストグラム (X 線 + 中性子など) の同時精密化は `joint` skill を使う
  (`histograms` を渡すと `error` になる)。
- 結果はサーバが保持し、以降のツールはそれを使う。**もう一度投入すると前の結果は置き換わる**。
  2 回目以降の仮説 id は `s2-hyp-0000` の形になる。
- `warnings` に「精密化に失敗」と出た仮説は比べられておらず、採択もできない。段が「取り消され」た仮説は
  括弧内の段の名前を見る。`scale_bg` / `lattice_zero` なら比べられていないので、残りの仮説の確率で決めない。
  それ以外の段 (`adp` など) は、その変数が動いていないだけで順位は読める。
- 応答の `escalations` が空でなければ手順 4 へ。

### 2. 裁定する — **化学的妥当性で降格する** (chem_context)

`compare_hypotheses(hypothesis_ids, chem_context=...)` で evidence (BIC) と確率を読む。
`unknown_ids` は今回の投入に無い id、`failed_ids` は精密化に失敗した id で、どちらも比べられていない。

**`chem_context` を渡すと非物理な相を降格できる** (FR-412)。例: 大気合成で単体アルカリ金属
(Li/Na/K) が候補にあると、それは酸化してしまうので非妥当 → 確率を下げる。

```json
{"atmosphere": "air",
 "phase_compositions": {"Na": {"formula": "Na", "element_system": ["Na"]},
                        "NaCl": {"formula": "NaCl", "element_system": ["Na","Cl"]}}}
```

- **相の組成 (formula/element_system) は ③ が供給する**。Hypothesis の相は phase_ref 文字列しか
  持たず組成を運ばないため、`identify_phases`/`identify_pattern` の `formula` を
  `phase_compositions` に入れる。**未供給の相は降格が静かに効かない**ので、降格を効かせたい相は
  必ず組成を渡す。
- **降格は除外ではない (Dara 教訓)**。低スコア相・仮説も `compared` に残り件数は不変。
  「化学的に不自然だから確率を下げる」だけで、候補から消しはしない。最終判断は evidence と化学の
  両方を見て ③ が下す。`chem_demotion_applied` で降格を配線したかを確認する。

### 2b. 順位の理由を確かめる (`diff_hypotheses`)

`diff_hypotheses(hypothesis_a, hypothesis_b)` で、2 つの仮説の何が違うかを見る。**採択の前に 1 位と 2 位を比べる**。
相を 1 つ足した仮説が勝ったときと、僅差 (`close_competitor`) のときは必ず見て、違いをユーザーに示す。差はすべて b - a。

- `residual.regions` は当てはまりの差が大きい 2θ の区間 (差の大きい順、最大 8 つ)。`covered` は差の全体のうち
  これらの区間が占める割合で、小さければ差は広い範囲に散らばっている (背景や全体の強度の違い)。`net_unexplained` は
  正なら説明できていない強度が残り、負なら観測に無い強度を計算している。**a と b の値を比べて読む** — 線幅を合わせて
  いないので、正しい相でも 0 にはならない。足した相の線がある区間で改善していなければ、その相は別の誤差 (背景、線幅、
  格子のずれ) を吸収しているだけかもしれない。
- `phases.common` の `delta` は同じ名前の相の格子の差 (長さと体積は %、角度は度)。`sigma` が空の側は誤差を推定できて
  おらず、格子が初期値のままのこともあるので、差を根拠にしない。`same_structure_ref` が false なら CIF が違う。
  `vanished` の相の格子は意味を持たない (`delta` は null)。`vanished` が null なら判定できていない (TOPAS) ので、
  `scale` が極端に小さくないかを見る。`scale` は 1 つの仮説の中の相どうしの比だけに意味があり、a と b の値を直接比べない。
- `evidence.better` は良い方の id。`n_params` の差も見て、母数の少なさだけで勝っていないか確かめる。化学的妥当性の
  降格は入っていない (手順 2 の結果と合わせて判断する)。
- `basin.same_basin` が true なら、初期値が違っても同じ解に落ちている。別の仮説として数えない。`multistart_a` / `_b` が
  null なのは、この経路では初期値を振った確認をしていないため。「大域最適を確かめた」とは言わない。
- `residual.regions` が空、`basin.same_basin` が null のときは `note` の理由を読む。「実質同じ」と書いてあるとき以外は
  調べられていないので、「差が無い」と読まない。

### 3. 僅差なら判別測定を提案する (OED)

`compare_hypotheses` で `close_competitor=True` の仮説が複数あり evidence で決着しないとき、
`propose_discriminating_measurements(close_threshold=...)` を呼ぶ。**僅差競合を最もよく分離する
追加測定を情報利得順に提案**する (例: 中性子回折の追加・特定温度点)。

- **提案のみ・非破壊**。測定の実行やデータ変更はしない。`proposals[].rationale` と
  `estimated_information_gain` を読み、**どの測定を実施するかはユーザーに諮る**。
- 僅差競合が無ければ空提案 = 「evidence で既に決着」のシグナル。

### 4. エスカレーションを確認する — **accept 前に必ず見る** (Issue #125)

`accept_hypothesis` を呼ぶ**前**に `list_hypotheses` の応答に含まれる `escalations` を見る。

- `escalations` は `all_high_r` (全仮説が高 R) / `unknown_phase` (未知相フラグ) /
  `close_competitor` (僅差競合) / `guard_escalated` (段階解放ガード連続発動) の 4 条件で、
  空でなければ**人間が後追いで確認すべき事象が立っている**ことを意味する。
- **`escalations` が空でなければ自動 accept しない**。手順 2/3 (化学的妥当性の確認・判別測定)
  に戻るか、ユーザーに状況を提示して判断を仰ぐ。
- エスカレーションは**投入した時点で**確認待ちに積まれる (応答の `review_items` がその id)。
  `list_review_queue()` で未解決の項目を読み、`detail` (最有力の仮説、Rwp、説明できないピークの位置) を
  ユーザーに示す。最有力以外の仮説を採択すると、その仮説についての項目が加わる。
- 項目の `submission` が `current_submission` より小さければ、投入し直して置き換えた前の結果についての確認事項。
  自動では消えないので、投入し直しで解消したかをユーザーに伝え、解決の記録を仰ぐ。
- **`resolve_review_item(item_id, note=...)` は人間の裁定を記録する操作であり、agent が独断で
  呼んではならない**。ユーザーが実際に確認・裁定した後にのみ、その旨を伝えて呼ぶ。

### 5. 最終選択を確定する — **承認境界**

`accept_hypothesis(hypothesis_id, by=...)` で採択する。

- **human モードでは `by="agent"` の採択は拒否**され `{"status": "recommend_only"}` が返る
  (最終選択は人間が握る運用)。その場合は推奨理由を提示し、ユーザーに `by="human"` の採択を仰ぐ。
- agent モードなら自律採択できるが、**化学的に不自然な相を含む仮説・僅差で決着していない仮説・
  手順 4 の `escalations` が非空の仮説は採択せず、手順 2/3/4 に戻る**。
- 応答にも `escalations` が含まれる。accept 後であっても非空なら、確認事項を
  `list_review_queue`/`resolve_review_item` の手順 4 に従って扱う。
- 誤採択は `revert(hypothesis_id)` で取り消せる (追記型・履歴は消えない)。

### 6. 書き出す

`export_gpx(hypothesis_id, path)` で採択仮説の相を GSAS-II `.gpx` に書き出す。波長は精密化に使ったものになる
(応答の `wavelength`)。順位付けで合わせた背景は入らない (`warnings` に出る)。GSAS-II 未導入なら
`{"status": "error", "error": "gsas_unavailable"}` が返るので、その旨をユーザーに伝える。

## 権限境界

| 判断 | 決定論コア (自律) | ③ (あなた/ユーザー) |
|---|---|---|
| 木探索・evidence ランキング | ✅ 自律 | 監督 |
| 化学的妥当性の**降格** (chem_context) | ✅ 提案 (降格のみ・除外しない) | 組成を供給・最終判断 |
| 判別測定の**提案** (OED) | ✅ 情報利得順に提案 (非破壊) | どれを実施するか諮る |
| **最終採択** (accept) | 🟡 agent モードのみ自律 | ✅ human モードは承認必須 |
| エスカレーション**確認** (`escalations`/`list_review_queue`) | ✅ 検出・蓄積は自律 | 内容を読み判断は③ |
| レビュー項目の**解決記録** (`resolve_review_item`) | ❌ しない | ✅ 人間の裁定をあなたが記録する操作。agent 独断禁止 |
| 測定の実行・データ変更 | ❌ しない | ✅ 実験者が実施 |

**なぜ降格は除外でないか**: 化学ルールは経験則で、稀な準安定相・特殊雰囲気を誤って弾きうる。
候補を消すと evidence がそれを取り戻せない。降格 (確率補正) なら evidence が強ければ生き残る —
化学と回折の両方の証拠を統合する。

## 前提

- session を取るツール (`submit_analysis` / `identify_*`) は**呼び出しごとに波長を受けない**。
  MCP サーバ起動時の `TSUMUGIN_WAVELENGTH` (既定 Cu Kα1 = 1.5406 Å) で精密化する。放射光・中性子
  CW のデータでは、解析前にユーザーへ波長が設定済みか確認する (違うと別の波長のピーク位置で比べた
  ランキングが黙って出る)。
- `submit_analysis` で投入してから他ツールを呼ぶ (投入前は空応答か `no_search_result`)。結果は
  サーバの起動中だけ保持される。サーバを再起動したら投入し直す。
- `submit_analysis` / `list_hypotheses` の `warnings` には精密化バックエンドの警告も載る
  (同じ文は 1 回、値だけ違う同種の文は最初の 1 文 + `[同種の文 ほか N 件]`。joint 経路は探索と
  joint 検証精密化の両方の分)。
  「特殊位置への吸着を見送った …」は `structure_ref` の CIF の**多重度を保証できていない**記録 —
  理由 (対称操作ループ欠落・H-M 名の設定接尾辞など) を CIF 側で直してからランキングを読む。
- `export_gpx` は GSAS-II 導入が要る。未導入なら error dict。
- `chem_context` の降格を効かせるには相の組成 (formula/element_system) の供給が要る。
