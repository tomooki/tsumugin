"""配布 zip を信頼しない入力として展開する (パス横断・シンボリックリンクを拒否、入れ子の zip も展開)。

使い方: python -I safe_unzip.py <zip> <空の展開先>
入れ子の zip は短い名前 (n1, n2, ...) のディレクトリへ (Windows の MAX_PATH を避ける)。展開後に
lrcs/・pouch/・topas/ へ改名した (README の再現手順)。
"""
import os
import sys
import zipfile
from pathlib import Path

_counter = [0]


def _long(p: Path) -> str:
    s = str(p.resolve())
    return "\\\\?\\" + s if os.name == "nt" else s


def extract(zpath: Path, dest: Path, depth=0):
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            target = (dest / info.filename).resolve()
            if root not in target.parents and target != root:
                print("SKIP traversal", info.filename)
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                print("SKIP symlink", info.filename)
                continue
            if info.is_dir():
                os.makedirs(_long(target), exist_ok=True)
                continue
            os.makedirs(_long(target.parent), exist_ok=True)
            with z.open(info) as src, open(_long(target), "wb") as out:
                out.write(src.read())
            if target.suffix.lower() == ".zip" and depth < 2:
                _counter[0] += 1
                sub = root / f"n{_counter[0]}"
                print(f"nested {info.filename} -> {sub.name}")
                extract(target, sub, depth + 1)


extract(Path(sys.argv[1]), Path(sys.argv[2]))
