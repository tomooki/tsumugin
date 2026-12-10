"""Bruker パウチ operando の .brml を 324 本の .xy とフレーム表 CSV に書き出す (T6 リーダ)。

使い方: python -I export_frames.py <src_dir> <brml> <out_dir>
  .brml は信頼しない入力 — reference.brml は zip を展開せずメモリで読み、DOCTYPE を拒否する。
"""

from __future__ import annotations

import sys

sys.path.insert(0, sys.argv[1])

from tsumugin.reference.brml import export_brml_frames  # noqa: E402

paths = export_brml_frames(sys.argv[2], sys.argv[3], stem="pouch")
print(len(paths), "frames ->", sys.argv[3])
