# ADR-0002: プラグインの入口の名前と、手順書 (SKILL.md) の分量

**作成日**: 2026-12-31
**ステータス**: Accepted
**関連**: Issue #119 (スキル監査の残課題)
**強制**: `tests/test_plugin_entry_points.py`

## 背景

- command 7 件のうち 3 件は、起動する skill と名前が違う
  (`insitu-analyze` → `insitu`、`joint-analyze` → `joint`、`mem-fix` → `mem-model-fix`)。
- SKILL.md には、原則を短く書いたものと、実測の経緯を長く書いたものが混ざっている。
  2026-12-31 の行数は `analyze` 930、`insitu` 802、`operando-diagnose` 425、ほか 5 件は 106〜160。

## 決定

### 1. 既存の command は改名しない

Claude Code は skill も `/tsumugin:<skill 名>` として登録する。Claude Code 2.1.358 にこのプラグインを
読み込ませ、`/tsumugin:insitu` と `/tsumugin:insitu-analyze` を含む 3 組とも、両方の名前が登録されることを
確かめた。skill 名での起動は既にできるので、改名しても得るものは無く、今の名前を使っている人の手順だけが壊れる。

- README の表に skill 名を主、違う名前の command を別名として載せる。
- 新しく command を作るときは skill と同じ名前にする。command は無くてもよい (`instrument` には無い)。

### 2. 手順書は「原則を短く」を標準とし、500 行以内にする

- SKILL.md には、手順、判断の基準、守らないと解析を誤る警告を書く。警告の根拠は 1〜2 文で添える。
- 実測の経緯や詳しい表は `references/` の別ファイルに分け、いつ読むかを SKILL.md に書く。
- 上限は Claude Code の公式文書の推奨
  (「Keep `SKILL.md` under 500 lines」、<https://code.claude.com/docs/en/skills>) に合わせた。
- `analyze` と `insitu` は既に超えているので例外として宣言する。この決定では分割しない。
  安全上重要な文言を多くのテストが固定しており、内容を確かめながら別に進める必要がある。

## 採らなかった案

- **command を skill 名に揃える**: 上のとおり、互換性を壊すだけで得るものが無い。
- **長い実測の記述を標準にする**: skill を起動するたびに全文が文脈に載る。経緯は必要なときに読めればよい。
