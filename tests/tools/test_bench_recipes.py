"""ベンチ比較表 (`tools/bench_recipes.py`) の母数 / GOF 列 — GSAS 非依存 (Issue #159)。

Rwp は母数を増やせば必ず下がるので、母数の違うレシピを Rwp だけで並べた表は比較の前提が揃って
いない。子プロセスの JSON → `BenchResult` → 表、の**全経路**を通して値が届くことを守る。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "tools"))

import bench_recipes as R  # noqa: E402 — sys.path 調整後


def _stage(n_params: int, *, reverted: bool = False) -> dict:
    return {"label": "S", "n_params": n_params, "reverted": reverted}


def _run(monkeypatch, dataset: str, recipe: str, *, rwp, gof, stages) -> R.BenchResult:
    """子プロセスの stdout だけを差し替えて `run_one` を通す。"""
    payload = {"rwp": rwp, "gof": gof, "n_stages": len(stages), "n_reverted": 0,
               "validity": "pass", "stages": stages}
    monkeypatch.setattr(R, "_available", lambda name: True)
    monkeypatch.setattr(
        R.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(payload), ""),
    )
    return R.run_one(dataset, recipe, 1.0)


def _rows(table: str) -> dict[tuple[str, str], list[str]]:
    """母数の表を (データ, 候補) → 残りのセル、に読み戻す。"""
    lines = table.splitlines()
    start = next(i for i, ln in enumerate(lines) if "n_params" in ln and ln.startswith("|"))
    out = {}
    for ln in lines[start + 2:]:
        if not ln.startswith("|"):
            break
        cells = [c.strip() for c in ln.strip("|").split("|")]
        out[(cells[0], cells[1])] = cells[2:]
    return out


def test_table_shows_gof_and_both_parameter_counts(monkeypatch):
    """★最終の母数と受理段の最大が**別々に**出て、revert 段の母数は数えないこと。"""
    res = _run(monkeypatch, "T1", "B0-serious2", rwp=10.45, gof=1.866,
               stages=[_stage(7), _stage(35), _stage(19), _stage(60, reverted=True)])
    assert (res.n_params, res.n_params_max) == (19, 35)
    assert _rows(R.format_table([res]))[("T1", "B0-serious2")] == ["10.45", "1.866", "19", "35"]


def test_every_dataset_and_recipe_pair_gets_a_row(monkeypatch):
    """★全データ × 両レシピが並ぶこと (受け入れ条件)。データ → レジストリの列挙順。"""
    pairs = [(d, r) for d in ("T1", "T3") for r in ("A0-default", "B0-serious2")]
    results = [_run(monkeypatch, d, r, rwp=9.0, gof=1.5, stages=[_stage(10)])
               for d, r in reversed(pairs)]
    assert list(_rows(R.format_table(results))) == pairs


@pytest.mark.parametrize("stages", [[], [_stage(12, reverted=True)]])
def test_unknown_parameter_count_is_not_reported_as_zero(monkeypatch, stages):
    """★受理段が無いときに母数 0 と答えないこと (「母数 0 で当てた」と読めてしまう)。"""
    res = _run(monkeypatch, "T1", "A0-default", rwp=None, gof=None, stages=stages)
    assert (res.n_params, res.n_params_max) == (None, None)
    assert _rows(R.format_table([res]))[("T1", "A0-default")] == ["—"] * 4


def test_runs_without_a_result_keep_their_row_and_status():
    """★失敗・未配置の組が母数の表から黙って消えないこと。"""
    res = R.BenchResult("T1", "A0-default", None, None, 0, 0, 0.0, "skipped", "データ未配置")
    assert _rows(R.format_table([res]))[("T1", "A0-default")] == ["— (skipped)", "—", "—", "—"]
