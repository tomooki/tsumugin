"""`gpxstore.would_save` は `plan_output` と同じ判定をする (ディレクトリを作らずに)。

TOPAS 経路は精密化の前にこれで「計算パターンを書かせるか」を決め、保存先の決定そのものは
段の後の `plan_output` で行う (#294)。2 つが食い違うと、保存しない解析で出力を書かせる
(捨てるだけの I/O) か、保存する解析の計算パターンが黙って空になる。
"""

from __future__ import annotations

import itertools

import pytest

from tsumugin.gpxstore import ENV_VAR, GpxContext, plan_output, would_save


@pytest.mark.parametrize(
    "keep, save, gpx_dir, env, context",
    list(itertools.product(
        [None, "", "KEEP"],
        [True, False],
        [None, "ROOT"],
        [None, "none", "ENVROOT"],
        [None, "disabled", "run_dir", "plain"],
    )),
)
def test_would_save_agrees_with_plan_output(tmp_path, monkeypatch, keep, save, gpx_dir, env, context):
    if env is None:
        monkeypatch.delenv(ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(ENV_VAR, "none" if env == "none" else str(tmp_path / env))
    ctx = {
        None: None,
        "disabled": GpxContext(enabled=False),
        "run_dir": GpxContext(run_dir=str(tmp_path / "run")),
        "plain": GpxContext(),
    }[context]
    kwargs = dict(
        keep=str(tmp_path / keep) if keep else keep,
        save=save,
        gpx_dir=str(tmp_path / gpx_dir) if gpx_dir else None,
        context=ctx,
    )
    expected = plan_output([str(tmp_path / "d.xye")], ext="", **kwargs).path is not None
    assert would_save(**kwargs) is expected
