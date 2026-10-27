"""互いに独立なフレーム精密化を並列に回す (#249 — TOPAS 系列のフレーム並列)。

逐次系列 (M9) はフレーム N の結果をフレーム N+1 の出発値にするので並列にできない。並列にできるのは
**互いの結果を使わない精密化**だけ — アンカー双方向解析 (M10) の、アンカーの確定 (段階 B の候補ごと)
と、区間ごとの前方/後方パス (それぞれアンカーから出発する独立な逐次)。

**結果は逐次と同じ**: 各タスクは同じ入力から同じ精密化を回し (tc.exe は 1 スレッドで決定論的,
NFR-102)、結果は**入力の順**に返す。成果物の命名 (`gpxstore.gpx_context`) は contextvars なので、
タスクごとに呼び出し元の文脈を写してから走らせる (写さないと worker スレッドでは文脈が空になり、
成果物が系列の run ディレクトリの外へ散る)。

**並列にしてよいのは自己申告した runner だけ** (``runner._parallel_safe``): TOPAS の runner は
フレームごとに別の作業ディレクトリと別の tc.exe プロセスを使う。GSAS-II の scriptable は
プロセス内の大域状態を持つのでスレッドで並列にしない (呼び出し側が逐次へ落とし、警告する)。
"""

from __future__ import annotations

import contextvars
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Sequence, TypeVar

T = TypeVar("T")
R = TypeVar("R")

__all__ = ["effective_workers", "ordered_map"]


def ordered_map(fn: "Callable[[T], R]", items: "Sequence[T]", *, max_workers: int) -> "list[R]":
    """``[fn(x) for x in items]`` と同じ結果を、``max_workers`` 本のスレッドで求める。

    ``max_workers <= 1`` か要素が 1 つ以下なら逐次 (スレッドを作らない)。例外は**入力の順で最初の
    もの**を送出する (逐次と同じ — 他のタスクは走り切るのを待つ)。
    """
    if max_workers <= 1 or len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, fn, x) for x in items]
        return [future.result() for future in futures]


def effective_workers(requested: int, runner: object, warnings: "list[str]") -> int:
    """頼まれた並列度を、runner が並列にしてよいと申告しているときだけ使う。

    申告の無い runner (GSAS-II・注入スタブ) は逐次に落とし、**黙らずに**警告を 1 行残す
    (結果は逐次と同じなので止めはしない — 遅くなるだけ)。
    """
    if requested <= 1:
        return 1
    if getattr(runner, "_parallel_safe", False):
        return requested
    backend = getattr(runner, "_backend", "") or "不明"
    warnings.append(
        f"max_workers={requested} を指定しましたが、この runner (backend={backend}) はフレームを並列に"
        "回せないので逐次で回しました (並列にできるのは TOPAS の runner だけ — GSAS-II は"
        "プロセス内の大域状態を持つ)"
    )
    return 1
