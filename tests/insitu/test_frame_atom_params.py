"""Issue #193: 系列の各フレームが、精密化した占有率・Uiso と esd を運ぶこと。

runner が返す `AutoRietveldResult` は値を持っているのに、フレームを組む経路 (M9 逐次・整合の
再精密化・修復・M10 アンカー・M10 区間) が落としていた。経路ごとの取り残しを防ぐため全部を通す。
"""

from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec, ValidityReport
from tsumugin.insitu import engine
from tsumugin.insitu.anchor.engine import run_anchored_sequential
from tsumugin.insitu.engine import _rebuild_frame, run_sequential_rietveld
from tsumugin.insitu.model import FrameRietveldResult, FrameSpec, SequentialRietveldResult
from tsumugin.insitu.repair import Discontinuity, repair_isolated
from tsumugin.mcp.anchor_tools import anchored_sequential
from tsumugin.mcp.insitu_tools import seq_result_to_dict, sequential_rietveld
from tsumugin.mcp.operando_diag_tools import repair_frames

PH = PhaseSpec(structure_path="a.cif", phase_name="ph")
CELLS = {"ph": (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)}
KEYS = ("atom_occupancy", "atom_occupancy_esd", "atom_uiso", "atom_uiso_esd")


def _frames(n: int) -> list[FrameSpec]:
    return [FrameSpec(data_path=f"f{i}.xye", axis_value=float(i)) for i in range(n)]


_F = [f.to_dict() for f in _frames(3)]


def _occ(axis: float) -> float:
    return 0.9 - 0.1 * axis


def _result(axis: float = 0.0, **overrides: object) -> AutoRietveldResult:
    """K1 は精密化した。Fe1 は解放していない (esd は None)。N1 は異方性 (Uiso のキーが無い)。"""
    fields: dict[str, object] = dict(
        stage_results=(), final_rwp=7.0, final_gof=1.1, refined_cells=CELLS,
        validity=ValidityReport(passed=True), phase_fractions={"ph": 1.0},
        atom_occupancy={"ph": {"K1": _occ(axis), "Fe1": 1.0, "N1": 1.0}},
        atom_occupancy_esd={"ph": {"K1": 0.012, "Fe1": None, "N1": None}},
        atom_uiso={"ph": {"K1": 0.031, "Fe1": 0.005}},
        atom_uiso_esd={"ph": {"K1": 0.002, "Fe1": None}},
    )
    fields.update(overrides)
    return AutoRietveldResult(**fields)  # type: ignore[arg-type]


def _runner(frame, phases, initial_cells):
    return _result(frame.axis_value)


def _assert_carries(obj: object, axis: float) -> None:
    want = _result(axis)
    for key in KEYS:
        assert getattr(obj, key) == getattr(want, key), key


def _plain_frame(i: int, rwp: float = 8.0) -> FrameRietveldResult:
    return FrameRietveldResult(
        frame_index=i, axis_value=float(i), data_path=f"f{i}.xye", rwp=rwp, gof=1.0,
        refined_cells=CELLS, phase_fractions={"ph": 1.0}, phase_names=("ph",),
    )


def test_sequential_frames_carry_their_own_values():
    out = run_sequential_rietveld(_frames(3), [PH], runner=_runner)
    for i, fr in enumerate(out.frames):
        _assert_carries(fr, float(i))


def test_rebuilt_frame_takes_the_values_of_the_new_fit():
    stale = run_sequential_rietveld(_frames(1), [PH], runner=_runner).frames[0]
    _assert_carries(_rebuild_frame(_result(4.0), stale, ("ph",)), 4.0)


@pytest.mark.parametrize("anchored", [{0, 1, 2, 3}, {0, 3}, {0}, {3}])
def test_anchor_and_segment_frames_carry_their_own_values(anchored):
    """全アンカー / 両側区間 / 前方だけ / 後方だけ。どのフレームもそのフレームの値を持つ。"""
    out = run_anchored_sequential(
        _frames(4), [PH], runner=_runner,
        identifier=lambda f: (0.9 if int(f.axis_value) in anchored else 0.0, (PH,)),
    )
    assert len(out.frames) == 4
    for i, fr in enumerate(out.frames):
        _assert_carries(fr, float(i))


def test_repair_carries_the_values_of_the_adopted_fit():
    seq = SequentialRietveldResult(
        frames=tuple(_plain_frame(i, r) for i, r in enumerate([8.0, 15.0, 8.0]))
    )
    disc = [Discontinuity(frame_index=1, axis_value=1.0, rwp=15.0, reasons=("rwp",))]
    report = repair_isolated(_frames(3), seq, [PH], _runner, disc)
    _assert_carries(report.repairs[0], 1.0)


def test_runner_without_atom_values_degrades_to_empty():
    fields = engine._atom_params_of(SimpleNamespace())
    assert fields == {**dict.fromkeys(KEYS, {}), "clamped_atom_params": None}


# --- 上下限で止まった値 (esd は止まる前のものが残るので、esd だけでは見分けられない) ---


def test_values_stopped_at_a_bound_are_named():
    fields = engine._atom_params_of(_result(
        clamped_parameters=("0::A0", "0::Afrac:0"),
        claim_variables={
            "cell:ph.a": ("0::A0",), "occupancy:ph.K1": ("0::Afrac:0",),
            "occupancy:ph.Fe1": ("0::Afrac:1",), "uiso:ph.K1": ("0::AUiso:0",),
        },
    ))
    assert fields["clamped_atom_params"] == ("occupancy:ph.K1",)


def test_unmappable_clamped_atom_variable_is_reported_raw_not_dropped():
    fields = engine._atom_params_of(_result(
        clamped_parameters=("0::A0", "0::AUiso:2"), claim_variables=None))
    assert fields["clamped_atom_params"] == ("0::AUiso:2",)


def test_not_recorded_is_distinguished_from_nothing_stopped():
    """TOPAS は止まった変数を結果に載せない。空 (止まっていない) と答えると境界値が精密化結果に見える。"""
    topas = sequential_rietveld(
        _F[:1], [PH.to_dict()], runner=lambda *a: _result(backend="topas"))
    gsas = sequential_rietveld(
        _F[:1], [PH.to_dict()],
        runner=lambda *a: _result(claim_variables={"occupancy:ph.K1": ("0::Afrac:0",)}))
    assert topas["frames"][0]["clamped_atom_params"] is None
    assert gsas["frames"][0]["clamped_atom_params"] == []


# --- ② ---

_CLAMP = dict(clamped_parameters=("0::Afrac:0",), claim_variables={"occupancy:ph.K1": ("0::Afrac:0",)})


def _clamped_runner(frame, phases, initial_cells):
    return _result(frame.axis_value, **_CLAMP)


@pytest.mark.parametrize("tool", [
    lambda run: sequential_rietveld(_F, [PH.to_dict()], runner=run),
    lambda run: anchored_sequential(_F, [PH.to_dict()], runner=run),
], ids=["sequential", "anchored"])
def test_layer2_series_return_the_values(tool):
    out = json.loads(json.dumps(tool(_clamped_runner), allow_nan=False))
    assert "error" not in out, out
    for i, fr in enumerate(out["frames"]):
        want = _result(float(i))
        for key in KEYS:
            assert fr[key] == getattr(want, key), key
        assert fr["clamped_atom_params"] == ["occupancy:ph.K1"]


def test_layer2_repair_returns_the_values():
    seq = SequentialRietveldResult(
        frames=tuple(_plain_frame(i, r) for i, r in enumerate([8.0, 8.0, 15.0, 8.0, 8.0]))
    )
    out = repair_frames(
        seq_result_to_dict(seq), [f.to_dict() for f in _frames(5)], [PH.to_dict()],
        rwp_delta=1.8, runner=_clamped_runner,
    )
    (rep,) = out["repairs"]
    for key in KEYS:
        assert rep[key] == getattr(_result(2.0), key), key
    assert rep["clamped_atom_params"] == ["occupancy:ph.K1"]


def test_layer2_non_finite_values_become_null():
    out = sequential_rietveld(_F[:1], [PH.to_dict()], runner=lambda *a: _result(
        atom_occupancy={"ph": {"K1": math.nan}}, atom_occupancy_esd={"ph": {"K1": math.inf}},
        atom_uiso={"ph": {"K1": math.inf}}, atom_uiso_esd={"ph": {"K1": math.nan}},
    ))
    json.dumps(out, allow_nan=False)
    for key in KEYS:
        assert out["frames"][0][key] == {"ph": {"K1": None}}, key
