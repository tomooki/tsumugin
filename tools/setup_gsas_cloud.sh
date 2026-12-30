#!/usr/bin/env bash
# Linux (クラウドスレッド) の .venv へ実 GSAS-II を入れる。約 10 秒。
#
# GSAS-II の開発者が配る conda パッケージ (ソース + Linux/py3.12/numpy2.2 のビルド済み
# バイナリ) を展開し、.pth で .venv に見せるだけ。conda 本体は要らない。
#
#   uv sync --all-extras --frozen && bash tools/setup_gsas_cloud.sh
#   OMP_NUM_THREADS=1 uv run --no-sync pytest -m gsas -rs -k "<関係するテスト>"
#
# ★ 実データが無いテストは skip される。**skip は合格ではない** — 必ず `-rs` を付けて、
#   関係するテストが本当に走ったかを見ること (docs/design/issue-auto-loop/architecture.md §5.4)。
set -euo pipefail

PKG="gsas2main-rhel-5852-py312_0"
SHA256="97bb5a367bd27126f7e8a31b8930222661384dfa15403ae5a05caa31fc3a9fea"
URL="https://conda.anaconda.org/briantoby/linux-64/${PKG}.conda"

repo="$(cd "$(dirname "$0")/.." && pwd)"
dest="${TSUMUGIN_GSAS_HOME:-$HOME/.cache/tsumugin-gsas2}/${PKG}"

if [ "$(uname -sm)" != "Linux x86_64" ]; then
  echo "Linux x86_64 専用です。他の環境は README の手順で導入してください。" >&2
  exit 1
fi
if [ ! -x "$repo/.venv/bin/python" ]; then
  echo ".venv がありません。先に uv sync --all-extras --frozen を実行してください。" >&2
  exit 1
fi

if [ ! -f "$dest/.complete" ]; then
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  curl -fsSL --retry 3 -o "$work/pkg.conda" "$URL"
  echo "$SHA256  $work/pkg.conda" | sha256sum --check --quiet
  mkdir -p "$dest"
  (cd "$work" && uv run --quiet --no-project --with zstandard python -I - "$work/pkg.conda" "$dest" "$PKG") <<'PY'
import sys
import tarfile
import zipfile

import zstandard

conda, dest, name = sys.argv[1:]
with zipfile.ZipFile(conda) as z, z.open(f"pkg-{name}.tar.zst") as raw:
    with zstandard.ZstdDecompressor().stream_reader(raw) as r:
        with tarfile.open(fileobj=r, mode="r|") as t:
            t.extractall(dest, filter="data")
PY
  touch "$dest/.complete"
fi

site="$("$repo/.venv/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
echo "$dest/GSAS-II" > "$site/gsas2-source.pth"
"$repo/.venv/bin/python" -c 'from GSASII import GSASIIscriptable, GSASIIpath; assert GSASIIpath.binaryPath, "バイナリが見つからない"; print("GSAS-II OK:", GSASIIpath.binaryPath)'
