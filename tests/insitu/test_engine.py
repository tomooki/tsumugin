"""M9 insitu.engine の純テスト (stub runner + stub phase_finder, GSAS/MP 非依存)。

逐次エンジンの制御ロジック — ウォームスタート (initial_cells 伝播)・変化点トリガ・自動相追加の
受理基準 (相分率有意 ∧ Rwp 改善 ∧ 妥当性)・可逆性 (棄却時据え置き)・ledger 追記 — を検証する。
"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.model import (
    AutoRietveldResult,
    PhaseSpec,
    ValidityReport,
)
from tsumugin.insitu.engine import run_sequential_rietveld
from tsumugin.insitu.model import FrameSpec, PhaseIdConfig, SequentialConfig
from tsumugin.store.ledger import Ledger


def _result(rwp, cells, fracs, *, valid=True, gof=1.0, residual=None, n_obs=0):
    kw = {}
    if residual is not None:
        tt, ri, sg = residual
        kw = dict(residual_two_theta=tuple(tt), residual_intensity=tuple(ri),
                  residual_sigma=tuple(sg))
    return AutoRietveldResult(
        stage_results=(),
        final_rwp=rwp,
        final_gof=gof,
        refined_cells=cells,
        validity=ValidityReport(passed=valid),
        phase_fractions=fracs,
        n_obs=n_obs,
        **kw,
    )


def _frames(n, start=300.0, step=20.0):
    return [FrameSpec(data_path=f"f{i}.xrdml", axis_value=start + i * step) for i in range(n)]


def test_single_phase_series_no_phaseid():
    """相同定無効なら各フレームを単一相で精密化し結果を積む。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")

    def runner(frame, phases, initial_cells):
        return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    res = run_sequential_rietveld(_frames(3), [alpha], runner=runner)
    assert len(res.frames) == 3
    assert res.phase_names == ("alpha",)
    assert res.appearances == ()
    assert all(f.rwp == 9.0 for f in res.frames)
    assert res.frames[0].phase_fractions == {"alpha": 1.0}


def test_warm_start_propagates_previous_cells():
    """warm_start=True で 直前フレームの refined_cells が次フレームの initial_cells に渡る。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    seen_initial = []

    def runner(frame, phases, initial_cells):
        seen_initial.append(initial_cells)
        # 各フレームで少しずつ膨張したセルを返す
        i = len(seen_initial) - 1
        a = 14.8 + 0.01 * i
        return _result(9.0, {"alpha": (a, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    run_sequential_rietveld(_frames(3), [alpha], runner=runner,
                            config=SequentialConfig(warm_start=True))
    assert seen_initial[0] is None  # フレーム0 はウォームスタートなし
    assert seen_initial[1] == {"alpha": (14.8, 6.8, 8.0, 90.0, 90.0, 90.0)}
    assert seen_initial[2]["alpha"][0] == pytest.approx(14.81)


def test_warm_start_disabled_passes_none():
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    seen = []

    def runner(frame, phases, initial_cells):
        seen.append(initial_cells)
        return _result(9.0, {"alpha": (5, 5, 5, 90, 90, 90)}, {"alpha": 1.0})

    run_sequential_rietveld(_frames(2), [alpha], runner=runner,
                            config=SequentialConfig(warm_start=False))
    assert seen == [None, None]


def test_auto_add_phase_accepted_on_rwp_jump():
    """Rwp がジャンプしたフレームで新相を同定・追加し、改善すれば採用する。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")

    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        if "new_CaTeO3" in names:
            # 二相 (alpha+delta) で再精密化 → Rwp 大幅改善・delta 相分率 0.3
            return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.7, "new_CaTeO3": 0.3})
        # 単一相: フレーム0,1 は良好、フレーム2 で delta 出現し Rwp ジャンプ
        i = call["n"]
        call["n"] += 1
        rwp = 9.0 if i < 2 else 20.0
        return _result(rwp, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        assert "alpha" in exclude
        return [(delta, {"source": "materials_project", "dara_score": 0.5})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.02, trigger_rwp_ratio=1.25)
    res = run_sequential_rietveld(
        _frames(3), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid),
    )
    assert len(res.appearances) == 1
    ap = res.appearances[0]
    assert ap.phase_name == "new_CaTeO3"
    assert ap.frame_index == 2
    assert ap.rwp_after < ap.rwp_before
    assert "new_CaTeO3" in res.phase_names
    # フレーム2 は二相結果 (改善後 9.0)
    assert res.frames[2].rwp == 9.0
    assert set(res.frames[2].phase_names) == {"alpha", "new_CaTeO3"}


def test_refined_cell_flows_into_appearance_evidence():
    """finder が meta に refined_cell (異方セル) を載せると PhaseAppearance.evidence に伝わる。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    aniso = [6.53, 8.17, 13.32, 90.0, 90.0, 90.0]
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.7, "new_CaTeO3": 0.3})
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 2 else 20.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(delta, {"source": "materials_project", "dara_score": 0.5, "refined_cell": aniso})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.02)
    res = run_sequential_rietveld(
        _frames(3), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid),
    )
    assert len(res.appearances) == 1
    assert res.appearances[0].evidence["refined_cell"] == aniso


def test_backward_propagation_captures_onset():
    """(2) 逆方向伝播: 順方向で支配フレームに採用した新相を、良いセルで前フレームへ逆伝播し onset を捕捉。

    delta は frame3 で順方向採用 (支配)。逆伝播で frame2/1 も delta 有意+Rwp改善→採用、frame0 は不在で停止。
    onset が frame3→frame1 に前進する。
    """
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    delta_cell = (13.3, 6.5, 8.1, 90, 90, 90)
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        has_delta = "new_CaTeO3" in [p.phase_name for p in phases]
        if has_delta:
            # frame(axis)ごとに delta 分率/Rwp を変える (逆伝播の停止点を作る)
            table = {
                360.0: (0.40, 8.0),   # frame3 順方向採用 (支配)
                340.0: (0.30, 7.0),   # frame2 逆伝播 → 採用
                320.0: (0.20, 8.0),   # frame1 逆伝播 → 採用 (base 9.0 より改善)
                300.0: (0.00, 9.6),   # frame0 逆伝播 → 不在/改善なし → 停止 (onset=frame1)
            }
            frac, rwp = table.get(frame.axis_value, (0.3, 8.0))
            return _result(rwp, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90), "new_CaTeO3": delta_cell},
                           {"alpha": 1 - frac, "new_CaTeO3": frac})
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 3 else 20.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(delta, {"source": "mp", "formula": "CaTeO3"})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.05, min_rwp_gain=0.01)
    res = run_sequential_rietveld(
        _frames(4), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid, backward_propagation=True),
    )
    # delta が frame1/2/3 に存在し、frame0 には無い (onset=frame1)
    by_axis = {f.axis_value: f for f in res.frames}
    assert "new_CaTeO3" in by_axis[320.0].phase_names  # frame1 逆伝播で捕捉
    assert "new_CaTeO3" in by_axis[340.0].phase_names  # frame2 逆伝播で捕捉
    assert "new_CaTeO3" not in by_axis[300.0].phase_names  # frame0 不在 (停止)
    # appearance の onset が前進
    ap = next(a for a in res.appearances if a.phase_name == "new_CaTeO3")
    assert ap.frame_index == 1
    assert ap.evidence.get("backward_onset") is True


def test_max_new_phases_caps_phase_search():
    """max_new_phases=1: 1 相追加後は探索を打ち切る (無駄な相探索の抑制)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    other = PhaseSpec(structure_path="other.cif", phase_name="new_CaTe2O7")
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        if len(names) > 1:  # 追加相ありは常に改善 (受理される)
            frac = {n: (0.4 if n.startswith("new_") else 0.6) for n in names}
            cells = {n: (13.3, 6.5, 8.1, 90, 90, 90) if n.startswith("new_")
                     else (14.8, 6.8, 8.0, 90, 90, 90) for n in names}
            return _result(8.0, cells, frac)
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 1 else 25.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    finder_calls = {"n": 0}

    def finder(frame, elements, exclude, workdir, known_phases=()):
        finder_calls["n"] += 1
        cand = other if "new_CaTeO3" in exclude else delta
        return [(cand, {"source": "mp", "formula": cand.phase_name})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.05, max_new_phases=1)
    res = run_sequential_rietveld(
        _frames(4), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid, backward_propagation=False),
    )
    # 1 相 (delta) のみ採用、2 相目 (CaTe2O7) は上限で探索されない
    assert len(res.appearances) == 1
    assert res.appearances[0].phase_name == "new_CaTeO3"
    assert "new_CaTe2O7" not in res.phase_names


def test_consolidation_rerefines_poisoned_forward_frames():
    """globally-best セルで前方フレームを再精密化: 少数 onset の誤セル (高 Rwp) を良いセルで下げる。

    delta は onset (少数, 誤セル, Rwp 25) で受理され誤セルが前進 → 支配フレーム (axis 400) で良いセルに
    確立。consolidation が支配フレームの良いセルを onset 域の poison フレームへ配り Rwp を 25→10 に下げる。
    """
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    GOOD = (13.3, 6.5, 8.1, 90, 90, 90)
    BAD = (14.0, 6.9, 8.5, 90, 90, 90)
    ALPHA_C = (14.8, 6.8, 8.0, 90, 90, 90)

    def runner(frame, phases, initial_cells):
        ax = frame.axis_value
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            dcell = (initial_cells or {}).get("new_CaTeO3")
            warm_good = dcell is not None and abs(dcell[0] - 13.3) < 0.05
            if ax == 400.0:  # 支配フレーム: 良いセルに確立 (最大分率)
                return _result(8.0, {"alpha": ALPHA_C, "new_CaTeO3": GOOD},
                               {"alpha": 0.4, "new_CaTeO3": 0.6})
            if warm_good:  # 良いセルで再精密化 (consolidation) → Rwp 低
                return _result(10.0, {"alpha": ALPHA_C, "new_CaTeO3": GOOD},
                               {"alpha": 0.7, "new_CaTeO3": 0.3})
            # 少数 + 誤セル (forward warm-start): alpha 単相 (30) より改善するが高止まり
            return _result(25.0, {"alpha": ALPHA_C, "new_CaTeO3": BAD},
                           {"alpha": 0.8, "new_CaTeO3": 0.2})
        # alpha 単相: Rwp は delta 成長で上昇 (300/320=9, 以降=30)
        rwp = {300.0: 9.0, 320.0: 9.0}.get(ax, 30.0)
        return _result(rwp, {"alpha": ALPHA_C}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        # 採用後 (CaTeO3 が exclude) は再探索しない (既知相の再同定防止)
        if "CaTeO3" in exclude or "new_CaTeO3" in exclude:
            return []
        return [(delta, {"source": "mp", "formula": "CaTeO3"})]

    frames = [FrameSpec(data_path=f"f{i}.xrdml", axis_value=300.0 + i * 20.0) for i in range(9)]
    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.05, min_rwp_gain=0.01)
    res = run_sequential_rietveld(frames, [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid, backward_propagation=True))
    minority = [f for f in res.frames if "new_CaTeO3" in f.phase_names and f.axis_value != 400.0]
    assert minority, "delta を含む少数フレームが無い"
    # consolidation で onset 域 poison (誤セル BAD, Rwp 25) が良いセル (a≈13.3) + Rwp≤10 に更新される
    assert all(f.refined_cells["new_CaTeO3"][0] == pytest.approx(13.3) for f in minority)
    assert all(f.rwp <= 10.0 + 1e-9 for f in minority)


def test_backward_propagation_disabled_keeps_forward_onset():
    """backward_propagation=False なら順方向の onset のまま (逆伝播しない)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            return _result(8.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.6, "new_CaTeO3": 0.4})
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 3 else 20.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(delta, {"source": "mp", "formula": "CaTeO3"})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.05)
    res = run_sequential_rietveld(
        _frames(4), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid, backward_propagation=False),
    )
    ap = next(a for a in res.appearances if a.phase_name == "new_CaTeO3")
    assert ap.frame_index == 3  # 逆伝播なし → 順方向 onset のまま
    by_axis = {f.axis_value: f for f in res.frames}
    assert "new_CaTeO3" not in by_axis[320.0].phase_names  # frame1 は逆伝播されない


def test_snr_trigger_fires_on_significant_residual():
    """残差 S/N トリガ: Rwp ジャンプがなくても、残差に有意な未説明ピークがあれば新相探索を発火する。"""
    import numpy as np

    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    tt = np.linspace(12.0, 70.0, 2000)
    sigma = np.full(tt.size, 10.0)
    # 有意な未説明ピーク (S/N ~20) を持つ残差 (Rwp は一定=ジャンプなし)
    resid_peak = 400.0 * np.exp(-0.5 * ((tt - 40.0) / 0.15) ** 2)
    flat_resid = np.zeros(tt.size)

    def runner(frame, phases, initial_cells):
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            # delta 追加で残差平坦化 + Rwp 改善
            return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.6, "new_CaTeO3": 0.4},
                           residual=(tt, flat_resid, sigma))
        # 単相: Rwp は一定 (12.0) だが残差に未説明ピーク → S/N トリガ
        return _result(12.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0},
                       residual=(tt, resid_peak, sigma))

    calls = {"finder": 0}

    def finder(frame, elements, exclude, workdir, known_phases=()):
        calls["finder"] += 1
        return [(delta, {"source": "mp", "formula": "CaTeO3"})]

    # trigger_rwp_ratio を大きくして Rwp ジャンプは無効化 → S/N トリガのみで発火することを見る
    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.03, min_rwp_gain=0.01,
                        trigger_rwp_ratio=100.0, snr_trigger=8.0)
    res = run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid, changepoint_window=99))
    assert calls["finder"] > 0  # S/N トリガで探索が発火した
    assert len(res.appearances) == 1  # delta 受理


def _snr_trigger_setup():
    """S/N トリガで finder を確実に発火させる runner/frames/pid を作る (warm-start 配線テスト共通)。"""
    import numpy as np

    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    tt = np.linspace(12.0, 70.0, 2000)
    sigma = np.full(tt.size, 10.0)
    resid_peak = 400.0 * np.exp(-0.5 * ((tt - 40.0) / 0.15) ** 2)
    flat = np.zeros(tt.size)

    def runner(frame, phases, initial_cells):
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.6, "new_CaTeO3": 0.4}, residual=(tt, flat, sigma))
        return _result(12.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0},
                       residual=(tt, resid_peak, sigma))

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.03, min_rwp_gain=0.01,
                        trigger_rwp_ratio=100.0, snr_trigger=8.0)
    return alpha, delta, runner, pid


def test_warm_start_passes_converted_known_phases_to_finder(monkeypatch):
    """warm_start: 現行相が phasespec_to_reference で変換され finder の known_phases に届く (一本化 B 配線)。"""
    from tsumugin.reference.model import ReferencePhase
    from tsumugin.search.peaks import Peak

    alpha, delta, runner, pid = _snr_trigger_setup()
    fake_ref = ReferencePhase(phase_id="alpha", formula="CaH2O4Te",
                              element_system=("Ca", "H", "O", "Te"),
                              peaks=(Peak(position=20.0, height=100.0),), energy_above_hull=None)
    seen_cells: dict[str, object] = {}

    def fake_convert(phase_spec, *, refined_cell=None, wavelength=1.5406, **_):
        seen_cells["cell"] = refined_cell  # base_result の精密化格子が渡ること
        return fake_ref if phase_spec.phase_name == "alpha" else None

    monkeypatch.setattr("tsumugin.insitu.engine.phasespec_to_reference", fake_convert)

    received: dict[str, object] = {}

    def finder(frame, elements, exclude, workdir, known_phases=()):
        received["known"] = list(known_phases)
        return [(delta, {"source": "mp", "formula": "CaTeO3"})]

    run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                            config=SequentialConfig(phase_id=pid, changepoint_window=99))
    assert received["known"] == [fake_ref]  # 変換された現行相が finder へ届いた
    # 精密化格子 (14.8,...) が変換器へ渡ったこと (CIF 素でなく現フレーム格子で減算)
    assert seen_cells["cell"] == (14.8, 6.8, 8.0, 90.0, 90.0, 90.0)


def test_warm_start_disabled_still_supplies_known_phases_to_finder(monkeypatch):
    """warm_start_known_phases=False でも現行相の参照列は finder へ渡す (整合先に必要)。

    このフラグが制御するのは**同定戦略 A/B** (identify-all-then-exclude か 減算してから同定か)
    だけで、異方セルプリアラインの**整合先**は同定戦略と無関係な「モデルの格子」の話。A でも
    既知相を引いた残差が要る (引けないと少数相のセルが支配相へ引っ張られて壊れる)。
    A/B の切り替えは既定 finder が `identify_new_phases(known_phases=)` へ渡す段で行う。

    ⚠ 旧契約 (フラグ off なら変換せず () を渡す) からの意図的な変更。旧契約のままだと A では
    `make_residual_cell_refiner` が整合先を作れず**セル補正を丸ごと諦める** (`prealign_basis`
    = "skipped") ため、A が B より構造的に不利になる。実測でも生パターン整合 27.58 / 補正なし
    32.24 と、補正なしが最悪 (`docs` の frame180 比較表)。
    """
    from tsumugin.reference.model import ReferencePhase
    from tsumugin.search.peaks import Peak

    alpha, delta, runner, pid = _snr_trigger_setup()
    pid = replace_pid(pid, warm_start_known_phases=False)
    fake_ref = ReferencePhase(phase_id="alpha", formula="CaH2O4Te",
                              element_system=("Ca", "H", "O", "Te"),
                              peaks=(Peak(position=20.0, height=100.0),), energy_above_hull=None)
    monkeypatch.setattr(
        "tsumugin.insitu.engine.phasespec_to_reference", lambda *a, **k: fake_ref
    )
    received: dict[str, object] = {}

    def finder(frame, elements, exclude, workdir, known_phases=()):
        received["known"] = list(known_phases)
        return [(delta, {"source": "mp", "formula": "CaTeO3"})]

    run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                            config=SequentialConfig(phase_id=pid, changepoint_window=99))
    assert received["known"] == [fake_ref]


def test_default_finder_gates_identification_warm_start_only(monkeypatch, tmp_path):
    """A/B スイッチは `identify_new_phases(known_phases=)` にだけ効き、整合先には効かない。"""
    from tsumugin.insitu.engine import _default_phase_finder

    _tt, _inten, captured, seen, known = _prealign_wiring_setup(monkeypatch, tmp_path)

    def fake_identify(*a, **kw):
        captured["cell_refiner"] = kw.get("cell_refiner")
        captured["known_phases"] = list(kw.get("known_phases") or ())
        return ()

    monkeypatch.setattr("tsumugin.insitu.phaseid.identify_new_phases", fake_identify)
    frame = FrameSpec(data_path="f0.xrdml", axis_value=180.0)

    off = _default_phase_finder(
        PhaseIdConfig(elements=("Ca", "Te", "O"), warm_start_known_phases=False)
    )
    off(frame, ["Ca", "Te", "O"], ["alpha"], str(tmp_path), [known])
    assert captured["known_phases"] == []          # 同定は静的 (A)
    assert captured["cell_refiner"] is not None    # 整合先は残差のまま
    captured["cell_refiner"]("dummy.cif")
    assert seen and seen[0]["subtract_bg"] is False  # 残差経路を通っている

    on = _default_phase_finder(PhaseIdConfig(elements=("Ca", "Te", "O")))
    on(frame, ["Ca", "Te", "O"], ["alpha"], str(tmp_path), [known])
    assert captured["known_phases"] == [known]


def test_warm_start_unconvertible_phase_falls_back_to_empty(monkeypatch):
    """変換不能 (None) な現行相は除かれ known_phases=() へ縮退する (安全側フォールバック・非回帰)。"""
    alpha, delta, runner, pid = _snr_trigger_setup()
    monkeypatch.setattr(
        "tsumugin.insitu.engine.phasespec_to_reference", lambda *a, **k: None
    )
    received: dict[str, object] = {}

    def finder(frame, elements, exclude, workdir, known_phases=()):
        received["known"] = list(known_phases)
        return [(delta, {"source": "mp", "formula": "CaTeO3"})]

    res = run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid, changepoint_window=99))
    assert received["known"] == []  # 変換不能は空集合へ縮退
    assert len(res.appearances) == 1  # 静的同定として delta は受理される (非回帰)


def replace_pid(pid, **changes):
    from dataclasses import replace

    return replace(pid, **changes)


def test_accept_new_phase_despite_old_phase_validity_fail():
    """③ 受理閾値: 旧相ドリフトで trial.validity=False でも、新相の Rwp 改善+分率+セル健全なら受理。

    転移域で alpha のセルが急変し全相 validity が fail するが、それで delta を巻き添え棄却しない。
    """
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            # delta 追加で Rwp 改善するが validity は False (旧相 alpha のドリフト)
            return _result(24.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                  "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.6, "new_CaTeO3": 0.4}, valid=False)
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 2 else 30.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)},
                       {"alpha": 1.0}, valid=False)

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(delta, {"source": "materials_project", "formula": "CaTeO3", "dara_score": 0.01})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.03, min_rwp_gain=0.01)
    res = run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid))
    assert len(res.appearances) == 1  # delta 受理 (旧相 validity fail に巻き添えされない)
    assert res.appearances[0].phase_name == "new_CaTeO3"


def test_require_validity_restores_strict_rejection():
    """require_validity=True なら従来通り trial.validity=False で棄却 (後方互換の厳格モード)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            return _result(24.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                  "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.6, "new_CaTeO3": 0.4}, valid=False)
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 2 else 30.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)},
                       {"alpha": 1.0}, valid=True)

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(delta, {"source": "mp", "formula": "CaTeO3"})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.03, require_validity=True)
    res = run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid))
    assert res.appearances == ()  # validity fail で棄却


def test_bic_acceptance_opt_in_accepts_real_phase():
    """bic_acceptance=True (opt-in): 実相 (大きな gof 改善) を bic で採用する。"""
    from tsumugin.insitu.engine import _accept_new_phase

    base = _result(40.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0},
                   gof=4.0, n_obs=2000)
    trial = _result(33.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                           "new_delta": (13.3, 6.5, 8.1, 90, 90, 90)},
                    {"alpha": 0.9, "new_delta": 0.1}, gof=3.3, n_obs=2000)
    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), bic_acceptance=True, frac_min=0.03)
    assert _accept_new_phase(trial, "new_delta", 40.0, 33.0, 0.1, pid, base) is True


def test_bic_acceptance_permissive_vs_min_rwp_gain():
    """ベンチマーク知見: 大 n_obs では bic は min_rwp_gain より寛容 (罰が chi2 スケールに対し微小)。

    0.3% しか Rwp が下がらない相を、min_rwp_gain=1% は棄却するが bic は採用する (罰 91 << chi2 改善 213)。
    → forward-pass の既定は相対 Rwp (過剰適合ガード)、bic は opt-in。
    """
    from tsumugin.insitu.engine import _accept_new_phase

    base = _result(30.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0},
                   gof=3.0, n_obs=2000)
    trial = _result(29.91, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                            "new_junk": (5.0, 5.0, 5.0, 90, 90, 90)},
                    {"alpha": 0.6, "new_junk": 0.4}, gof=2.991, n_obs=2000)
    rwp_pid = PhaseIdConfig(elements=("Ca", "Te", "O"), bic_acceptance=False,
                            min_rwp_gain=0.01, frac_min=0.03)
    bic_pid = PhaseIdConfig(elements=("Ca", "Te", "O"), bic_acceptance=True, frac_min=0.03)
    # 相対 Rwp (既定): 0.3% < 1% で棄却
    assert _accept_new_phase(trial, "new_junk", 30.0, 29.91, 0.4, rwp_pid, base) is False
    # bic (opt-in): 罰より chi2 改善が大きく採用 (寛容 = forward-pass の既定にしない理由)
    assert _accept_new_phase(trial, "new_junk", 30.0, 29.91, 0.4, bic_pid, base) is True


def test_reject_new_phase_when_rwp_gain_below_threshold():
    """相対 Rwp 改善が min_rwp_gain 未満なら棄却 (過剰適合ガード)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    junk = PhaseSpec(structure_path="junk.cif", phase_name="new_junk")
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        if "new_junk" in [p.phase_name for p in phases]:
            # 分率・セルは OK だが Rwp がほぼ下がらない (0.3% < 1%)
            return _result(29.91, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                   "new_junk": (5.0, 5.0, 5.0, 90, 90, 90)},
                           {"alpha": 0.6, "new_junk": 0.4})
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 2 else 30.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(junk, {"source": "mp", "formula": "JUNK"})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.03, min_rwp_gain=0.01)
    res = run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid))
    assert res.appearances == ()  # Rwp 改善不足で棄却


def test_auto_add_phase_rejected_when_not_improving():
    """新相を試しても Rwp が改善しなければ棄却し相集合は不変 (可逆・過剰適合ガード)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    junk = PhaseSpec(structure_path="junk.cif", phase_name="junk")

    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        if "junk" in names:
            return _result(19.5, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                  "junk": (5, 5, 5, 90, 90, 90)},
                           {"alpha": 0.99, "junk": 0.01})  # 改善わずか・分率も小
        rwp = 9.0 if frame.axis_value < 340 else 20.0
        return _result(rwp, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(junk, {"source": "mp"})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.02)
    res = run_sequential_rietveld(
        _frames(3), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid),
    )
    assert res.appearances == ()
    assert res.phase_names == ("alpha",)
    assert res.frames[2].rwp == 20.0  # 棄却なので base のまま


def test_accepted_phase_formula_excluded_next_frames():
    """採用した新相の組成式が以降フレームの finder exclude に入り再同定されない (既知相除外)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_delta")
    excludes_seen = []

    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        if "new_delta" in names:
            # 二相の Rwp は軸とともに上昇 (相がさらに成長=Rwp が動くと再探索がかかる)。
            rwp = 7.0 + 0.1 * (frame.axis_value - 340)
            return _result(rwp, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_delta": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.6, "new_delta": 0.4})
        # 単相: 0,1 良好 (9.0)、frame2 (340) でジャンプ (22.0)
        rwp = 9.0 if frame.axis_value < 340 else 22.0
        return _result(rwp, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        excludes_seen.append((frame.axis_value, tuple(exclude)))
        # formula が exclude 済みなら空を返す (再追加を防ぐ = 既知相除外の効果)。
        if "CaTeO3" in exclude:
            return []
        return [(delta, {"source": "materials_project", "formula": "CaTeO3", "dara_score": 0.5})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.02)
    res = run_sequential_rietveld(_frames(6), [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid))
    assert len(res.appearances) == 1  # delta は 1 回だけ採用 (再探索では除外され再追加なし)
    # 採用後 (axis>340) の再探索で exclude に採用相 formula "CaTeO3" が入る
    later = [ex for axis, ex in excludes_seen if axis > 340.0]
    assert later, "採用後フレームで finder が再度呼ばれていない"
    assert all("CaTeO3" in ex for ex in later)


def test_ledger_records_and_verifies():
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    ledger = Ledger()

    def runner(frame, phases, initial_cells):
        return _result(9.0, {"alpha": (5, 5, 5, 90, 90, 90)}, {"alpha": 1.0})

    res = run_sequential_rietveld(_frames(2), [alpha], runner=runner, ledger=ledger)
    assert res.ledger is ledger
    assert ledger.verify() is True
    kinds = [e.kind for e in ledger.entries]
    assert "m9_seq_start" in kinds
    assert kinds.count("m9_seq_frame") == 2
    assert "m9_seq_done" in kinds


def test_max_frames_limits():
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")

    def runner(frame, phases, initial_cells):
        return _result(9.0, {"alpha": (5, 5, 5, 90, 90, 90)}, {"alpha": 1.0})

    res = run_sequential_rietveld(_frames(10), [alpha], runner=runner,
                                  config=SequentialConfig(max_frames=3))
    assert len(res.frames) == 3


def test_determinism_identical_runs():
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")

    def runner(frame, phases, initial_cells):
        return _result(9.0 + frame.frame_index if hasattr(frame, "frame_index") else 9.0,
                       {"alpha": (5, 5, 5, 90, 90, 90)}, {"alpha": 1.0})

    r1 = run_sequential_rietveld(_frames(4), [alpha], runner=runner)
    r2 = run_sequential_rietveld(_frames(4), [alpha], runner=runner)
    assert [f.rwp for f in r1.frames] == [f.rwp for f in r2.frames]
    assert r1.phase_names == r2.phase_names


# --- Issue #52: make_gsas_runner recipe injection ---------------------------------------------


def test_make_gsas_runner_custom_recipe_passthrough(monkeypatch):
    """recipe= を注入すると build_recipe を呼ばずそのまま run_auto_rietveld に渡る。"""
    from tsumugin.autorietveld.model import Geometry, RefinementStage, Radiation
    from tsumugin.insitu.engine import make_gsas_runner

    captured: dict[str, object] = {}

    def fake_run(histograms, phases, *, recipe=None, max_cyc=12, initial_cells=None, **kwargs):
        captured["recipe"] = recipe
        captured["max_cyc"] = max_cyc
        captured["initial_cells"] = initial_cells
        return object()  # sentinel: run_auto_rietveld の戻り値をそのまま返す

    def boom_build_recipe(*a, **k):
        raise AssertionError("recipe= 指定時は build_recipe を呼んではいけない")

    monkeypatch.setattr("tsumugin.autorietveld.engine.run_auto_rietveld", fake_run)
    monkeypatch.setattr("tsumugin.autorietveld.recipe.build_recipe", boom_build_recipe)

    custom_recipe = (
        RefinementStage(label="scale+bg", flags={"scale": True, "background": {"coeffs": 8}},
                        note=""),
    )
    frame = FrameSpec(data_path="dummy.xye", data_format="XYE", axis_value=300.0)
    phase = PhaseSpec(structure_path="dummy.cif", phase_name="alpha")
    initial_cells = {"alpha": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}

    runner = make_gsas_runner(
        instrument_path="dummy.instprm",
        radiation=Radiation.XRAY_SYNCHROTRON,
        geometry=Geometry.DEBYE_SCHERRER,
        recipe=custom_recipe,
    )
    result = runner(frame, [phase], initial_cells)

    assert captured["recipe"] is custom_recipe
    assert result is not None
    assert captured["max_cyc"] == 12
    assert captured["initial_cells"] == initial_cells


def test_make_gsas_runner_default_recipe_unchanged(monkeypatch):
    """recipe 未指定なら従来通り build_recipe で組み立てた既定レシピが渡る (非回帰)。"""
    from tsumugin.autorietveld.model import Geometry, RefinementStage, Radiation
    from tsumugin.autorietveld.recipe import build_recipe
    from tsumugin.insitu.engine import make_gsas_runner

    captured: dict[str, object] = {}

    def fake_run(histograms, phases, *, recipe=None, max_cyc=12, initial_cells=None, **kwargs):
        captured["recipe"] = recipe
        captured["histograms"] = list(histograms)
        captured["phases"] = list(phases)
        return object()

    monkeypatch.setattr("tsumugin.autorietveld.engine.run_auto_rietveld", fake_run)

    frame = FrameSpec(data_path="dummy.xye", data_format="XYE", axis_value=300.0)
    phase = PhaseSpec(structure_path="dummy.cif", phase_name="alpha")

    runner = make_gsas_runner(
        instrument_path="dummy.instprm",
        radiation=Radiation.XRAY_SYNCHROTRON,
        geometry=Geometry.DEBYE_SCHERRER,
    )
    runner(frame, [phase], None)

    recipe = captured["recipe"]
    assert recipe is not None
    assert isinstance(recipe, tuple)
    assert len(recipe) > 0
    assert all(isinstance(stage, RefinementStage) for stage in recipe)
    expected = build_recipe(captured["histograms"], captured["phases"], background_coeffs=6)
    assert recipe == expected


def test_make_gsas_runner_max_cyc_and_initial_cells_passthrough(monkeypatch):
    """max_cyc/initial_cells は recipe 注入の有無に関係なく従来通り run_auto_rietveld に渡る。"""
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_gsas_runner

    captured: dict[str, object] = {}

    def fake_run(histograms, phases, *, recipe=None, max_cyc=12, initial_cells=None, **kwargs):
        captured["max_cyc"] = max_cyc
        captured["initial_cells"] = initial_cells
        return object()

    monkeypatch.setattr("tsumugin.autorietveld.engine.run_auto_rietveld", fake_run)

    frame = FrameSpec(data_path="dummy.xye", data_format="XYE", axis_value=300.0)
    phase = PhaseSpec(structure_path="dummy.cif", phase_name="alpha")
    initial_cells = {"alpha": (6.0, 6.0, 6.0, 90.0, 90.0, 90.0)}

    runner = make_gsas_runner(
        instrument_path="dummy.instprm",
        radiation=Radiation.XRAY_SYNCHROTRON,
        geometry=Geometry.DEBYE_SCHERRER,
        max_cyc=5,
    )
    runner(frame, [phase], initial_cells)

    assert captured["max_cyc"] == 5
    assert captured["initial_cells"] == initial_cells


# --- Issue #93: make_gsas_runner → run_auto_rietveld の auto_freeze_minor_cells 配線 (#80) ------


def test_make_gsas_runner_auto_freeze_minor_cells_passthrough(monkeypatch):
    """auto_freeze_minor_cells= を注入すると run_auto_rietveld へそのまま転送される (Issue #80/#93)。"""
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_gsas_runner

    captured: dict[str, object] = {}

    def fake_run(histograms, phases, *, auto_freeze_minor_cells=None, **kwargs):
        captured["auto_freeze_minor_cells"] = auto_freeze_minor_cells
        return object()

    monkeypatch.setattr("tsumugin.autorietveld.engine.run_auto_rietveld", fake_run)

    frame = FrameSpec(data_path="dummy.xye", data_format="XYE", axis_value=300.0)
    phase = PhaseSpec(structure_path="dummy.cif", phase_name="alpha")

    runner = make_gsas_runner(
        instrument_path="dummy.instprm",
        radiation=Radiation.XRAY_SYNCHROTRON,
        geometry=Geometry.DEBYE_SCHERRER,
        auto_freeze_minor_cells=0.2,
    )
    runner(frame, [phase], None)

    assert captured["auto_freeze_minor_cells"] == pytest.approx(0.2)


def test_make_gsas_runner_auto_freeze_minor_cells_default_none(monkeypatch):
    """未指定なら None が渡る (= run_auto_rietveld の従来動作, 非回帰)。"""
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_gsas_runner

    captured: dict[str, object] = {}

    def fake_run(histograms, phases, *, auto_freeze_minor_cells=None, **kwargs):
        captured["auto_freeze_minor_cells"] = auto_freeze_minor_cells
        return object()

    monkeypatch.setattr("tsumugin.autorietveld.engine.run_auto_rietveld", fake_run)

    frame = FrameSpec(data_path="dummy.xye", data_format="XYE", axis_value=300.0)
    phase = PhaseSpec(structure_path="dummy.cif", phase_name="alpha")

    runner = make_gsas_runner(
        instrument_path="dummy.instprm",
        radiation=Radiation.XRAY_LAB,
        geometry=Geometry.BRAGG_BRENTANO,
    )
    runner(frame, [phase], None)

    assert captured["auto_freeze_minor_cells"] is None


# --- G1: 残差レポートのフレームへの引き回し (§4.5 到達可能性) ------------------------------


def _synthetic_residual(n=64):
    """(two_theta, residual, sigma) — 1 点だけ大きな未説明ピークを持つ合成残差。"""
    tt = [10.0 + 0.05 * i for i in range(n)]
    resid = [0.0] * n
    resid[32] = 500.0  # 未説明ピーク (calc 不足)
    sigma = [10.0] * n
    return tt, resid, sigma


def test_frame_result_carries_residual_report():
    """runner の残差配列からフレーム毎の ResidualReport が組み立てられる (③ の J2/J3 入力)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    tt, resid, sigma = _synthetic_residual()

    def runner(frame, phases, initial_cells):
        return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0},
                       residual=(tt, resid, sigma))

    res = run_sequential_rietveld(_frames(2), [alpha], runner=runner)
    for f in res.frames:
        assert f.residual_report is not None
        assert f.residual_report.top_features[0].two_theta == pytest.approx(10.0 + 0.05 * 32)
        assert f.residual_report.top_features[0].residual == pytest.approx(500.0)


def test_frame_result_residual_report_none_without_residual_arrays():
    """残差フィールドが空 (スタブ runner/旧構築) なら None (後方互換・キーは常に存在)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")

    def runner(frame, phases, initial_cells):
        return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    res = run_sequential_rietveld(_frames(2), [alpha], runner=runner)
    assert all(f.residual_report is None for f in res.frames)


def test_rebuilt_frame_recomputes_residual_report():
    """_consolidate_phase_cells の再精密化フレームも再計算した残差レポートを持つ (古い報告を残さない)。"""
    from tsumugin.insitu.engine import _rebuild_frame

    tt, resid, sigma = _synthetic_residual()
    fr_before = run_sequential_rietveld(
        _frames(1), [PhaseSpec("alpha.cif", "alpha")],
        runner=lambda f, p, c: _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)},
                                       {"alpha": 1.0}),
    ).frames[0]
    assert fr_before.residual_report is None

    res = _result(7.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0},
                  residual=(tt, resid, sigma))
    rebuilt = _rebuild_frame(res, fr_before, ("alpha",))
    assert rebuilt.residual_report is not None
    assert rebuilt.residual_report.top_features[0].residual == pytest.approx(500.0)


# ---------------------------------------------------------------------------
# 出版値の引き継ぎ (Issue #96 レビュー HIGH-2)
# ---------------------------------------------------------------------------
# `AutoRietveldResult` は GSAS から重量分率 ± esd と格子 esd を持ち帰るが、フレームへ**引き継が
# なければ** `seq_result_to_dict` が幾ら serialize しても空 dict しか出ない (② に配線しても
# 中身が無ければ ③ にとって「無い」のと同じ)。operando の主要な報告値がここを通る。


def test_frame_carries_publication_values_from_result():
    """精密化結果の重量分率 ± esd / 格子 esd がフレームに引き継がれること。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    beta = PhaseSpec(structure_path="beta.cif", phase_name="beta")
    cells = {"alpha": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0), "beta": (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)}

    def runner(frame, phases, initial_cells):
        return AutoRietveldResult(
            stage_results=(), final_rwp=7.0, final_gof=1.1,
            refined_cells=cells, validity=ValidityReport(passed=True),
            phase_fractions={"alpha": 0.656, "beta": 0.344},
            phase_weight_fractions={"alpha": 0.472, "beta": 0.528},
            phase_weight_fraction_esd={"alpha": 0.006, "beta": 0.006},
            cell_esd={"alpha": (0.0002, 0.0002, 0.0002, 0.0, 0.0, 0.0)},
        )

    out = run_sequential_rietveld(_frames(2), [alpha, beta], runner=runner)

    for fr in out.frames:
        assert fr.phase_weight_fractions == {"alpha": 0.472, "beta": 0.528}
        assert fr.phase_weight_fraction_esd == {"alpha": 0.006, "beta": 0.006}
        assert fr.cell_esd == {"alpha": (0.0002, 0.0002, 0.0002, 0.0, 0.0, 0.0)}
        # Scale 値 (相対比較用) は従来通り別に持つ
        assert fr.phase_fractions == {"alpha": 0.656, "beta": 0.344}


def test_frame_publication_values_default_empty_for_stub_runner():
    """出版値を持たない runner (スタブ/旧構築) は空 dict へ縮退する (後方互換)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    cells = {"alpha": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}

    def runner(frame, phases, initial_cells):
        return _result(8.0, cells, {"alpha": 1.0})

    out = run_sequential_rietveld(_frames(2), [alpha], runner=runner)

    for fr in out.frames:
        assert fr.phase_weight_fractions == {}
        assert fr.phase_weight_fraction_esd == {}
        assert fr.cell_esd == {}


# ---------------------------------------------------------------------------
# 同定スコアゲート: 残差を説明していない候補 (score ≤ 0) を試行にすら回さない
# ---------------------------------------------------------------------------


def _two_candidate_setup():
    """delta (正スコア) と偽相 (負スコア) の 2 候補を返す finder + runner。

    偽相の方が Rwp を下げる — 「受理基準を満たす中で最小 Rwp」の選択規則だけでは偽相が勝つ。
    これは実測の病理そのもの (Ca-Te-O 系で Dara スコア負の Ca3TeO6/CaTe3O8 が delta に勝った)。
    """
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    fake = PhaseSpec(structure_path="fake.cif", phase_name="new_Ca3TeO6")

    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        if "new_Ca3TeO6" in names:  # 偽相の方が Rwp は下がる (母数が増えるので当然)
            return _result(7.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_Ca3TeO6": (11.0, 11.0, 11.0, 90, 90, 90)},
                           {"alpha": 0.6, "new_Ca3TeO6": 0.4})
        if "new_CaTeO3" in names:
            return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.7, "new_CaTeO3": 0.3})
        i = call["n"]
        call["n"] += 1
        rwp = 9.0 if i < 2 else 20.0
        return _result(rwp, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [
            (delta, {"source": "materials_project", "formula": "CaTeO3", "dara_score": 0.082}),
            (fake, {"source": "materials_project", "formula": "Ca3TeO6", "dara_score": -0.024}),
        ]

    return alpha, runner, finder


def test_negative_score_candidate_wins_on_rwp_without_the_gate():
    """ゲート無効 (負スコアも許す) なら偽相が Rwp で勝ってしまう — 病理の再現。"""
    alpha, runner, finder = _two_candidate_setup()
    pid = PhaseIdConfig(
        elements=("Ca", "Te", "O"), frac_min=0.02, trigger_rwp_ratio=1.25,
        min_identify_score=None,
    )
    res = run_sequential_rietveld(
        _frames(3), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid),
    )
    assert res.appearances[0].phase_name == "new_Ca3TeO6"


def test_identify_score_gate_keeps_only_candidates_that_explain_residual():
    """既定 (score > 0 を要求) なら偽相は試行にすら回らず delta が採用される。

    Dara スコアが負 = 「その候補を入れると未説明強度がむしろ増える」= 残差を説明していない。
    Rwp は母数増で必ず下がるので、Rwp で選ぶ前にスコアで足切りする (CLAUDE.md の
    「相数は Rwp でなく」の規律を候補選択にも適用する)。
    """
    alpha, runner, finder = _two_candidate_setup()
    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.02, trigger_rwp_ratio=1.25)
    res = run_sequential_rietveld(
        _frames(3), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid),
    )
    assert res.appearances[0].phase_name == "new_CaTeO3"
    # 足切りは ledger に残す (提案≠適用・監査可能)
    skipped = [e for e in res.ledger.entries if e.kind == "m9_phaseid_skipped"]
    assert skipped and skipped[0].payload["candidate"] == "new_Ca3TeO6"


def test_candidates_without_a_score_are_not_filtered():
    """スコアを持たない供給元 (スタブ/別供給元) は足切りしない (fail open, 非回帰)。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")

    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.7, "new_CaTeO3": 0.3})
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 2 else 20.0,
                       {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(delta, {"source": "materials_project"})]  # dara_score なし

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.02, trigger_rwp_ratio=1.25)
    res = run_sequential_rietveld(
        _frames(3), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid),
    )
    assert res.appearances[0].phase_name == "new_CaTeO3"


# ---------------------------------------------------------------------------
# 既定 finder のプリアライン整合先 (Issue #20 続き): 生パターンでなく既知相減算残差
# ---------------------------------------------------------------------------


def _prealign_wiring_setup(monkeypatch, tmp_path):
    """`_default_phase_finder` を MP/pymatgen なしで走らせる足場 (境界を全てスタブ)。"""
    import numpy as np

    from tsumugin.reference.model import ReferencePhase
    from tsumugin.search.peaks import Peak

    class _Client:
        def search(self, elements):
            return []

    monkeypatch.setattr("tsumugin.mp.client.MPRestClient", _Client)
    monkeypatch.setattr("tsumugin.mp.provider.MPReferenceProvider", lambda c: object())
    monkeypatch.setattr("tsumugin.insitu.phaseid.MPMaterializer", lambda c: object())

    # 2 相パターン: 既知相 alpha (20°/40° 強) + 未知相 (30° 弱)
    tt = np.arange(15.0, 60.0, 0.02)
    inten = np.zeros_like(tt)
    for c, h in ((20.0, 1000.0), (30.0, 100.0), (40.0, 1000.0)):
        inten += h * np.exp(-0.5 * ((tt - c) / (0.15 / 2.3548)) ** 2)
    monkeypatch.setattr("tsumugin.reference.io.load_pattern", lambda *a, **k: (tt, inten))

    captured: dict[str, object] = {}

    def fake_identify(*a, **kw):
        captured["cell_refiner"] = kw.get("cell_refiner")
        return ()

    monkeypatch.setattr("tsumugin.insitu.phaseid.identify_new_phases", fake_identify)

    seen: list[dict] = []

    class _Sol:
        cell = (9.0, 9.0, 9.0, 90.0, 90.0, 90.0)
        n_used = 12

    def fake_prealign(path, two_theta, intensity, **kw):
        seen.append({"intensity": np.asarray(intensity), **kw})
        return _Sol()

    monkeypatch.setattr(
        "tsumugin.autorietveld.cell_refine.prealign_cell_from_structure", fake_prealign
    )
    known = ReferencePhase(
        phase_id="alpha", formula="Alpha", element_system=("Ca", "O", "Te"),
        peaks=(Peak(position=20.0, height=1000.0), Peak(position=40.0, height=1000.0)),
        energy_above_hull=None,
    )
    return tt, inten, captured, seen, known


def test_default_finder_prealigns_against_known_phase_residual(monkeypatch, tmp_path):
    """既知相があるフレームでは、プリアラインは残差 (既知相を引いた後) を見る。

    生パターンへ整合すると FoM が支配相のピークに占められ少数相のセルを**悪化**させる
    (実測 CaTeO3 frame180: delta 最大軸誤差 3.42%→4.21%)。
    """
    import numpy as np

    from tsumugin.insitu.engine import _default_phase_finder

    tt, inten, captured, seen, known = _prealign_wiring_setup(monkeypatch, tmp_path)
    pid = PhaseIdConfig(elements=("Ca", "Te", "O"))
    finder = _default_phase_finder(pid)
    frame = FrameSpec(data_path="f0.xrdml", axis_value=180.0, two_theta_limits=(15.0, 59.0))

    finder(frame, ["Ca", "Te", "O"], ["alpha"], str(tmp_path), [known])

    refiner = captured["cell_refiner"]
    assert refiner is not None, "既知相を引ける場合はプリアラインを行う"
    assert refiner("dummy.cif") == (9.0, 9.0, 9.0, 90.0, 90.0, 90.0)

    def _h(vec, pos):
        return float(vec[np.abs(tt - pos) <= 0.5].max())

    residual = seen[0]["intensity"]
    assert _h(residual, 20.0) < 0.1 * _h(inten, 20.0), "既知相のピークが残差に残っている"
    assert _h(residual, 40.0) < 0.1 * _h(inten, 40.0)
    assert _h(residual, 30.0) > 0.5 * _h(inten, 30.0), "未知相のピークまで削られている"
    assert seen[0]["subtract_bg"] is False  # 残差は背景減算済 (二重減算しない)
    assert seen[0]["two_theta_range"] == (15.0, 59.0)


def test_default_finder_skips_prealign_when_known_phases_unavailable(monkeypatch, tmp_path):
    """既存相があるのに減算できない (warm-start 不能) なら、プリアラインを行わない (等方 strain 維持)。"""
    from tsumugin.insitu.engine import _default_phase_finder

    _tt, _inten, captured, seen, _known = _prealign_wiring_setup(monkeypatch, tmp_path)
    finder = _default_phase_finder(PhaseIdConfig(elements=("Ca", "Te", "O")))
    frame = FrameSpec(data_path="f0.xrdml", axis_value=180.0)

    finder(frame, ["Ca", "Te", "O"], ["alpha"], str(tmp_path), [])

    assert captured["cell_refiner"] is None
    assert seen == []


def test_default_finder_prealign_off_by_config(monkeypatch, tmp_path):
    """refine_new_phase_cell=False は従来どおり補正器を渡さない (非回帰)。"""
    from tsumugin.insitu.engine import _default_phase_finder

    _tt, _inten, captured, seen, known = _prealign_wiring_setup(monkeypatch, tmp_path)
    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), refine_new_phase_cell=False)
    finder = _default_phase_finder(pid)

    finder(FrameSpec(data_path="f0.xrdml", axis_value=180.0),
           ["Ca", "Te", "O"], ["alpha"], str(tmp_path), [known])

    assert captured["cell_refiner"] is None
    assert seen == []


def test_default_finder_reports_prealign_basis_in_evidence(monkeypatch, tmp_path):
    """整合先を meta に残す — ③ は `appearances[].evidence.prealign_basis` でセルの出所を追える。

    skills/insitu と operando-diagnosis PLAYBOOK がこのキーを見ろと指示しているため、
    キー自体が消えると **③ への指示が嘘になる** (誤った手順書は実装バグと同等に有害)。
    """
    from tsumugin.autorietveld.model import PhaseSpec as _PS
    from tsumugin.insitu.engine import _default_phase_finder
    from tsumugin.insitu.phaseid import IdentifiedPhase

    _tt, _inten, captured, _seen, known = _prealign_wiring_setup(monkeypatch, tmp_path)

    def fake_identify(*a, **kw):
        captured["cell_refiner"] = kw.get("cell_refiner")
        return (IdentifiedPhase(
            phase_spec=_PS("new.cif", "new_CaTeO3", format_hint="CIF"),
            phase_id="mp-1", formula="CaTeO3", score=1.0, strain=0.0,
            source="materials_project", refined_cell=(8.1, 6.5, 13.3, 90.0, 90.0, 90.0),
        ),)

    monkeypatch.setattr("tsumugin.insitu.phaseid.identify_new_phases", fake_identify)
    finder = _default_phase_finder(PhaseIdConfig(elements=("Ca", "Te", "O")))
    frame = FrameSpec(data_path="f0.xrdml", axis_value=180.0)

    (_spec, meta), = finder(frame, ["Ca", "Te", "O"], ["alpha"], str(tmp_path), [known])
    assert meta["prealign_basis"] == "residual"

    (_spec2, meta2), = finder(frame, ["Ca", "Te", "O"], ["alpha"], str(tmp_path), [])
    assert meta2["prealign_basis"] == "skipped"

    off = _default_phase_finder(
        PhaseIdConfig(elements=("Ca", "Te", "O"), refine_new_phase_cell=False)
    )
    (_spec3, meta3), = off(frame, ["Ca", "Te", "O"], ["alpha"], str(tmp_path), [known])
    assert meta3["prealign_basis"] == "off"


def test_phaseid_trial_ledger_records_cell_provenance():
    """試行 ledger にセルの出所 (strain / prealign_basis / refined_cell) を残す。

    相分率 ~0 で棄却された候補が「残差を説明できない相」なのか「セルがずれていて説明**できなかった**
    相」なのかは rwp/fraction だけでは切れない (実測: CaTeO3 [static] で delta が分率 1e-12 で棄却され、
    ledger からは原因が分からなかった)。
    """
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    delta = PhaseSpec(structure_path="delta.cif", phase_name="new_CaTeO3")
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        if "new_CaTeO3" in [p.phase_name for p in phases]:
            return _result(30.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                  "new_CaTeO3": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 1.0, "new_CaTeO3": 1e-12})  # 分率 ~0 で棄却される
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 2 else 20.0,
                       {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}, {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(delta, {"source": "mp", "formula": "CaTeO3", "strain": -0.031,
                         "prealign_basis": "residual",
                         "refined_cell": [8.1, 6.5, 13.3, 90.0, 90.0, 90.0]})]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), trigger_rwp_ratio=1.25)
    res = run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid))
    assert res.appearances == ()  # 分率 ~0 なので棄却
    trials = [e for e in res.ledger.entries if e.kind == "m9_phaseid_trial"]
    assert trials, "試行が ledger に残っていない"
    payload = dict(trials[0].payload)
    assert payload["accepted"] is False
    assert payload["strain"] == pytest.approx(-0.031)
    assert payload["prealign_basis"] == "residual"
    assert payload["refined_cell"] == [8.1, 6.5, 13.3, 90.0, 90.0, 90.0]


# ---------------- 候補の構造の誤り (原子ラベル重複) は候補の棄却 ----------------


def _dup_label_series(candidates, *, raise_for=("dup",), exc=None):
    """frame2 で Rwp がジャンプし ``candidates`` を試す系列。``raise_for`` の候補を含む trial で
    runner が送出する (既定は engine と同じ `DuplicateAtomLabelError`)。"""
    from tsumugin.errors import DuplicateAtomLabelError

    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    call = {"n": 0}

    def runner(frame, phases, initial_cells):
        names = [p.phase_name for p in phases]
        for bad in raise_for:
            if bad in names:
                raise exc or DuplicateAtomLabelError(
                    f"相 {bad!r}: 原子ラベルが重複しています {{'O1': [3, 4]}}"
                )
        if "good" in names:
            return _result(9.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90),
                                 "good": (13.3, 6.5, 8.1, 90, 90, 90)},
                           {"alpha": 0.7, "good": 0.3})
        i = call["n"]
        call["n"] += 1
        return _result(9.0 if i < 2 else 20.0, {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)},
                       {"alpha": 1.0})

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [
            (PhaseSpec(structure_path=f"{n}.cif", phase_name=n), {"dara_score": 0.5})
            for n in candidates
        ]

    pid = PhaseIdConfig(elements=("Ca", "Te", "O"), frac_min=0.02, trigger_rwp_ratio=1.25)
    return run_sequential_rietveld(
        _frames(4), [alpha], runner=runner, phase_finder=finder,
        config=SequentialConfig(phase_id=pid), ledger=Ledger(), save_gpx=False,
    )


def test_duplicate_labels_in_a_candidate_reject_only_that_candidate():
    """★候補 CIF の重複ラベルで系列ごと止めない — 止めるとそれまでの全フレームが ② で error dict に
    化ける。現行相は同じフレームの base 精密化を通っているので、重複は候補のもの。"""
    res = _dup_label_series(["dup", "good"])
    assert len(res.frames) == 4, "系列が最後まで回る"
    assert [a.phase_name for a in res.appearances] == ["good"], "別の候補は採用できる"
    refused = [e for e in res.ledger.entries if e.kind == "m9_phaseid_trial_refused"]
    assert [e.payload["candidate"] for e in refused] == ["dup"]
    assert refused[0].payload["error_type"] == "DuplicateAtomLabelError"
    assert any("dup" in w and "重複" in w for w in res.warnings), res.warnings


def test_all_candidates_refused_still_finishes_with_a_warning():
    res = _dup_label_series(["dup"])
    assert len(res.frames) == 4
    assert res.appearances == ()
    assert any("dup" in w for w in res.warnings), "棄却が黙って消えない"


def test_origin_choice_error_in_a_candidate_rejects_only_that_candidate():
    """★#293: 原点の設定を決められない候補 CIF (物質化 CIF 等) も候補の棄却 — 系列は止めない。"""
    from tsumugin.errors import OriginChoiceError

    res = _dup_label_series(
        ["dup", "good"], exc=OriginChoiceError("空間群 Fd-3m は原点の選択が 2 通りあり…")
    )
    assert len(res.frames) == 4
    assert [a.phase_name for a in res.appearances] == ["good"]
    refused = [e for e in res.ledger.entries if e.kind == "m9_phaseid_trial_refused"]
    assert [e.payload["error_type"] for e in refused] == ["OriginChoiceError"]


def test_other_trial_errors_are_not_swallowed():
    """対照: 捕まえるのは構造の誤りだけ (論理バグを候補の棄却に見せない)。"""
    with pytest.raises(RuntimeError, match="bug"):
        _dup_label_series(["dup"], exc=RuntimeError("bug"))


# --- #249 第 2 段: backend を選べる runner ファクトリ (make_runner) -------------------------------


def _capture_topas(monkeypatch):
    """TOPAS エンジンを捕捉スタブに差し替える (tc.exe を呼ばない)。"""
    captured: dict[str, object] = {}

    def fake_topas(histograms, phases, **kwargs):
        captured["histograms"] = list(histograms)
        captured["phases"] = list(phases)
        captured.update(kwargs)
        return object()

    def boom_gsas(*a, **k):
        raise AssertionError("backend='topas' なのに GSAS で回った")

    monkeypatch.setattr("tsumugin.topas.engine.run_topas_rietveld", fake_topas)
    monkeypatch.setattr("tsumugin.autorietveld.engine.run_auto_rietveld", boom_gsas)
    return captured


def test_make_runner_topas_forwards_the_warm_start_arguments(monkeypatch):
    """TOPAS の runner は逐次の初期値 3 つを `run_topas_rietveld` へ渡す (#249 第 1 段で受けられる)。"""
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner

    captured = _capture_topas(monkeypatch)
    runner = make_runner(
        backend="topas",
        instrument_path="sr.instprm",
        radiation=Radiation.XRAY_SYNCHROTRON,
        geometry=Geometry.DEBYE_SCHERRER,
        max_cyc=7,
        auto_freeze_minor_cells=0.2,
    )
    frame = FrameSpec(data_path="dummy.xye", data_format="XYE", axis_value=300.0)
    phase = PhaseSpec(structure_path="dummy.cif", phase_name="alpha")
    cells = {"alpha": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}

    runner(frame, [phase], cells, initial_fractions={"alpha": 1.0})

    assert captured["initial_cells"] == cells
    assert captured["initial_fractions"] == {"alpha": 1.0}
    assert captured["auto_freeze_minor_cells"] == pytest.approx(0.2)
    assert captured["max_cyc"] == 7
    hist = captured["histograms"][0]
    assert hist.instrument_path == "sr.instprm"
    assert hist.radiation is Radiation.XRAY_SYNCHROTRON


def test_make_runner_topas_uses_the_topas_default_recipe(monkeypatch):
    """既定レシピは**エンジンごと**: TOPAS は格子より先にプロファイル (`resolve_recipe_builder`)。

    GSAS の `build_recipe` を TOPAS に渡すと、幅が合わないまま格子を解放して悪化する
    (実測 garnet 23.6% 頭打ち、TOPAS 順なら 11.8%)。
    """
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner
    from tsumugin.topas.recipe import build_topas_recipe

    captured = _capture_topas(monkeypatch)

    def boom_build_recipe(*a, **k):
        raise AssertionError("TOPAS の runner が GSAS の既定レシピを組んだ")

    monkeypatch.setattr("tsumugin.autorietveld.recipe.build_recipe", boom_build_recipe)
    runner = make_runner(
        backend="topas", instrument_path="sr.instprm",
        radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
        background_coeffs=12,
    )
    runner(FrameSpec(data_path="d.xye", data_format="XYE"), [PhaseSpec("a.cif", "alpha")], None)

    expected = build_topas_recipe(captured["histograms"], captured["phases"], background_coeffs=12)
    assert captured["recipe"] == expected


def test_make_runner_default_backend_is_gsas(monkeypatch):
    """backend 未指定は GSAS (非回帰): `make_gsas_runner` と同じ runner が返る。"""
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner

    called: dict[str, object] = {}

    def fake_run(histograms, phases, **kwargs):
        called.update(kwargs)
        return object()

    def boom_topas(*a, **k):
        raise AssertionError("既定なのに TOPAS で回った")

    monkeypatch.setattr("tsumugin.autorietveld.engine.run_auto_rietveld", fake_run)
    monkeypatch.setattr("tsumugin.topas.engine.run_topas_rietveld", boom_topas)
    for backend in (None, "gsasii", " GSASII "):
        called.clear()
        runner = make_runner(
            backend=backend, instrument_path="x.instprm",
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
        )
        runner(FrameSpec(data_path="d.xye", data_format="XYE"), [PhaseSpec("a.cif", "alpha")], None)
        assert "recipe" in called, backend


def test_make_runner_unknown_backend_fails_at_construction():
    """綴り違いを GSAS へ黙って落とさない — 系列を回す前に止める。"""
    from tsumugin.autorietveld.backends import UnknownBackendError
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner

    with pytest.raises(UnknownBackendError):
        make_runner(
            backend="topaz", instrument_path="x.instprm",
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
        )


def test_make_runner_topas_plans_the_charge_constraint_per_frame(monkeypatch):
    """FR-318 の拘束は TOPAS でも GSAS と同じ計画 (`plan_frame_constraint`) を渡す。

    fix モードの単相フレーム: 目標 x を占有率の種にする。診断でも占有率から組成を導出するので
    事前警告 (``check_occupancy_uiso``) を立てる。以前は TOPAS で拘束を拒否していた。
    """
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner
    from tsumugin.insitu.model import ChargeConstraintConfig, TargetComposition
    from tsumugin.operando.coulometry import MobileSiteSpec

    captured = _capture_topas(monkeypatch)
    config = ChargeConstraintConfig(
        mobile_sites=(
            MobileSiteSpec(phase_name="mono", site_labels=("K",), multiplicities=(4.0,)),
        ),
        z_formula={"mono": 2.0},
    )
    runner = make_runner(
        backend="topas", instrument_path="x.instprm",
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
        charge_constraint=config,
    )
    frame = FrameSpec(data_path="f.xye", data_format="XYE", axis_value=1.0,
                      target_composition=TargetComposition(total=1.0, mode="fix"))
    runner(frame, [PhaseSpec(structure_path="m.cif", phase_name="mono")], None)
    assert captured["initial_occupancies"] == {"mono": {"K": pytest.approx(0.5)}}
    assert captured["check_occupancy_uiso"] is True
    assert runner._fr318_charge_constraint is config


def test_make_runner_topas_accepts_a_disabled_charge_constraint(monkeypatch):
    """無効な (mobile_sites 空の) 設定は拘束しないので通す。照合用に自己申告する。"""
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner
    from tsumugin.insitu.model import ChargeConstraintConfig

    _capture_topas(monkeypatch)
    config = ChargeConstraintConfig()
    runner = make_runner(
        backend="topas", instrument_path="x.instprm",
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
        charge_constraint=config,
    )
    assert runner._fr318_charge_constraint is config


def test_make_runner_topas_accepts_initial_fractions_keyword():
    """逐次エンジンはシグネチャで分率の種を渡すか決める — TOPAS の runner も受けると申告する。"""
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu._warmstart import runner_accepts_initial_fractions
    from tsumugin.insitu.engine import make_runner

    runner = make_runner(
        backend="topas", instrument_path="x.instprm",
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
    )
    assert runner_accepts_initial_fractions(runner)


def test_make_runner_rejects_a_boolean_threshold_at_construction():
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner

    with pytest.raises(TypeError, match="auto_freeze_minor_cells"):
        make_runner(
            backend="topas", instrument_path="x.instprm",
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
            auto_freeze_minor_cells=True,
        )



def _topas_result(rwp=9.0):
    """TOPAS の結果の形: 成果物はプロジェクト**ディレクトリ** (`project_path`)、`gpx_path` は空。"""
    from dataclasses import replace

    return replace(
        _result(rwp, {"alpha": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}, {"alpha": 1.0}),
        backend="topas", gpx_path="", project_path="runs/frame-topas",
    )


def test_frames_carry_the_engine_and_the_topas_project(monkeypatch):
    """TOPAS で回したフレームは `backend` と `project_path` を持つ (#249)。

    以前は `gpx_path` だけを写しており、TOPAS の系列は全フレームの成果物ハンドルが "" になって
    いた (③ が fit を開き直せない)。`gpx_path` に TOPAS のディレクトリを入れないのは、MEM 経路が
    .gpx を要求するため (`AutoRietveldResult.project_path` の注記)。
    """
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")

    def runner(frame, phases, initial_cells):
        return _topas_result()

    result = run_sequential_rietveld(_frames(2), [alpha], runner=runner)
    assert [f.backend for f in result.frames] == ["topas", "topas"]
    assert [f.project_path for f in result.frames] == ["runs/frame-topas"] * 2
    assert [f.gpx_path for f in result.frames] == ["", ""]


def test_frames_carry_the_refined_cifs_and_fit_patterns_and_reach_the_mcp_dict():
    """各フレームの精密化後 CIF と Ycalc ファイル (#294) がフレームと ② の系列出力に載る。"""
    from dataclasses import replace

    from tsumugin.mcp.insitu_tools import _result_from_dict, seq_result_to_dict

    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    cifs = {"alpha": "runs/frame-topas/refined_alpha.cif"}
    fits = ("runs/frame-topas/fit_h0.txt",)

    def runner(frame, phases, initial_cells):
        return replace(_topas_result(), exported_cifs=cifs, fit_pattern_paths=fits)

    result = run_sequential_rietveld(_frames(2), [alpha], runner=runner)
    assert [dict(f.exported_cifs) for f in result.frames] == [cifs, cifs]
    assert [f.fit_pattern_paths for f in result.frames] == [fits, fits]

    payload = seq_result_to_dict(result)
    assert payload["frames"][0]["exported_cifs"] == cifs
    assert payload["frames"][0]["fit_pattern_paths"] == list(fits)
    back = _result_from_dict(payload)
    assert dict(back.frames[1].exported_cifs) == cifs
    assert back.frames[1].fit_pattern_paths == fits
    # 形の違う値 (手で編集した dict) は空へ縮退し、系列の読み込み全体を落とさない
    payload["frames"][0]["exported_cifs"] = []
    payload["frames"][0]["fit_pattern_paths"] = "fit_h0.txt"
    odd = _result_from_dict(payload)
    assert dict(odd.frames[0].exported_cifs) == {}
    assert odd.frames[0].fit_pattern_paths == ()


def test_gsas_frames_report_the_gsas_engine():
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")

    def runner(frame, phases, initial_cells):
        return _result(9.0, {"alpha": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)}, {"alpha": 1.0})

    result = run_sequential_rietveld(_frames(1), [alpha], runner=runner)
    assert result.frames[0].backend == "gsasii"
    assert result.frames[0].project_path == ""


# --- #249 受け入れ条件 3: 系列で固定する量 (TOPAS 専用) --------------------------------------------


def test_make_runner_topas_puts_series_fixed_values_into_every_frame(monkeypatch):
    """背景ピーク・固定ゼロ点は全フレームの `HistogramSpec` に同じ値で入る (系列で共通の量)。"""
    from tsumugin.autorietveld.model import BackgroundPeak, Geometry, Radiation
    from tsumugin.insitu.engine import make_runner

    captured = _capture_topas(monkeypatch)
    peak = BackgroundPeak(position=25.5, fwhm=0.08, area=120.0)
    runner = make_runner(
        backend="topas", instrument_path="sr.instprm", radiation=Radiation.XRAY_SYNCHROTRON,
        geometry=Geometry.DEBYE_SCHERRER, background_peaks=[peak], fixed_zero_deg=-0.0126,
    )
    phase = PhaseSpec(structure_path="dummy.cif", phase_name="alpha")
    for name in ("f1.xye", "f2.xye"):
        runner(FrameSpec(data_path=name, data_format="XYE", axis_value=1.0), [phase], None)
        hist = captured["histograms"][0]
        assert hist.data_path == name
        assert hist.background_peaks == (peak,)
        assert hist.fixed_zero_deg == pytest.approx(-0.0126)


@pytest.mark.parametrize("kwargs", [
    {"background_peaks": "peak"},
    {"fixed_zero_deg": 0.0},
], ids=lambda k: next(iter(k)))
def test_make_runner_gsas_refuses_series_fixed_values_at_construction(kwargs):
    """GSAS は未実装 — フレームごとに止まらせず、runner を作る時点で止める (``0.0`` も指定)。"""
    from tsumugin.autorietveld.model import BackgroundPeak, Geometry, Radiation
    from tsumugin.errors import UnsupportedHistogramSpecError
    from tsumugin.insitu.engine import make_runner

    if kwargs.get("background_peaks") == "peak":
        kwargs = {"background_peaks": [BackgroundPeak(position=25.0, fwhm=0.1, area=1.0)]}
    with pytest.raises(UnsupportedHistogramSpecError, match=next(iter(kwargs))):
        make_runner(instrument_path="x.instprm", radiation=Radiation.XRAY_LAB,
                    geometry=Geometry.BRAGG_BRENTANO, **kwargs)


def test_only_the_topas_runner_declares_frame_parallelism():
    """TOPAS の runner はフレームごとに別の作業ディレクトリ・別の tc.exe なので並列にしてよい。

    GSAS-II の scriptable はプロセス内の大域状態を持つので申告しない (`insitu._parallel`)。
    """
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner
    from tsumugin.topas.symmetry import prepare_space_groups

    kw = dict(instrument_path="x.instprm", radiation=Radiation.XRAY_LAB,
              geometry=Geometry.BRAGG_BRENTANO)
    topas = make_runner(backend="topas", **kw)
    gsas = make_runner(backend="gsasii", **kw)
    assert topas._parallel_safe is True and topas.prepare_parallel is prepare_space_groups
    assert not getattr(gsas, "_parallel_safe", False)
    assert getattr(gsas, "prepare_parallel", None) is None


# --- #289: 相の出入りする系列で cell_layers を使う (層の相 ⊇ フレームの相集合) --------------------


def _series_stack():
    from tsumugin.autorietveld.cell_layers import CellLayer, CellLayerStack

    return CellLayerStack(
        layers=(
            CellLayer("window", 0.015, mu_cm=10.0),
            CellLayer("electrode", 0.05, phases=("mono", "cubic", "tetra"), mu_cm=80.0),
            CellLayer("Al", 0.015, phases=("Al",), mu_cm=130.0),
        ),
        radius_mm=280.0, entry_displacement_mm=0.8, refine_displacement=False,
    )


def _series_runner(monkeypatch, series_phase_names=("mono", "cubic", "tetra", "Al"), stack=None):
    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.insitu.engine import make_runner

    captured = _capture_topas(monkeypatch)
    runner = make_runner(
        backend="topas", instrument_path="sr.instprm", radiation=Radiation.XRAY_SYNCHROTRON,
        geometry=Geometry.DEBYE_SCHERRER, cell_layers=stack or _series_stack(),
        series_phase_names=series_phase_names,
    )
    return runner, captured


@pytest.mark.parametrize("frame_phases", [("mono", "Al"), ("mono", "cubic", "Al"), ("cubic", "tetra", "Al")])
def test_series_cell_layers_follow_each_frames_phase_set(monkeypatch, frame_phases):
    """層の相のうち、そのフレームの相集合にいるものだけを層に残す (#289)。どのフレームでも検査を通る。"""
    from tsumugin.topas.cell_layers import check_cell_layer_specs

    runner, captured = _series_runner(monkeypatch)
    phases = [PhaseSpec(structure_path=f"{n}.cif", phase_name=n) for n in frame_phases]
    runner(FrameSpec(data_path="f.xye", data_format="XYE", axis_value=0.0), phases, None)

    hist = captured["histograms"][0]
    owned = hist.cell_layers.phase_layers
    assert set(owned) == set(frame_phases)
    # 層の並び・厚み・µ・変位はそのまま (相の割り当てだけが変わる)
    assert [layer.name for layer in hist.cell_layers.layers] == ["window", "electrode", "Al"]
    assert hist.cell_layers.entry_displacement_mm == 0.8 and not hist.cell_layers.refine_displacement
    check_cell_layer_specs([hist], list(frame_phases))


def test_series_cell_layers_misspelled_phase_is_refused_at_construction(monkeypatch):
    """綴り違いは系列全体の相名に対して作る時点で止める (フレームごとに黙って捨てない)。"""
    from tsumugin.errors import TopasInputError

    with pytest.raises(TopasInputError, match="tetra"):
        _series_runner(monkeypatch, series_phase_names=("mono", "cubic", "tetargonal", "Al"))


def test_series_cell_layers_require_the_series_phase_names(monkeypatch):
    """系列の相名が無いと綴り違いを検出できない — 黙って射影せず作る時点で止める。"""
    with pytest.raises(ValueError, match="series_phase_names"):
        _series_runner(monkeypatch, series_phase_names=None)


def test_series_cell_layers_phase_outside_every_layer_is_refused_at_construction(monkeypatch):
    """系列の相がどの層にも属さないのは**回す前に**止める (その相が出るフレームまで精密化を無駄にしない)。"""
    from tsumugin.errors import TopasInputError

    with pytest.raises(TopasInputError, match="どの層にも属していません"):
        _series_runner(monkeypatch, series_phase_names=("mono", "cubic", "tetra", "Al", "new"))


def test_series_cell_layers_bare_string_phase_names_are_named_as_such(monkeypatch):
    with pytest.raises(ValueError, match="裸の文字列"):
        _series_runner(monkeypatch, series_phase_names="mono")


def test_series_cell_layers_reflection_box_is_checked_at_construction(monkeypatch):
    """反射の ±2 mm (#295) は光学系を知る make_runner で回す前に止める (フレームごとに止まらせない)。"""
    from dataclasses import replace

    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.errors import TopasInputError
    from tsumugin.insitu.engine import make_runner

    _capture_topas(monkeypatch)
    stack = replace(_series_stack(), entry_displacement_mm=3.0)
    kw = dict(backend="topas", instrument_path="x.instprm", radiation=Radiation.XRAY_LAB,
              cell_layers=stack, series_phase_names=["mono", "cubic", "tetra", "Al"])
    with pytest.raises(TopasInputError, match="反射"):
        make_runner(geometry=Geometry.BRAGG_BRENTANO, **kw)
    make_runner(geometry=Geometry.DEBYE_SCHERRER, **kw)  # 透過なら 3 mm は箱の内


def test_sequential_refuses_phase_id_with_cell_layers_before_any_frame(monkeypatch):
    """① の入口でも自動同定と層補正の併用を止める (途中の試行で系列ごと落ちる前に)。"""
    from tsumugin.insitu import SequentialConfig, run_sequential_rietveld
    from tsumugin.insitu.model import PhaseIdConfig

    runner, captured = _series_runner(monkeypatch)
    frames = [FrameSpec(data_path="f.xye", data_format="XYE", axis_value=0.0)]
    phases = [PhaseSpec(structure_path="mono.cif", phase_name="mono")]
    with pytest.raises(ValueError, match="phase_id"):
        run_sequential_rietveld(frames, phases, config=SequentialConfig(
            phase_id=PhaseIdConfig(elements=("K", "Mn", "Fe", "C", "N"))), runner=runner)
    assert "histograms" not in captured


def test_series_runner_normalises_a_string_geometry_once(monkeypatch):
    """文字列の光学系も入口の箱の検査とフレームの HistogramSpec で同じ (反射) に読む。"""
    from dataclasses import replace

    from tsumugin.autorietveld.model import Geometry, Radiation
    from tsumugin.errors import TopasInputError
    from tsumugin.insitu.engine import make_runner

    captured = _capture_topas(monkeypatch)
    kw = dict(backend="topas", instrument_path="x.instprm", radiation="xray_lab",
              series_phase_names=["mono", "cubic", "tetra", "Al"])
    with pytest.raises(TopasInputError, match="反射"):
        make_runner(geometry="bragg_brentano", cell_layers=replace(_series_stack(), entry_displacement_mm=3.0), **kw)
    runner = make_runner(geometry="debye_scherrer", cell_layers=_series_stack(), **kw)
    runner(FrameSpec(data_path="f.xye", data_format="XYE", axis_value=0.0),
           [PhaseSpec(structure_path="mono.cif", phase_name="mono"),
            PhaseSpec(structure_path="Al.cif", phase_name="Al")], None)
    assert captured["histograms"][0].geometry is Geometry.DEBYE_SCHERRER
    assert captured["histograms"][0].radiation is Radiation.XRAY_LAB


# ---------------------------------------------------------------------------
# 受理の有意性 (残差の自己相関を考慮した ΔBIC) — 固定 1% と判定が食い違う両方向
# ---------------------------------------------------------------------------

_ALPHA_CELL = {"alpha": (14.8, 6.8, 8.0, 90, 90, 90)}
_TWO_CELLS = {**_ALPHA_CELL, "new_x": (5.0, 5.0, 5.0, 90, 90, 90)}


def _residual_pair(case):
    """(追加前の残差, 追加後の残差, x, σ)。minor = 真の少数相 / smooth = 偽相が滑らかな合わせ残しを吸う。"""
    import numpy as np

    rng = np.random.default_rng(11)
    x = np.arange(5.0, 65.0, 0.004)
    sigma = np.full(x.size, 10.0)
    noise = rng.normal(scale=10.0, size=x.size)
    if case == "minor":
        lines = sum(11.0 * np.exp(-0.5 * ((x - c) / 0.05) ** 2) for c in (22, 31, 38, 44, 52, 61))
        return noise + lines, noise, x, sigma
    wave = 60.0 * np.sin(2 * np.pi * x / 25.0)
    return noise + wave, noise + 0.95 * wave, x, sigma


def _fit_pair(case):
    import numpy as np

    r0, r1, x, s = _residual_pair(case)
    rwp0 = 20.0
    rwp1 = rwp0 * float(np.sqrt(np.sum(r1**2) / np.sum(r0**2)))
    base = _result(rwp0, _ALPHA_CELL, {"alpha": 1.0}, residual=(x, r0, s), n_obs=x.size)
    trial = _result(rwp1, _TWO_CELLS, {"alpha": 0.9, "new_x": 0.1}, residual=(x, r1, s), n_obs=x.size)
    return base, trial


@pytest.mark.parametrize(("case", "significant"), [("minor", True), ("smooth", False)])
def test_significance_disagrees_with_fixed_one_percent_both_ways(case, significant):
    """★真の少数相 (改善 <1%) を支持し、偽相 (改善 >1%) を支持しない。固定 1% はどちらも逆に答える。"""
    from tsumugin.insitu.engine import _judge_new_phase

    base, trial = _fit_pair(case)
    args = (trial, "new_x", base.final_rwp, trial.final_rwp, 0.1)
    default = _judge_new_phase(*args, PhaseIdConfig(elements=("Ca",)), base)
    assert default["criterion"] == "rwp_gain" and default["accepted"] is not significant, default
    assert default["significance"]["significant"] is significant  # 判定に使わなくても観測値は残る

    strict = _judge_new_phase(
        *args, PhaseIdConfig(elements=("Ca",), significance_acceptance=True, min_rwp_gain=0.0), base
    )
    assert strict["criterion"] == "significance" and strict["accepted"] is significant, strict
    assert strict["rejected_by"] == ([] if significant else ["not_significant"])


def test_significance_is_required_on_top_of_min_rwp_gain():
    """有意性を要求しても min_rwp_gain は黙って無視されない。"""
    from tsumugin.insitu.engine import _judge_new_phase

    base, trial = _fit_pair("minor")
    got = _judge_new_phase(trial, "new_x", base.final_rwp, trial.final_rwp, 0.1,
                           PhaseIdConfig(elements=("Ca",), significance_acceptance=True), base)
    assert got["rejected_by"] == ["rwp_gain"] and got["significance"]["significant"] is True


def test_unmeasurable_significance_is_none_and_does_not_pass_when_required():
    """残差が無ければ None と報告する。有意性を要求していれば 1% だけの判定に黙って戻さず棄却する。"""
    from tsumugin.insitu.engine import _judge_new_phase

    base = _result(20.0, _ALPHA_CELL, {"alpha": 1.0})
    trial = _result(19.7, _TWO_CELLS, {"alpha": 0.9, "new_x": 0.1})
    args = (trial, "new_x", 20.0, 19.7, 0.1)
    got = _judge_new_phase(*args, PhaseIdConfig(elements=("Ca",)), base)
    assert (got["significance"], got["accepted"]) == (None, True)
    strict = PhaseIdConfig(elements=("Ca",), significance_acceptance=True)
    assert _judge_new_phase(*args, strict, base)["rejected_by"] == ["significance_unavailable"]


@pytest.mark.parametrize("required", [False, True])
def test_series_reports_the_trial_with_its_acceptance(required):
    """既定は偽相 (改善 >1%) を採るが「有意でない」と載せる。要求すれば棄却し、理由ごと残る。"""
    alpha = PhaseSpec(structure_path="alpha.cif", phase_name="alpha")
    cand = PhaseSpec(structure_path="x.cif", phase_name="new_x")
    base, trial = _fit_pair("smooth")

    def runner(frame, phases, initial_cells):
        if len(phases) > 1:
            return trial
        return _result(9.0, _ALPHA_CELL, {"alpha": 1.0}) if frame.axis_value < 340 else base

    def finder(frame, elements, exclude, workdir, known_phases=()):
        return [(cand, {"source": "mp", "formula": "X"})]

    pid = PhaseIdConfig(elements=("Ca",), significance_acceptance=required)
    res = run_sequential_rietveld(_frames(3), [alpha], runner=runner, phase_finder=finder,
                                  config=SequentialConfig(phase_id=pid))
    assert len(res.phase_trials) == 1
    acceptance = res.phase_trials[0]["acceptance"]
    assert acceptance["accepted"] is not required
    assert acceptance["significance"]["significant"] is False
    assert len(res.appearances) == (0 if required else 1)
    if not required:
        assert res.appearances[0].evidence["acceptance"] == acceptance
