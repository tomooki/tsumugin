---
name: issue-work
description: トリアージ済の GitHub Issue を 1 件受け取り、実地確認 → TDD → 自己レビュー → PR まで進める自動処理ループの 1 周回。ゲート級 (gate:fast / gate:gsas / gate:bench / gate:human) で受け入れ条件と実行系を切り替え、「テストが green なので完了」型の無言成功を 3 つの検出器 (ゼロ差分 / red→green 実測 / 変異証明) で殺す。マージと close は §8.6 の条件を満たしたときだけ行い、main への直接の push と外部への発信はしない。設計は docs/design/issue-auto-loop/architecture.md。
allowed-tools: Bash, Read, Write, Edit, Grep, Glob, Skill
---

# issue-work — Issue 自動処理ループの 1 周回 (③ 実行層)

引数: `/issue-work <issue番号> [--dry-run]`

`--dry-run` のとき: **S1 までで止まり、計画レポートをローカルに書くだけ**。
ブランチも PR も作らず、GitHub へ 1 バイトも書かない。段 0 の既定はこちら。

設計の正: `docs/design/issue-auto-loop/architecture.md`。
本 skill が実行可能な指示であることは、その設計の §4 (段構成) の写像である。
**手順書の誤りは実装バグと同等に有害** — ② に無い操作をここに書かない。

---

## 0. この周回が守る唯一のこと

**「失敗しているのに完走して見える」を作らない。**

本リポジトリは同型の欠陥を実際に 2 回踏んでいる — GSAS-II の `Refine` が失敗を戻り値で返すのに
`G2Project.refine` がそれを捨てていた件と、`tc.exe` が INP 構文エラーでも終了コード 0 を返す件。
**自律ループにも同じ穴が開く**: 差分ゼロで「直しました」と言う周回、既に green だったテストを
足して「テストを追加しました」と言う周回、変異させても落ちないガードを置く周回。
どれも最終報告だけ見ると成功に見える。§4 の検出器はこのために在る。

---

## 1. ゲート級を読む (S0)

Issue のラベルから gate を決める。**gate が無い Issue には着手しない** (未トリアージ)。

| ラベル | 受け入れ条件 | 実行系 | 到達点 |
|---|---|---|---|
| `gate:fast` | `ruff` + `pytest -m "not gsas"` + §4 の証明 3 種 (+ **`frontend/` を触ったときだけ** oxlint/vitest/build) | どこでも | PR 作成 |
| `gate:gsas` | 上記 + 該当 `-m gsas` サブセット green | **ローカルのみ** | PR 作成 |
| `gate:bench` | 上記 + ベンチ再測定表 | **ローカルのみ** | PR 作成 (前後の再測定表を必ず付ける) |
| `gate:human` | — | — | **着手しない**。調査メモのみ |

```bash
gh issue view <N> --json number,title,body,labels,comments
```

⚠ `gate:gsas` を GitHub Actions の runner で回さない。runner に GSAS-II も TOPAS も実データも無く、
fast tier だけが green になって**「完了」と報告する周回**になる。これが §0 そのもの。

---

## 2. 実地確認 — 本文を信じない (S1)

**Issue 本文の主張を、コードに当ててから着手する。** 実例が既にある
(`docs/tasks/issue-triage/2026-08-19-triage.md` §3):

- **#200** は「① が返さない」と読めるが実際は ① は返しており、**② の露出ギャップ**だった。
  本文どおり ① にフィールドを足すと**不要な二重実装**になる。
- **#189** の「`is None` 判定にする」は、既定値が `()` で `None` になる経路が無いため
  そのままでは直らず、**「全レシピで Uiso が一切解放されない」逆向きの沈黙誤り**を作る。

やること:

1. 本文が名指ししている関数・行を `grep -n` / `sed -n` で**実際に開く**。
2. 主張ごとに `path:line` の根拠を書く。「たぶんそう」は根拠ではない。
3. 既に解決済でないかを確認する (呼び出し元の有無だけで判定しない — #70 が
   「実装済に見えるが要求している結線は未着手」の実例)。

**判定**:

| 確認結果 | 次 | ラベル |
|---|---|---|
| 本文どおり | S2 へ | (そのまま) |
| 既に解決済 | **実装しない**。要求をすべて満たすコードとテストを確かめ、根拠をコメントして close (§8.6)。一部だけなら残りを書く | close なら `loop:*` を外す / 一部なら `loop:blocked` |
| 本文の指示だと壊れる | **実装しない**。何がどう壊れるかを証跡に書く | `loop:blocked` |
| 主張が確認できない (再現手順が無い等) | **実装しない**。何が足りないかを書く | `loop:blocked` |

⚠ **止まるときは必ずラベルを進めること。** 起動時に `loop:queued` は既に外れ
`loop:in-progress` が付いているので、**何もせず終了すると Issue は永久に in-progress に
なる** — キューからも外れ `loop:review` にも進まないため、判定が正しくても**人間の目に
留まらない**。

```bash
gh issue edit <N> --add-label loop:blocked --remove-label loop:in-progress
```

`--dry-run` はここで終わり。レポートを `scratchpad/issue-loop/<N>-plan.md` に書く。

---

## 3. TDD (S2 → S3)

**S2 赤** — 失敗するテストを先に書き、**実行して落ちることを実測する**。

```bash
uv run pytest tests/<新テスト> -x
```

- 出力 (失敗行) を証跡にそのまま貼る。**「落ちるはず」は証拠ではない。**
- ここで**通ってしまったら停止**する。そのテストは何も守っていない。
  「バグを直した」と言いながら追加したテストが最初から green なのは、
  修正対象が存在しないか、テストが対象を突いていないかのどちらか。

**S3 緑** — 最小実装。テストなしの実装コミットは禁止 (CLAUDE.md)。

---

## 4. 無言成功の検出器 (S4 / 必須)

### (1) ゼロ差分検出

```bash
git diff --stat main...HEAD
```

`src/` に差分が無いのに「バグを直した」と報告する周回は**失敗として扱う**。
テストファイルだけの差分も同様 (仕様変更でない限り)。

### (2) red→green の実測 — S2 で済ませてある

### (3) 変異証明 (ガード系テストを足したとき **必ず**)

CLAUDE.md の恒久規則: **落ちないガードは無いより悪い**。

```bash
# 1. 直した src を逆向きに変異させる (修正前の挙動へ戻す)
#    2. 新しいテストを走らせる → **落ちなければ停止**
uv run pytest tests/<新テスト> -x
# 3. 変異を revert
git checkout -- src/tsumugin/<変異させたファイル>
```

変異させても通るガードは**置かない**。証跡に「変異内容」と「落ちたこと」を書く。

---

## 5. 露出確認 (S5)

`src/tsumugin/**` に**公開シンボルが増えた**なら、CLAUDE.md の ★ 不変条件が発動する:

1. ② MCP ツール (または既存ツールの JSON 引数) から到達できるか
2. ③ の手順書 (`plugins/tsumugin/skills/*/SKILL.md`) に「いつ使うか」があるか
3. 露出しないと決めたなら**理由付きで宣言**したか (黙って未露出にしない)

機械強制がある:

```bash
uv run pytest tests/test_layer_coverage.py
```

**完了の定義は「テストが green」ではなく「③ が実際に呼べる」。**
callable 引数だけの経路は不可 (③ は JSON しか送れない)。

---

## 6. ゲート実行 (S6)

```bash
uv run ruff check src tests
uv run pytest -m "not gsas and not agent"
```

`gate:gsas` は加えて**該当サブセット**を回す (フルの `-m gsas` は ~50 分。PR 直前の 1 回だけ):

```bash
uv run pytest -m gsas -k "<関係するテスト>"
```

`gate:bench` は加えてベンチ再測定 (`tools/bench_recipes.py`)。結果は `*/results/` (gitignore) へ。

落ちたら S3 へ戻る。**戻れるのは 2 回まで。** 3 回目は `loop:blocked` にして人間へ渡す。

### ⚠ ローカル実行の 3 つの罠 (踏むと周回が静かに無意味になる)

- **worktree の editable install シャドウ** (ローカルの `--worktree` 実行のときだけ。GitHub
  Actions の runner は通常の checkout なので該当しない) — editable install は **main の `src`**
  を指す。worktree でテストを回すと**別のソースを検証してしまう**。必ず:
  ```powershell
  $env:PYTHONPATH = "$PWD\src"
  ```
- **パイプが終了コードを潰す** (PowerShell / bash 双方で実測) — `pytest | tee log` は
  **成否を偽陰性化する**。素で実行し、終了コードを別途記録する。
- **`git add -A` 厳禁** — `scratchpad/` は gitignore だが**追跡済みの `.py` がある**。
  変更ファイルを**明示列挙**して add する。

---

## 7. 自己レビュー (S7)

`/code-review` を**新規指摘が出なくなるまで**回す (CLAUDE.md の既定運用)。
MEDIUM/LOW も直す。見送るのは明確な誤検出か、**理由を添えた意図的な設計判断**のみ。
3 周しても新規指摘が続くなら人間へ渡す (収束していない = まだ設計が定まっていない兆候)。

---

## 8. 提出 (S8)

1. ブランチ `auto/issue-<N>` に明示列挙で add してコミット
2. PR を作る (`gh pr create`)。本文に §9 の証跡を入れる
3. Issue にラベル遷移 `loop:in-progress` → `loop:review`

4. §8.6 の条件を満たしたらマージする

**やらないこと**: `main` への直接の push / force push / `loop:*` 以外のラベルの剥がし。

**どの終わり方でも `loop:in-progress` のまま終了しない** — 提出したなら `loop:review`、
止まったなら `loop:blocked`。どちらでもない終了は「誰も気づかない完了」になる。

---

## 8.5 クラウドのスレッドで回すとき (claude.ai のプロジェクト)

設計は `architecture.md` §5.4。上の手順と違うのは次の点だけ。

- **`gh issue` / `gh pr` は使えない** (GraphQL が拒否される)。REST で行う:
  ```bash
  R=repos/tomooki/tsumugin
  gh api $R/issues/<N>; gh api $R/issues/<N>/comments
  gh api -X POST $R/issues/<N>/labels -f 'labels[]=loop:in-progress'
  gh api -X DELETE $R/issues/<N>/labels/loop:queued
  gh api -X POST $R/pulls -f title=... -f head=<ブランチ> -f base=main -F draft=true -F body=@<本文ファイル>
  ```
- **ブランチはスレッドに割り当てられたもの** (`claude/...`) を使う。`auto/issue-<N>` は使わない。
  二重着手は「Issue 番号に触れている open な PR が無いこと」と `loop:in-progress` で防ぐ。
- worktree と `PYTHONPATH` の罠は該当しない (通常の clone)。
- PR は **draft** で出し、CI が green になってから ready にする。マージは `gh api -X PUT $R/pulls/<PR>/merge`。

---

## 8.6 マージと close の条件

2026-12-30 に所有者が、マージと close を自動で行ってよいと決めた。**自分の周回で作った PR** を、
次をすべて満たすときに merge commit でマージする (`merge_method=merge`、確認した head の `sha` を指定)。

1. 現在の head で CI の 3 ジョブ (ruff / pytest / frontend) がすべて success。main と衝突が無く、
   main が進んでいれば取り込んで CI をやり直した。
2. `/code-review` の未対応の指摘と、人の未解決のコメント・変更要求が無い。
3. この PR の主張に必要な検証が**実際に走った** (skip は数えない)。実 GSAS-II / TOPAS / 実データが
   要るのに走らせられなかったなら、マージせず `loop:review` にして必要な確認を書く。
4. 解析結果の数値が動く既定・仕様書・ベンチ基準・CI 設定を変えるときは、**周回を担当する Claude 本体が
   判断する** (サブエージェントに任せない)。基本は進めてよい。PR 本文の「判断」の節に、何を変えたか、
   根拠、変更前後の数値 (ベンチの再測定) を書く。次のどれかに当たるときだけ `loop:review` にして人に聞く:
   - 妥当な案が複数あり、選び方で解析の結論や仕様の意味が変わる
   - 一部のデータで悪化し、改善との釣り合いを根拠で決められない
   - 失敗を通すために、合格基準・検査・テストを緩めることになる
   - 外部の利用者から見て互換性が壊れる

**いつも人に聞くもの**: `gate:human` と `needs-decision` の Issue、リリースと PyPI への公開、第三者への投稿。
GitHub の保護ルールに止められたら回避しない。

マージ後は Issue の close を確認して `loop:*` を外し、main の CI が落ちたら直す PR を出してすぐ報告する。
**close してよいのは、要求をすべて満たすコードとそれを守るテストを確かめた Issue だけ**。根拠をコメントする。

---

## 8.7 ロードマップの項目を進めるとき

`docs/ROADMAP.md` の上から、着手できる最初の項目を選ぶ。1 回に進めるのは **1 PR に収まる 1 切片**だけ。

1. Issue に「実装計画」のコメントが無ければ、先に書く。仕様の該当箇所と既存の部品を読み、切片のチェックリスト
   (それぞれ単独でマージでき、テストで受け入れを示せる大きさ。目安は差分 500 行以内) にする。
   設計の判断が要るなら `docs/design/` に短い設計文書を作り、それを 1 切片目とする。
2. 未完了の最初の切片を §3 以降の手順で実装する。① だけ作って終わらず、② と ③ の露出も切片に含める。
3. PR の本文は、最後の切片だけ `Closes #<N>`、途中は `Refs #<N>` と書く。
4. マージしたら計画のチェックを付け、Issue の `loop:in-progress` を外す。最後の切片なら ROADMAP の行を消す
   (その PR に含める)。
5. 計画どおりに進まないと分かったら、計画のコメントを直して理由を残す。

---

## 8.8 PC で回すとき (実 GSAS-II / TOPAS)

PC (Windows) には GSAS-II、TOPAS (`tc.exe`)、実データがある。デスクトップアプリの
定期タスク `tsumugin-pc-loop` が PC の上で直接 `gate:gsas` と `gate:bench` を進める (クラウドの定期タスクから
Remote Control でつなぐと、毎回人の許可が要るため)。クラウドのスレッドが PC を使うときも同じ規則に従い、
つながらなければ何もせず終わる (クラウドで代用しない)。

1. **メインの作業ツリーを触らない**。checkout / stash / clean / `uv sync` をしない。周回ごとに worktree を作る:
   ```powershell
   git fetch origin main
   $f = "$env:TEMP\pc_worktree.ps1"; git show origin/main:tools/pc_worktree.ps1 > $f
   powershell -ExecutionPolicy Bypass -File $f -Name issue-<N>
   ```
   `-Remove` はブランチを残す。同じ名前で作り直すと、マージ済みなら最新の `origin/main` から始まる。
   未マージの commit があれば消さずにそこから続け、`RESUMED` と表示する。その場合は中身を確かめ、
   `origin/main` をマージしてから進める。
2. テストはメインの `.venv` の python を使い、`$env:PYTHONPATH = "<worktree>\src"` を必ず設定する。
   `python -c "import tsumugin; print(tsumugin.__file__)"` が worktree を指すことを最初に確かめる。
   依存関係を変える Issue はこの経路では扱わない (共有の `.venv` を変えてしまう)。
3. `OMP_NUM_THREADS=1`、`-rs` 付きで関係するテストを走らせる。**実データが無くて skip されても終了コードは 0**。
   関係するテストが skip されたら「未検証」であり、§8.6-3 によりマージしない。
4. PR の前に `-m gsas` を 1 回通す (全件は約 50 分)。`gate:bench` は変更前後の再測定表を付ける。
5. **TOPAS のテストは同時に 1 本だけ**。`Sg` フォルダを共有しているため、並行実行と強制終了は壊すおそれがある。
   `tc.exe` や他の解析が動いていたら、止めずに終わるのを待つか、その回をやめる。
6. コピーされるのは公開チュートリアルのデータだけ。未公開データが要る検証は、値を PR や Issue に書かない。
7. push は宛先を明示する: `git push origin HEAD:refs/heads/<ブランチ名>`。作ったブランチの追跡先は
   `origin/main` なので、宛先を省かない。
8. 終わったら、worktree に入ったことのないシェルから `-Remove` で片付ける。精密化の成果物 (.gpx など) や
   未コミットのものが残っていると拒否される。残す成果物は先に外へ移し、判断できなければ消さずに報告する。

---

## 9. 証跡の書式 (固定)

Issue コメントと PR 本文に、この形で**必ず**残す。空欄を作らない。

~~~markdown
## 自動周回 <日付> — Issue #<N> (gate:<級>)

**S1 実地確認**: <本文どおり / 既に解決済 / 本文の指示だと壊れる / 確認できない>
- <主張1> → `path:line` <確認結果>

**S2 red**: `<テスト名>` を base で実行 → 失敗を確認
```
<失敗出力の要点>
```

**S4 変異証明**: <変異内容> → 新テストが落ちることを確認 / (ガード追加なし)

**S5 露出**: <② ツール名 / ③ SKILL.md の該当節 / 非露出と理由 / 公開シンボル追加なし>

**S6 ゲート**: ruff ✓ / fast tier ✓ / `-m gsas -k <...>` ✓ / (bench 表)

**S7 自己レビュー**: <周回数> 周で新規指摘なし。見送り: <指摘と理由 / なし>

**判断**: <§8.6-4 に当たる変更の内容・根拠・前後の数値 / 該当なし>

**やらなかったこと**: <スコープ外に落としたものと理由。無ければ「なし」>
~~~

**「やらなかったこと」を空にしない。** 部分的にしか直せなかったなら、
そう書いて残りを Issue に残す — 黙って縮小するのは人間の判断を奪う。

---

## 10. ハード境界 (どの周回でも越えない)

- **`main` に直接 push しない。マージと close は §8.6 の条件を満たしたときだけ。**
- **第三者への発信をしない** — upstream への報告 (#136)、外部 DB への取得 (#10) は
  下書きまで。投稿・取得は人間が行う。
- **`docs/benchmark/` 配下のデータを追加・変更しない** (public repo の由来規約)。
  `tests/test_docs_provenance.py` が fast tier で強制する。
- **未公開データ由来の数値を PR 本文・コメントに書かない。**
- **`loop:*` 以外のラベルを触らない** — 優先度・領域・ゲートはトリアージの結果であって
  周回の判断対象ではない (人間 / 一次トリアージのルーティン、`architecture.md` §9.1)。
- **失敗したら 1 回で `loop:blocked` + 理由コメント。自動で再試行しない。**
  試行回数を数える仕組みは無いので、「N 回までは自動再試行」と振る舞ってはならない
  (数えられないものを数えたことにするのが、失敗が伝わらないまま回り続ける最悪の形)。
  再開は人間が `loop:blocked` を外して `loop:queued` を付け直す明示的な操作。
  ※ §6 の「戻れるのは 2 回まで」は**この周回の中**の S6 リトライであって別物。
