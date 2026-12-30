# Tsumugin — エージェント向けの共通ルール

粉末回折の多仮説・自動 Rietveld 解析。仕様は `docs/tsumugin_spec_v0.3.md`、概要は `README.md`。
このファイルは **public** で、クラウドのスレッドも読む。個人の環境や未公開データの話は、
追跡していないルートの `CLAUDE.md` に書く。

## コマンド

```bash
uv sync --all-extras --frozen                    # 必ず --all-extras (欠けると workbench/mp 系が大量 fail する)
uv run ruff check src tests                      # ruff はピン版を使う (uvx は使わない)
uv run pytest -m "not gsas and not agent"        # fast tier、約 100 秒。CI と同じ
bash tools/setup_gsas_cloud.sh                   # Linux で実 GSAS-II を使うとき
```

frontend を触ったときだけ: `cd frontend && npm install && npm run lint && npm test && npm run build`

## 壊してはいけないこと

- **① コア / ② MCP / ③ skill の 3 層**。① に公開機能を足したら、② から JSON で呼べて ③ に「いつ使うか」が
  あるようにする。露出しないなら理由を宣言する (`tests/test_layer_coverage.py` が強制)。
- コアの import は numpy だけ。他の依存は遅延 import し、無ければ名前付きエラーへ縮退する。
- ② のツールは例外を送出しない。`{"error", "error_type"}` を返す。空や不正な入力を「正常」と答えない。
- 精密化バックエンドの失敗は例外ではなく `chi2=inf` の結果にする。非有限値を JSON や BIC に漏らさない。
- `chi2` / `rwp` の意味はバックエンド間で揃える。相数は Rwp ではなく BIC と物理妥当性で決める。
- 精密化の成果物 (.gpx など) は全解析で保存する。一時フォルダで捨てない。
- ledger と Snapshot は追記だけ。破壊的操作の API を作らない。モデルは frozen dataclass。
- **黙って何もしない・黙って間違うのが最悪の欠陥**。無視した指定、動かなかった段、未知の値は必ず表に出す。

## 作業の作法

- Issue の本文は間違っていることがある。コードで確かめてから着手する。
- テストを先に書き、修正前に落ちることを実行して確かめる。ガードは実装を逆に変異させて落ちることも確かめる。
- **skip は合格ではない**。`-m gsas` は `-rs` を付け、関係するテストが走ったかを確認する。
- テストをパイプに流さない (`pytest | tee` は終了コードを潰す)。
- `git add -A` は使わない。変更したファイルを列挙する。
- 未公開データの数値をリポジトリ・PR・Issue に書かない (`docs/benchmark/README.md` の規約)。
- 妥当性ゲートや既定レシピなど**結果の数値が動く既定**を変えるときは、変更前後の数値と根拠を PR に書く。
  人に聞くかどうかの基準と、マージの条件は `/issue-work` §8.6。
- 新規機能の順番は `docs/ROADMAP.md`。
- Issue を自動で進める手順は `/issue-work`、その設計は `docs/design/issue-auto-loop/architecture.md`。
