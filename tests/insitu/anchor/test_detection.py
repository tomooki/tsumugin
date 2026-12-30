"""検出限界の陽性対照 (#262 要望 3) — 相の足し方と精密化は決定論スタブ。実 GSAS は test_detection_gsas.py。"""

from __future__ import annotations

import dataclasses
import math

import numpy as np
import pytest

from tsumugin.autorietveld.model import AutoRietveldResult, PhaseSpec, StageResult, ValidityReport
from tsumugin.errors import InjectionError
from tsumugin.insitu.anchor import AnchorConfig, DetectionConfig, measure_detection_limit
from tsumugin.insitu.anchor.detection import DoseOutcome, summarize_detection
from tsumugin.insitu.anchor.injection import _check_cell_symmetry, _original_intensity, _used_range, inject_pattern
from tsumugin.insitu.model import FrameSpec

MAJOR, MINOR, OTHER = (PhaseSpec(f"{n}.cif", n) for n in ("major", "minor", "other"))
FRAMES = [FrameSpec(f"f{i}.xye", axis_value=float(i), data_format="XYE") for i in range(5)]
N_OBS = 1000


class Bench:
    """量に比例して「少数相の無い fit」の χ² が悪くなる世界。呼び出しを数える。"""

    def __init__(self, gain: float = 1000.0, *, real: float = 0.0, fail=lambda frame, names: False,
                 target_a: float = 5.0, rwp: "dict[str, float] | None" = None):
        self.rwp = rwp or {}
        self.starts: dict[str, object] = {}
        self.gain, self.real, self.fail = gain, real, fail
        self.target_a = target_a
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.injected: list[tuple[float, ...]] = []

    def runner(self, frame, phases, initial_cells, initial_fractions=None):
        names = tuple(p.phase_name for p in phases)
        self.calls.append((frame.data_path, names))
        self.starts.setdefault(frame.data_path, initial_cells)
        n_params = 10 + 3 * len(names)
        dose = float(frame.data_path.split("@")[1]) if "@" in frame.data_path else 0.0
        missed = 0.0 if "minor" in names else self.gain * (dose + self.real)
        bad = self.fail(frame, names)
        a = self.target_a if "@" in frame.data_path else 5.0
        return AutoRietveldResult(
            stage_results=(StageResult("S", 7.0, 1.0, n_params, True),), final_rwp=math.inf if bad else self.rwp.get(frame.data_path, 7.0),
            final_gof=math.inf if bad else math.sqrt((200.0 + missed) / (N_OBS - n_params)),
            refined_cells={n: (a, a, a, 90.0, 90.0, 90.0) for n in names}, validity=ValidityReport(passed=True),
            phase_fractions={n: 1 / len(names) for n in names}, n_obs=N_OBS,
            phase_n_params={n: 2 for n in names},
            phase_weight_fractions={n: dose if n == "minor" else 1 - dose for n in names},
            phase_weight_fraction_esd={n: 0.001 for n in names},
        )

    def injector(self, frame, base, minority, doses, out_dir, cfg):
        assert minority is MINOR
        self.injected.append(tuple(doses))
        self.cell = cfg.injected_cell
        return {d: dataclasses.replace(frame, data_path=f"{frame.data_path}@{d}") for d in doses}

    def measure(self, targets=(2,), table=None, phases=(MAJOR, MINOR), tmp=None, **kw):
        table = {0: ("major",), 4: ("major", "minor")} if table is None else table or None
        kw.setdefault("save_gpx", False)
        return measure_detection_limit(
            FRAMES, phases, "minor", targets, runner=self.runner, injector=self.injector,
            anchor_table=table, **kw)


def _outcome(dose, status, frame=0):
    return DoseOutcome(frame=frame, dose=dose, status=status)


@pytest.mark.parametrize("rows, expected", [
    ([(0, "n"), (.01, "n"), (.05, "d"), (.1, "d")], (.05, "bracketed")),
    ([(0, "n"), (.01, "d"), (.05, "d")], (.01, "at_or_below_smallest_dose")),
    ([(0, "n"), (.01, "n"), (.05, "n")], (None, "not_reached")),
    # 少ない量でまぐれ当たりしても、上の量で落ちたらそこが限界
    ([(0, "n"), (.01, "d"), (.05, "n"), (.1, "d")], (.1, "bracketed")),
    ([(0, "d"), (.01, "d"), (.05, "d")], (None, "detected_without_injection")),
    # 測れなかった点を「検出できなかった」に数えない
    ([(0, "n"), (.01, "x"), (.05, "d")], (.05, "incomplete")),
    ([(0, "x"), (.01, "n"), (.05, "d")], (.05, "incomplete")),
    ([(.01, "n"), (.05, "d")], (.05, "incomplete")),
    # 同じ量に 2 枚: 両方で採用されて初めて採用
    ([(0, "n"), (0, "n"), (.05, "d"), (.05, "n"), (.1, "d"), (.1, "d")], (.1, "bracketed")),
])
def test_summary(rows, expected):
    names = {"d": "detected", "n": "not_detected", "x": "failed"}
    got = summarize_detection([_outcome(float(d), names[s]) for d, s in rows])
    assert (got.weight_fraction, got.status) == expected


def test_limit_is_the_smallest_dose_that_the_real_selection_adopts():
    # 足す相の罰は (2 変数 + 相分率 1)·ln(1000) = 20.7 → χ² の差 1000·w がそれを超えるのは w > 0.0207
    bench = Bench()
    res = bench.measure()
    assert (res.limit.weight_fraction, res.limit.status) == (0.05, "bracketed")
    status = {o.dose: o.status for o in res.outcomes}
    assert status == {0.0: "not_detected", 0.01: "not_detected", 0.02: "not_detected",
                      0.05: "detected", 0.1: "detected", 0.15: "detected", 0.2: "detected"}
    at5 = next(o for o in res.outcomes if o.dose == 0.05)
    assert at5.weight_fraction == pytest.approx(0.05) and at5.weight_fraction_esd == 0.001
    assert at5.delta_bic["refined"] == pytest.approx(3 * math.log(N_OBS) - 50.0)
    assert res.base_phases == {2: ("major",)} and res.synthetic_anchors == {2: ()}
    assert res.ledger.verify()


def test_the_given_anchor_config_is_the_one_measured():
    """固定母数 (1 相 = 12 変数 → 罰 82.9) なら限界が悪くなる — 設定が本番の手順へ届いている証拠。"""
    res = Bench().measure(cfg=AnchorConfig(bic_params="fixed"))
    assert (res.limit.weight_fraction, res.limit.status) == (0.1, "bracketed")
    assert {o.bic_basis for o in res.outcomes} == {"fixed"}


def test_sign_is_with_minus_without_even_when_the_minority_disappears():
    """少数相が消える区間 (手前のアンカーに在る) でも ΔBIC の符号と母数の名前がそろう。"""
    normal = Bench().measure()
    flipped = Bench().measure(table={0: ("major", "minor"), 4: ("major",)})
    assert flipped.limit == normal.limit
    for a, b in zip(normal.outcomes, flipped.outcomes):
        assert dict(a.delta_bic) == pytest.approx(dict(b.delta_bic))
        assert a.delta_bic["n_params_with"] > a.delta_bic["n_params_without"]


@pytest.mark.parametrize("table, synthetic", [
    ({0: ("major",), 4: ("major",)}, ("with",)), ({}, ("without", "with"))])
def test_missing_anchor_is_made_from_the_target(table, synthetic):
    bench = Bench()
    res = bench.measure(table=table)
    assert res.synthetic_anchors == {2: synthetic}
    assert res.limit.weight_fraction == 0.05
    assert bench.injected == [(0.0, 0.01, 0.02, 0.05, 0.1, 0.15, 0.2, 0.3)]
    assert (f"{FRAMES[2].data_path}@0.3", ("major", "minor")) in bench.calls


def test_injected_cell_defaults_to_the_real_anchor_that_the_backward_pass_starts_from():
    bench = Bench()
    assert bench.measure().injected_cells == {2: (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}
    assert bench.cell == (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)
    given = (5.1, 5.1, 5.1, 90.0, 90.0, 90.0)
    assert bench.measure(detection=DetectionConfig(injected_cell=given)).injected_cells == {2: given}
    assert bench.measure(table={}).injected_cells == {2: None}


def test_anchors_are_refined_once_not_once_per_dose():
    bench = Bench()
    bench.measure()
    for i in (0, 4):
        assert sum(path == FRAMES[i].data_path for path, _ in bench.calls) == 1


def test_phase_already_there_or_false_positive_gives_no_limit():
    res = Bench(real=0.05).measure()
    assert (res.limit.weight_fraction, res.limit.status) == (None, "detected_without_injection")
    assert any("何も足していない" in w for w in res.warnings)


def test_rejected_anchor_is_unmeasured_not_undetected():
    res = Bench(rwp={"f4.xye": 30.0}).measure()  # 少数相の在るアンカーが確定しない
    assert {o.status for o in res.outcomes} == {"not_contested"}
    assert res.limit.status == "incomplete" and res.limit.weight_fraction is None
    assert any("未測定" in w for w in res.warnings)


@pytest.mark.parametrize("side", [("major",), ("major", "minor")])
def test_one_failed_fit_is_not_a_detection(side):
    res = Bench(fail=lambda f, names: "@0.1" in f.data_path and "@0.15" not in f.data_path
                and names == side).measure()
    status = {o.dose: o.status for o in res.outcomes}
    assert status[0.1] == "failed" and status[0.15] == "detected"
    assert (res.limit.weight_fraction, res.limit.status) == (0.15, "incomplete")


def test_dose_scale_comes_from_a_warm_started_and_trusted_base_fit():
    bench = Bench()
    bench.measure()
    assert bench.starts["f2.xye"] == {"major": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}
    res = Bench(rwp={"f2.xye": 30.0}).measure()
    assert {o.status for o in res.outcomes} == {"failed"}
    assert "anchor_rwp_max" in res.outcomes[0].warnings[0]


def test_failed_base_fit_marks_every_dose_failed():
    bench = Bench(fail=lambda f, names: f.data_path == "f2.xye")
    res = bench.measure(targets=(1, 2))
    assert {o.status for o in res.outcomes if o.frame == 2} == {"failed"}
    assert res.by_frame[1].status == "bracketed" and res.by_frame[2].status == "incomplete"
    assert res.limit.status == "incomplete"
    assert len(bench.injected) == 1


@pytest.mark.parametrize("exc", [InjectionError, FileNotFoundError])
def test_one_frame_that_cannot_be_injected_keeps_the_others(exc):
    bench = Bench()
    ok = bench.injector

    def injector(frame, *rest):
        if frame.data_path == "f3.xye":
            raise exc("計算できない")
        return ok(frame, *rest)
    bench.injector = injector
    res = bench.measure(targets=(2, 3))
    assert res.by_frame[2].status == "bracketed" and res.by_frame[3].status == "incomplete"
    assert {o.warnings for o in res.outcomes if o.frame == 3} == {("計算できない",)}
    with pytest.raises(exc, match="計算できない"):
        bench.measure(targets=(3,))


def test_ignored_composition_target_is_reported():
    from tsumugin.insitu.model import TargetComposition

    frames = [dataclasses.replace(FRAMES[0], target_composition=TargetComposition(1.0)), *FRAMES[1:]]
    bench = Bench()
    res = measure_detection_limit(
        frames, (MAJOR, MINOR), "minor", (2,), runner=bench.runner, injector=bench.injector, save_gpx=False)
    assert any("target_composition" in w for w in res.warnings)


def test_inadmissible_fit_is_not_counted_as_detected():
    res = Bench().measure(cfg=AnchorConfig(admissibility=True, min_weight_fraction=0.12))
    status = {o.dose: o.status for o in res.outcomes}
    assert status[0.1] == "not_detected" and status[0.15] == "detected"
    # どちらの側も非許容 (格子がアンカーから 20% ずれた) なら bic は少数相を採るが、「収束せず」なので数えない
    res = Bench(target_a=6.0).measure(cfg=AnchorConfig(admissibility=True))
    top = res.outcomes[-1]
    assert top.weight_fraction == pytest.approx(0.2) and top.inadmissible
    assert {o.status for o in res.outcomes[1:]} == {"not_detected"}
    # 何も足していないのに採用されたら、非許容でも陰性対照の失敗
    res = Bench(target_a=6.0, real=0.05).measure(cfg=AnchorConfig(admissibility=True))
    assert res.outcomes[0].status == "detected" and res.limit.status == "detected_without_injection"


@pytest.mark.parametrize("targets, table, phases, exc, text", [
    ((0,), None, (MAJOR, MINOR), InjectionError, "アンカーなので"),
    ((3,), {0: ("major",), 2: ("major",)}, (MAJOR, MINOR), InjectionError, "片側"),
    ((2,), {0: ("major", "minor"), 4: ("major", "minor")}, (MAJOR, MINOR), InjectionError, "差が"),
    ((2,), {0: ("major",), 4: ("other", "minor")}, (MAJOR, MINOR, OTHER), InjectionError, "差が"),
    ((9,), None, (MAJOR, MINOR), ValueError, "範囲"),
    ((), None, (MAJOR, MINOR), ValueError, "空"),
    ((2,), {0: ("major",), 9: ("major",)}, (MAJOR, MINOR), ValueError, "範囲"),
    ((2,), {0: (), 4: ("minor",)}, (MAJOR, MINOR), ValueError, "空"),
    ((2,), {0: ("majr",), 4: ("major",)}, (MAJOR, MINOR), ValueError, "majr"),
    ((2,), None, (MAJOR,), ValueError, "minority_phase"),
])
def test_setups_that_do_not_measure_this_phase_are_refused_before_refining(targets, table, phases, exc, text):
    bench = Bench()
    with pytest.raises(exc, match=text):
        bench.measure(targets=targets, table=table, phases=phases)
    assert bench.calls == []


def test_non_gsas_runner_is_refused_by_the_default_injector():
    bench = Bench()

    def runner(*a, **k):
        return bench.runner(*a, **k)
    runner._backend = "topas"
    with pytest.raises(InjectionError, match="topas"):
        measure_detection_limit(FRAMES, (MAJOR, MINOR), "minor", (2,), runner=runner)
    assert bench.calls == []


@pytest.mark.parametrize("bad", [
    {"doses": []}, {"doses": [0.0]}, {"doses": [5]}, {"doses": "0.1"}, {"doses": None},
    {"doses": [math.nan]}, {"doses": [True]}, {"reference_dose": 0.1}, {"reference_dose": 1.0},
    {"noise_seed": 1.5}, {"noise_seed": -1}, {"injected_cell": [5, 5, 5]}, {"microstrain": -1},
    {"crystallite_size_um": 0}, {"dose": [0.1]},
])
def test_bad_config_is_an_error(bad):
    with pytest.raises(ValueError):
        DetectionConfig.from_dict(bad)


def test_config_always_contains_the_negative_control():
    assert DetectionConfig.from_dict({"doses": [0.1, 0.05, 0.1]}).doses == (0.0, 0.05, 0.1)


def test_injected_counts_keep_the_error_model_of_the_data():
    y, esd = np.full(20000, 100.0), np.full(20000, 30.0)  # √I の 3 倍に過大評価された esd
    y2, esd2 = inject_pattern(y, esd, np.full(20000, 300.0), gof=1 / 3, seed=1)
    assert esd2 == pytest.approx(np.full(20000, 60.0))  # 強度 4 倍 → esd 2 倍
    assert np.mean(y2) == pytest.approx(400.0, abs=0.5)
    assert np.std(y2) == pytest.approx(math.sqrt(300.0), rel=0.03)  # 足した 300 カウントの実際の雑音
    same, esd0 = inject_pattern(y, esd, np.zeros(20000), gof=1 / 3, seed=1)
    assert np.array_equal(same, y) and np.array_equal(esd0, esd)
    quiet, _ = inject_pattern(y, esd, np.full(20000, 300.0), gof=1 / 3, seed=None)
    assert np.array_equal(quiet, np.full(20000, 400.0))


def test_background_subtracted_data_do_not_blow_up_the_errors():
    """背景 100 を引いたデータ (esd は引く前の計数から)。0 に近い点・0 以下の点でも誤差が発散しない。"""
    net = np.linspace(-20.0, 2000.0, 5000)
    esd = np.where(net > 0, np.sqrt(net + 100.0), np.inf)  # 0 以下の点は読み込みで重みを失う
    y2, esd2 = inject_pattern(net, esd, np.full(5000, 300.0), gof=1.0, seed=2)
    assert esd2 == pytest.approx(np.sqrt(net + 400.0), rel=0.03)
    assert np.std(y2 - net) == pytest.approx(math.sqrt(300.0), rel=0.05)


def test_constant_esd_still_gets_counting_noise():
    y = np.linspace(10.0, 1000.0, 5000)
    y2, esd2 = inject_pattern(y, np.full(5000, 5.0), np.full(5000, 300.0), gof=1.0, seed=0)
    k = 25.0 / 505.0
    assert esd2 == pytest.approx(np.full(5000, math.sqrt(25.0 + 300.0 * k)))
    assert np.std(y2 - y) == pytest.approx(math.sqrt(300.0 * k), rel=0.05)
    with pytest.raises(InjectionError, match="雑音"):
        inject_pattern(y - 2000.0, np.full(5000, 5.0), np.full(5000, 300.0), gof=1.0, seed=0)


def test_points_disabled_by_a_huge_esd_do_not_set_the_noise():
    y = np.linspace(100.0, 5000.0, 5000)
    esd = np.sqrt(y)
    esd[-6:] = 1e5
    y2, esd2 = inject_pattern(y, esd, np.full(5000, 300.0), gof=1.0, seed=0)
    assert np.std(y2 - y) == pytest.approx(math.sqrt(300.0), rel=0.05)
    assert esd2[:-6] == pytest.approx(np.sqrt(y[:-6] + 300.0), rel=0.02)


def test_disabled_points_are_separated_from_negative_ones(tmp_path):
    """読み込みで y=0 になった点: 元が負なら値を戻し、元が正 (esd 0 で無効化) なら使わない。"""
    path = tmp_path / "a.xye"
    path.write_text("10 5 1\n11 -3 1\n12 7 0\n13 5 1\n", encoding="utf-8")
    x, y = np.array([10.0, 11, 12, 13]), np.array([5.0, 0, 0, 5])
    got = _original_intensity(FrameSpec(str(path), data_format="XYE"), x, y, y == 0)
    assert np.array_equal(got, [5.0, -3.0, np.nan, 5.0], equal_nan=True)
    assert _used_range(x, [(0, 99), [10, 12.5], [10.5, 11.5]]).tolist() == [True, False, True, False]


@pytest.mark.parametrize("value", [5.0, 7.3, 33.1])
def test_noise_does_not_hinge_on_rounding_for_constant_esd(value):
    for seed in range(20):
        y = np.random.default_rng(seed).uniform(10.0, 1000.0, 3000)
        y2, _ = inject_pattern(y, np.full(3000, value), np.full(3000, 500.0), gof=1.0, seed=1)
        assert np.std(y2 - y) == pytest.approx(value * math.sqrt(500.0 / y.mean()), rel=0.1)


@pytest.mark.parametrize("share, filler", [(0.03, 1.0), (0.06, 200.0)])
def test_a_masked_stretch_does_not_set_the_noise(share, filler):
    y = np.random.default_rng(0).poisson(np.linspace(200.0, 3000.0, 3000)).astype(float)
    esd = np.sqrt(y)
    n = int(share * y.size)
    y[:n], esd[:n] = filler, 1e6
    y2, _ = inject_pattern(y, esd, np.full(3000, 500.0), gof=1.0, seed=1)
    assert np.std((y2 - y)[n:]) == pytest.approx(math.sqrt(500.0), rel=0.05)


def test_cell_symmetry_is_checked_per_axis():
    from types import SimpleNamespace

    three_fold = [np.array([[0, -1, 0], [1, -1, 0], [0, 0, 1]]), np.zeros(3)]

    def phase(*cell):
        return SimpleNamespace(data={"General": {
            "Cell": [False, *cell, 0.0], "SGData": {"SGOps": [three_fold], "SpGrp": "P 3"}}})
    _check_cell_symmetry(phase(2.9, 2.9, 30, 90, 90, 120), "layer")
    with pytest.raises(InjectionError, match="対称性"):
        _check_cell_symmetry(phase(2.9, 3.0, 30, 90, 90, 120), "layer")


@pytest.mark.parametrize("gap", ["0 0", "0 14", "-1 0", "-1 1e6"])
def test_detector_gap_stays_disabled(tmp_path, gap):
    path = tmp_path / "gap.xye"
    path.write_text("\n".join(f"{i} {gap if i == 5 else '200 14'}" for i in range(20)), encoding="utf-8")
    y = np.where(np.arange(20) == 5, 0.0, 200.0)
    got = _original_intensity(FrameSpec(str(path), data_format="XYE"), np.arange(20.0), y, y == 0)
    assert np.isnan(got[5]) and np.isfinite(got).sum() == 19


def test_true_zero_counts_are_kept(tmp_path):
    path = tmp_path / "low.xye"
    path.write_text("\n".join(f"{i} {i % 4} 1" for i in range(20)), encoding="utf-8")
    y = np.arange(20.0) % 4
    got = _original_intensity(FrameSpec(str(path), data_format="XYE"), np.arange(20.0), y, y == 0)
    assert np.array_equal(got, y)


def test_a_rounding_sized_slope_is_not_a_noise_model():
    """一定の esd にごく小さな傾きが乗っただけなら、傾きではなく平均の比で雑音を決める。"""
    y = np.linspace(100.0, 1000.0, 400)
    added = np.full_like(y, 50.0)
    _, flat = inject_pattern(y, np.full_like(y, 20.0), added, gof=1.0, seed=None)
    _, tilted = inject_pattern(y, 20.0 + 1e-6 * y, added, gof=1.0, seed=None)
    assert np.allclose(tilted, flat, rtol=1e-3)
