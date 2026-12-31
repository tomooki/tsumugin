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

    def fake(gpx, dlg, *, keep_partial_retry):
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


def test_unpinnable_size_is_an_error_unless_the_caller_handles_it(monkeypatch):
    bad = (5.0, {"7:0:Size;i": -5.0}, [])  # 相 7 は無い
    calls = _script(monkeypatch, [bad, bad])
    log = eng._ClampLog()
    eng._refine_once(_Gpx(), None, log, strict=False)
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


def test_a_successful_lm_retry_is_recorded(monkeypatch):
    outcomes = [eng.RefinementFailedError("index -1 is out of bounds"), None]

    def attempt(gpx, dlg):
        out = outcomes.pop(0)
        if out is not None:
            raise out

    monkeypatch.setattr(eng, "_refine_attempt", attempt)
    log = eng._ClampLog()
    eng._refine_once(_Gpx(), None, log)
    assert log.retries == ["index -1 is out of bounds"]
    assert log.notes() == ["lm_retry=1"]


def test_a_retry_that_gsas_aborted_is_a_failure(monkeypatch):
    calls = []

    def attempt(gpx, dlg):
        calls.append(1)
        if len(calls) == 1:
            raise eng.RefinementFailedError("first boom")
        gpx.data["Covariance"]["data"] = {"Rvals": {"Rwp": 9.0, "Aborted": True}}

    monkeypatch.setattr(eng, "_refine_attempt", attempt)
    with pytest.raises(eng.RefinementFailedError, match="中断"):
        eng._refine_once(_Gpx())


@pytest.mark.parametrize(
    ("chisq", "restraint_terms", "accepted"),
    [
        (900.0, 0, True), (1000.0, 0, False), (900.0, 50, True), (1000.0, 50, False),
        (999.99, 0, False),  # 収束判定の幅より小さい前進は「動かなかった」と同じ
    ],
)
def test_an_aborted_retry_is_kept_only_if_it_lowered_chi2(
    monkeypatch, chisq, restraint_terms, accepted
):
    calls = []

    def attempt(gpx, dlg):
        calls.append(1)
        if len(calls) == 1:
            raise eng.RefinementFailedError("first boom")
        gpx.data["Covariance"]["data"] = {"Rvals": {  # GSASIIstrMain.RefineCore と同じ式
            "Rwp": 9.0, "Aborted": True, "converged": False, "chisq": chisq, "Nobs": 110, "Nvars": 10,
            "GOF0": (1000.0 / 100) ** 0.5, "GOF": (chisq / (100 + restraint_terms)) ** 0.5,
        }}

    monkeypatch.setattr(eng, "_refine_attempt", attempt)
    log = eng._ClampLog()
    if accepted:
        eng._refine_once(_Gpx(), None, log)
        assert log.retries == ["first boom"]
    else:
        with pytest.raises(eng.RefinementFailedError, match="中断"):
            eng._refine_once(_Gpx())
    # 反証プローブと事後の収束検査は、途中で止まった χ² を使わない
    calls.clear()
    with pytest.raises(eng.RefinementFailedError, match="中断"):
        eng._refine_with_retry(_Gpx())


def test_only_the_pinned_sizes_are_released_again():
    gpx = _Gpx()
    gpx.data["Controls"]["data"]["parmFrozen"] = {"FrozenList": [_SIZE, "0::A0"]}
    eng._release_frozen(gpx, {_SIZE})
    assert gpx.data["Controls"]["data"]["parmFrozen"]["FrozenList"] == ["0::A0"]


class _CellPhase:
    id, name = 0, "x"

    def __init__(self, laue):
        self.data = {"General": {"SGData": {"SGLaue": laue}}}


def test_a_length_stopped_by_its_box_is_not_reported_as_fixed_by_symmetry(monkeypatch):
    monkeypatch.setattr(
        eng, "_cell_esd_from_covariance", lambda ph: (0.0, 0.0, 0.002, 0.0, 0.0, 0.0)
    )
    hexagonal = {"x": (0.0,) * 6}  # GSAS は A 項が 1 つ欠けると全軸を 0.0 にする
    esd, terms = eng._mark_clamped_lengths([_CellPhase("3")], hexagonal, {"0::A0"})
    assert esd == {"x": (None, None, 0.002, 0.0, 0.0, 0.0)}
    assert terms == {"0::A0", "0::A1"}
    assert eng._mark_clamped_lengths([_CellPhase("3")], hexagonal, {"1::A0"}) == (
        hexagonal, set()
    )


@pytest.mark.parametrize(
    ("laue", "expected"),
    [("2/m", {0}), ("-1", {0}), ("3R", {0, 1, 2}), ("m3m", {0, 1, 2}), ("4/mmm", {0, 1})],
)
def test_a_stopped_length_has_no_esd_even_if_the_angles_give_one(monkeypatch, laue, expected):
    monkeypatch.setattr(eng, "_cell_esd_from_covariance", lambda ph: (0.001,) * 6)
    esd, terms = eng._mark_clamped_lengths([_CellPhase(laue)], {"x": (0.0,) * 6}, {"0::A0"})
    assert {i for i in range(6) if esd["x"][i] is None} == expected
    assert terms == {f"0::A{i}" for i in expected}


class _StoppedPhase:
    def __init__(self, pid, name, refine=True):
        self.id, self.name = pid, name
        self.data = {"General": {"Cell": [refine, 9.9, 9.9, 9.9, 90.0, 90.0, 90.0, 970.3]}}


_BEFORE = {i: [10.0, 10.0, 10.0, 90.0, 90.0, 90.0, 1000.0] for i in (0, 1)}


@pytest.mark.parametrize(
    ("flags", "refine_b", "restarted"),
    [
        ({"cell": True}, True, ["A", "B"]),
        ({"cell": True, "cell_phases": ["B"]}, True, ["B"]),
        ({"cell": True}, False, ["A"]),  # 格子を解放しない相を戻すと、直されない値だけが残る
        ({"cell": False}, True, []),
        ({"uiso": True}, True, []),
    ],
)
def test_a_stopped_cell_restarts_only_where_the_stage_refines_it(flags, refine_b, restarted):
    """#321: 箱の端で止まった格子は、後で格子を解放する段が止まる前の値からやり直す。"""
    gpx, phases = _Gpx(), [_StoppedPhase(0, "A"), _StoppedPhase(1, "B", refine_b)]
    gpx.frozen = ["0::A0", "1::A2", _SIZE, "1::AUiso:0"]
    gpx.data["Controls"]["data"]["parmFrozen"] = {"FrozenList": list(gpx.frozen)}
    stage = eng.RefinementStage("s", flags, "")
    clamped = {"0::A0", "1::A2", _SIZE, "1::AUiso:0"}
    released, names = eng._restart_stopped_cells(gpx, phases, stage, clamped, _BEFORE)
    assert names == restarted
    assert released == {v for v, n in (("0::A0", "A"), ("1::A2", "B")) if n in restarted}
    for ph in phases:
        assert (ph.data["General"]["Cell"][1:] == _BEFORE[ph.id]) == (ph.name in restarted)
    left = gpx.data["Controls"]["data"]["parmFrozen"]["FrozenList"]
    assert left == [v for v in gpx.frozen if v not in released]


def test_a_phase_the_stage_froze_for_its_small_fraction_is_not_restarted():
    gpx, ph = _Gpx(), _StoppedPhase(1, "B")  # 格子フラグは前の段から立ったまま
    gpx.frozen = ["1::A2"]
    stage = eng.RefinementStage("s", {"cell": True}, "")
    out = eng._restart_stopped_cells(gpx, [ph], stage, {"1::A2"}, _BEFORE, ["B"])
    assert out == (set(), [])
    assert ph.data["General"]["Cell"][1] == 9.9


def test_a_cell_with_an_axis_frozen_for_another_reason_is_released_in_place():
    """剪定・救済で凍結した軸は動かせない。格子を戻すと、その軸だけ黙って古い値になる。"""
    gpx, ph = _Gpx(), _StoppedPhase(1, "B")
    gpx.frozen = ["1::A2", "1::A1"]
    gpx.data["Controls"]["data"]["parmFrozen"] = {"FrozenList": list(gpx.frozen)}
    stage = eng.RefinementStage("s", {"cell": True}, "")
    released, names = eng._restart_stopped_cells(gpx, [ph], stage, {"1::A2"}, _BEFORE)
    assert (released, names) == ({"1::A2"}, ["B"])
    assert ph.data["General"]["Cell"][1:4] == [9.9, 9.9, 9.9]
    assert gpx.data["Controls"]["data"]["parmFrozen"]["FrozenList"] == ["1::A1"]
