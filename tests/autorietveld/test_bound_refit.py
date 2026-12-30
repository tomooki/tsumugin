"""上下限で丸められた変数を凍結したまま回し直す (`_refine_once`) — GSAS なしの結線 (#263 / #265)。

実 GSAS での一致は `test_bound_refit_gsas.py`。
"""

from __future__ import annotations

import pytest

import tsumugin.autorietveld.engine as eng
from tsumugin.autorietveld.stagepolicy import reverted_after_clamp

_SIZE = "0:0:Size;i"


class _Phase:
    id = 0

    def __init__(self):
        self.data = {
            "Histograms": {"PWDR a": {"Size": ["isotropic", [1.0, 1.0, 1.0], [True, False, False]]}}
        }


class _Hist:
    id, name = 0, "PWDR a"


class _Gpx:
    def __init__(self, box=None):
        lo, hi = box or ({}, {})
        self.data = {
            "Controls": {"data": {"parmMinDict": lo, "parmMaxDict": hi}},
            "Covariance": {"data": {}},
        }
        self.frozen: list[str] = []
        self.ph = _Phase()

    def phases(self):
        return [self.ph]

    def histograms(self):
        return [_Hist()]

    def get_Frozen(self):  # noqa: N802
        return list(self.frozen)

    def set_Frozen(self, name, mode="add"):  # noqa: N802
        self.frozen.append(name)
        return True


def _script(monkeypatch, outcomes):
    """精密化 1 回ごとに ``(Rwp, 変数の値, 箱の外へ出て凍結される変数)`` を起こす。"""
    calls = []

    def fake(gpx, dlg):
        rwp, values, dropped = outcomes[len(calls)]
        calls.append(rwp)
        gpx.data["Covariance"]["data"] = {
            "Rvals": {"Rwp": rwp, "GOF": 1.0},
            "varyList": list(values), "variables": list(values.values()),
        }
        gpx.frozen.extend(dropped)

    monkeypatch.setattr(eng, "_refine_with_retry", fake)
    return calls


def test_no_clamp_means_exactly_one_refinement(monkeypatch):
    calls = _script(monkeypatch, [(9.0, {"0::A0": 0.02, _SIZE: 1.0}, [])])
    log = eng._ClampLog()
    eng._refine_once(_Gpx(), None, log)
    assert calls == [9.0]
    assert log == eng._ClampLog()


def test_refits_until_no_variable_leaves_its_box_and_keeps_the_raw_values(monkeypatch):
    calls = _script(monkeypatch, [
        (5.0, {"0::A0": 0.019, ":0:Shift": 1.0}, ["0::A0"]),
        (8.0, {":0:Shift": 999.0}, [":0:Shift"]),
        (12.0, {":0:Back;0": 3.0}, []),
    ])
    gpx, log = _Gpx(), eng._ClampLog()
    eng._refine_once(gpx, None, log)
    assert calls == [5.0, 8.0, 12.0]
    assert eng._rvals(gpx)[0] == 12.0
    assert log.bound_raw == {"0::A0": 0.019, ":0:Shift": 999.0}
    assert log.bound_rwps == [5.0, 8.0]


def test_negative_size_dropped_to_the_lower_bound_is_repinned_before_the_refit(monkeypatch):
    # 箱は負の Size を下限 (最大の広がり) へ写す。1/Size が 0 を跨いだだけなので上限側へ置き直す。
    gpx = _Gpx()
    _script(monkeypatch, [(5.0, {_SIZE: -1e9}, [_SIZE]), (5.1, {}, [])])
    log = eng._ClampLog()
    eng._refine_once(gpx, None, log)
    assert gpx.ph.data["Histograms"]["PWDR a"]["Size"][1][0] == 10.0
    assert log.size_pinned == [_SIZE] and log.unresolved == ()


def test_repinned_size_stays_inside_a_user_box(monkeypatch):
    gpx = _Gpx(({_SIZE: 0.01}, {_SIZE: 2.0}))
    _script(monkeypatch, [(5.0, {_SIZE: -1e9}, [_SIZE]), (5.1, {}, [])])
    eng._refine_once(gpx)
    assert gpx.ph.data["Histograms"]["PWDR a"]["Size"][1][0] == 2.0


def test_unpinnable_size_is_an_error_unless_the_caller_takes_the_log(monkeypatch):
    bad = (5.0, {"7:0:Size;i": -5.0}, [])  # 相 7 は無い
    calls = _script(monkeypatch, [bad, bad])
    log = eng._ClampLog()
    eng._refine_once(_Gpx(), None, log)
    assert [c.variable for c in log.unresolved] == ["7:0:Size;i"]
    with pytest.raises(eng.RefinementFailedError, match="7:0:Size;i"):
        eng._refine_once(_Gpx())
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("reverted", "clamped", "expected"),
    [
        ([False, False, True, True], [1], (1, 2)),
        ([False, False, True], [1], None),  # 1 段だけの revert は普通に起きる
        ([False, False, True, True], [0], None),  # 間に受理された段がある = 凍結のせいではない
        ([False, False, True, True], [], None),
        ([False, False, True, False], [1], None),
        ([True, True], [], None),
        ([], [], None),
    ],
)
def test_reverted_after_clamp(reverted, clamped, expected):
    assert reverted_after_clamp(reverted, clamped) == expected
