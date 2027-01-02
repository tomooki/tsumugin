from __future__ import annotations

import numpy as np
import pytest

from tsumugin.backends.base import RefinementModel, param_name
from tsumugin.backends.gsasii import GSASIIBackend, _strip_sigma, gsasii_available
from tsumugin.errors import GSASUnavailableError
from tsumugin.model import LatticeParams, PhaseInstance


def _phase(a: float = 4.0, scale: float = 1.0, ref: str = "P") -> PhaseInstance:
    return PhaseInstance(phase_ref=ref, lattice=LatticeParams(a, a, a), scale=scale)


def _grid() -> np.ndarray:
    return np.arange(20.0, 80.0, 0.05)


def test_gsasii_available_returns_bool_without_raising():
    result = gsasii_available()
    assert isinstance(result, bool)


def test_backend_raises_when_unavailable():
    if gsasii_available():
        pytest.skip("GSAS-II is installed; unavailable path not exercised")
    with pytest.raises(GSASUnavailableError):
        GSASIIBackend()


@pytest.mark.gsas
def test_simulate_produces_nontrivial_pattern():
    backend = GSASIIBackend()
    tt = _grid()
    y = backend.simulate((_phase(a=4.0, scale=1.0),), tt)
    assert y.shape == tt.shape
    assert np.all(np.isfinite(y))
    # diffraction peaks rise well above the flat background
    assert y.max() > 5 * max(np.median(y), 1e-9)


@pytest.mark.gsas
def test_refine_noop_returns_metrics():
    backend = GSASIIBackend()
    tt = _grid()
    truth = _phase(a=4.0, scale=1.0)
    y = backend.simulate((truth,), tt)
    result = backend.refine(
        RefinementModel(phases=(truth,), free_params=frozenset(), two_theta=tt, intensity=y)
    )
    assert result.n_params == 0
    assert result.rwp >= 0.0
    assert result.n_obs == tt.size


@pytest.mark.gsas
def test_refine_scale_improves_fit():
    backend = GSASIIBackend()
    tt = _grid()
    truth = _phase(a=4.0, scale=2.0)
    y = backend.simulate((truth,), tt)

    start = _phase(a=4.0, scale=0.5)
    noop = backend.refine(
        RefinementModel(phases=(start,), free_params=frozenset(), two_theta=tt, intensity=y)
    )
    fitted = backend.refine(
        RefinementModel(
            phases=(start,),
            free_params=frozenset({param_name(0, "scale")}),
            two_theta=tt,
            intensity=y,
        )
    )
    assert fitted.rwp < noop.rwp
    assert fitted.n_params >= 1
    assert fitted.phases[0].scale != start.scale  # scale actually moved


@pytest.mark.gsas
def test_refine_lattice_recovers_cell():
    backend = GSASIIBackend()
    tt = _grid()
    truth = _phase(a=4.0, scale=1.0)
    y = backend.simulate((truth,), tt)

    start = _phase(a=4.01, scale=1.0)  # slightly off
    fitted = backend.refine(
        RefinementModel(
            phases=(start,),
            free_params=frozenset({param_name(0, "lattice.a")}),
            two_theta=tt,
            intensity=y,
        )
    )
    assert fitted.phases[0].lattice.a == pytest.approx(4.0, abs=0.005)


@pytest.mark.gsas
def test_refine_lattice_populates_covariance_sigma():
    # 【テスト目的】: 格子 a を解放すると G2Phase.get_cell_and_esd() 由来の共分散 σ が
    #   LatticeParams.sigma["a"] に populate され、sigma_source="covariance" になることを
    #   確認 (Issue #66 / FR-306 / NFR-107)。
    backend = GSASIIBackend()
    tt = _grid()
    truth = _phase(a=4.0, scale=1.0)
    y = backend.simulate((truth,), tt)

    start = _phase(a=4.01, scale=1.0)
    fitted = backend.refine(
        RefinementModel(
            phases=(start,),
            free_params=frozenset({param_name(0, "lattice.a")}),
            two_theta=tt,
            intensity=y,
        )
    )
    lattice = fitted.phases[0].lattice
    assert lattice.sigma_source == "covariance"  # 【確認内容】: 共分散由来を明示 🔵
    assert "a" in lattice.sigma  # 【確認内容】: 解放した a の esd が populate される 🔵
    assert lattice.sigma["a"] > 0.0
    assert lattice.sigma["a"] < 1.0  # 【確認内容】: 妥当なオーダー (Å 未満) 🟡


@pytest.mark.gsas
def test_refine_without_lattice_free_leaves_gsas_sigma_empty():
    # 【テスト目的】: 格子未解放 (scale のみ) では sigma が空・sigma_source="" のまま
    #   縮退することを確認 (fail-loud しない / 非回帰)。
    backend = GSASIIBackend()
    tt = _grid()
    truth = _phase(a=4.0, scale=2.0)
    y = backend.simulate((truth,), tt)

    start = _phase(a=4.0, scale=0.5)
    fitted = backend.refine(
        RefinementModel(
            phases=(start,),
            free_params=frozenset({param_name(0, "scale")}),
            two_theta=tt,
            intensity=y,
        )
    )
    lattice = fitted.phases[0].lattice
    assert lattice.sigma == {}  # 【確認内容】: 格子非解放は空 dict 🔵
    assert lattice.sigma_source == ""  # 【確認内容】: 由来も未設定 🔵


@pytest.mark.gsas
def test_pipeline_ranks_hypotheses_on_gsasii_backend():
    """M0 受け入れ機能 (多仮説ランキング) が実バックエンドで動くことの契約。"""
    from tsumugin.pipeline import analyze_single_pattern

    backend = GSASIIBackend()
    tt = _grid()
    truth = (_phase(a=4.0, scale=2.0),)
    y = backend.simulate(truth, tt)

    good = (_phase(a=4.01, scale=1.0),)   # 正しい構造、初期値ずれ
    bad = (_phase(a=5.3, scale=1.0),)     # 誤った格子
    result = analyze_single_pattern(tt, y, [good, bad], backend=backend)

    assert len(result.ranked) == 2
    top = result.ranked[0]
    assert top.hypothesis.phases[0].lattice.a == pytest.approx(4.0, abs=0.02)
    assert top.probability > result.ranked[1].probability
    assert result.ledger.verify()


# ---------------------------------------------------------------------------
# レビュー ラウンド2 指摘 3: _cell_sigma の esd 失敗時に検証済み cell を破棄しないこと
# ---------------------------------------------------------------------------


def test_cell_sigma_esd_failure_keeps_validated_cell():
    # 【テスト目的】: get_cell_and_esd() の cell 検証には成功するが esd 抽出側で例外が
    #   出た場合に、検証済み cell まで巻き添えに捨てないことを確認する
    #   (旧実装は単一 try で包んでいたため cell も (None, {}, "") へ縮退し、呼び出し側が
    #   get_cell() を再呼び出しする無駄が生じていた)。
    # 【実装方針】: _cell_sigma は self を一切参照しないため、GSAS-II 未導入環境でも
    #   GSASIIBackend インスタンス化なしに unbound で直接呼び出せる (numpy-only テスト)。
    # 🔵 信頼性: レビュー指摘 (esd 失敗時 cell 破棄) の再現防止

    class _BadEsd:
        def get(self, key):  # noqa: ARG002 - duck-typed esd 引数
            raise RuntimeError("esd extraction failure")

    class _FakePhase:
        def get_cell_and_esd(self):
            raw_cell = {
                "length_a": 4.01,
                "length_b": 4.02,
                "length_c": 4.03,
                "angle_alpha": 90.0,
                "angle_beta": 90.0,
                "angle_gamma": 90.0,
            }
            return raw_cell, _BadEsd()

    cell, sigma, source = GSASIIBackend._cell_sigma(None, _FakePhase())

    assert cell is not None  # 【確認内容】: 検証済み cell は破棄されない 🔵
    assert cell["length_a"] == pytest.approx(4.01)
    assert cell["length_c"] == pytest.approx(4.03)
    assert sigma == {}  # 【確認内容】: esd 抽出失敗なので σ は空 🔵
    assert source == ""


def test_cell_sigma_outer_failure_returns_none_cell():
    # 【テスト目的】: get_cell_and_esd() 自体 (cell 検証) が失敗する場合は、従来どおり
    #   cell=None (呼び出し側 get_cell() フォールバック) へ縮退することを確認する (非回帰)。
    # 🔵 信頼性: 分割後も外側 try の縮退挙動が保たれることの確認

    class _FakePhaseBroken:
        def get_cell_and_esd(self):
            raise RuntimeError("cell extraction failure")

    cell, sigma, source = GSASIIBackend._cell_sigma(None, _FakePhaseBroken())

    assert cell is None  # 【確認内容】: cell 取得不能は None (フォールバック標識) 🔵
    assert sigma == {}
    assert source == ""


# ---------------------------------------------------------------------------
# レビュー ラウンド2 指摘 4: GSAS 例外経路の σ 素通り防止 (_strip_sigma)
# ---------------------------------------------------------------------------


def test_strip_sigma_clears_only_phases_with_populated_sigma():
    # 【テスト目的】: sigma/sigma_source が非空の相のみ {}/"" に置換され、既に空の相は
    #   変更されないことを確認する (numpy-only, GSAS 不要)。
    # 🔵 信頼性: レビュー指摘「do_refinements 失敗分岐で古い σ が chi2=inf 仮説に素通りする」対応

    stale = LatticeParams(5.0, 5.0, 5.0, sigma={"a": 0.1}, sigma_source="covariance")
    p_with_sigma = PhaseInstance(phase_ref="A", lattice=stale)
    p_without_sigma = PhaseInstance(phase_ref="B", lattice=LatticeParams(4.0, 4.0, 4.0))

    out = _strip_sigma((p_with_sigma, p_without_sigma))

    assert out[0].lattice.sigma == {}  # 【確認内容】: 非空だった相は剥離される 🔵
    assert out[0].lattice.sigma_source == ""
    assert out[0].phase_ref == "A"  # 【確認内容】: sigma 以外のフィールドは保持 🔵
    assert out[1].lattice.sigma == {}  # 【確認内容】: 元々空の相も空のまま (非回帰) 🔵
    assert out[1].lattice.sigma_source == ""


def test_strip_sigma_returns_same_tuple_when_all_already_empty():
    # 【テスト目的】: 全相の sigma/sigma_source が既に空なら、同一タプルをそのまま返す
    #   (無駄な複製を避ける最適化)。
    # 🔵 信頼性: strip_lattice_sigma docstring の契約に依拠

    p1 = PhaseInstance(phase_ref="A", lattice=LatticeParams(5.0, 5.0, 5.0))
    p2 = PhaseInstance(phase_ref="B", lattice=LatticeParams(4.0, 4.0, 4.0))
    phases = (p1, p2)

    out = _strip_sigma(phases)

    assert out is phases  # 【確認内容】: 同一オブジェクト (複製されない) 🔵


@pytest.mark.gsas
def test_refine_failure_strips_stale_sigma_from_returned_phases(monkeypatch):
    # 【テスト目的】: GSAS-II 側の最小二乗が失敗 (do_refinements が例外) した場合、入力相に
    #   残る古い σ が chi2=inf の結果へ素通りしないことを、実際の refine() 例外分岐配線を
    #   通して end-to-end 確認する (単体は numpy-only テストで既に検証済み)。
    # 【実装方針】: _build_project を monkeypatch し、do_refinements が必ず例外を送出する
    #   偽 gpx を注入することで、実データ/実精密化なしに except 分岐を確実に踏む。
    # 🔵 信頼性: レビュー指摘「do_refinements 失敗分岐で古い σ が chi2=inf 仮説に素通りする」対応

    backend = GSASIIBackend()
    stale = LatticeParams(4.0, 4.0, 4.0, sigma={"a": 0.05}, sigma_source="covariance")
    phases = (PhaseInstance(phase_ref="P", lattice=stale, scale=1.0),)

    class _FailingGpx:
        def __init__(self) -> None:
            self.data = {"Controls": {"data": {}}}

        def do_refinements(self, *_args, **_kwargs):
            raise RuntimeError("synthetic do_refinements failure")

    def _fake_build_project(
        self, gpx_path, work_dir, phases_arg, two_theta, intensity, weights, *, notes=None
    ):
        return _FailingGpx(), None, []

    monkeypatch.setattr(GSASIIBackend, "_build_project", _fake_build_project)

    tt = _grid()
    y = np.ones_like(tt)
    result = backend.refine(
        RefinementModel(
            phases=phases,
            free_params=frozenset({param_name(0, "lattice.a")}),
            two_theta=tt,
            intensity=y,
        )
    )

    assert result.chi2 == float("inf")  # 【確認内容】: 失敗は chi2=inf へ変換 🔵
    assert result.phases[0].lattice.sigma == {}  # 【確認内容】: 古い σ が素通りしない 🔵
    assert result.phases[0].lattice.sigma_source == ""


@pytest.mark.gsas
def test_staged_engine_runs_on_gsasii_backend():
    """M0 パイプラインの中核 (段階解放+ガード) が実バックエンドでも回ることの契約。"""
    from tsumugin.refinement.staged import StagedRefinementEngine
    from tsumugin.store.ledger import Ledger
    from tsumugin.store.snapshot import SnapshotStore

    backend = GSASIIBackend()
    tt = _grid()
    truth = _phase(a=4.0, scale=2.0)
    y = backend.simulate((truth,), tt)

    start = _phase(a=4.01, scale=1.0)
    ledger = Ledger()
    engine = StagedRefinementEngine(backend, SnapshotStore(ledger), ledger)
    report = engine.run((start,), tt, y)

    assert report.escalated is False
    assert report.metrics.rwp < 20.0
    assert report.final_phases[0].lattice.a == pytest.approx(4.0, abs=0.01)
    assert ledger.verify()


# --- Issue #130 L2: structure_ref 実 CIF 分岐 ---

_PBSO4_CIF = "docs/benchmark/testdata/PbSO4-Wyckoff.cif"


def _pbso4_present() -> bool:
    from pathlib import Path

    return Path(_PBSO4_CIF).exists()


@pytest.mark.gsas
@pytest.mark.skipif(not _pbso4_present(), reason="PbSO4 CIF 未取得")
def test_structure_ref_loads_real_cif_atoms_not_placeholder():
    # 【Issue #130 L2】: structure_ref を与えると _write_cif の Ni 1 原子プレースホルダでなく
    #   実 CIF の原子集合 (PbSO4 = Pb/S/O 複数原子) が読まれることを確認 (add_phase 経路)。
    from GSASII import GSASIIscriptable as G2sc

    backend = GSASIIBackend()
    # 実 CIF の格子 (a=8.48,b=5.40,c=6.96 orthorhombic) を渡す
    real = PhaseInstance(
        phase_ref="pbso4",
        lattice=LatticeParams(8.48, 5.398, 6.958),
        scale=1.0,
        structure_ref=_PBSO4_CIF,
    )
    # simulate 経由で add_phase が走る。プレースホルダなら Ni 1 原子、実 CIF なら Pb/S/O 複数。
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        from tsumugin.backends.gsasii import _write_instprm

        instprm = Path(tmp) / "i.instprm"
        _write_instprm(instprm, backend.wavelength)
        gpx = G2sc.G2Project(newgpx=str(Path(tmp) / "s.gpx"))
        hist = gpx.add_simulated_powder_histogram(
            "t", str(instprm), 15.0, 70.0, Tstep=0.05
        )
        backend._add_phases(gpx, hist, (real,), Path(tmp))
        ph = gpx.phases()[0]
        elements = {a.element for a in ph.atoms()}
    assert "Pb" in elements and "S" in elements and "O" in elements
    assert "Ni" not in elements  # プレースホルダでない


@pytest.mark.gsas
@pytest.mark.skipif(not _pbso4_present(), reason="PbSO4 CIF 未取得")
def test_structure_ref_cell_is_overridden_to_warmstart_lattice():
    # 【Issue #130 L2】: 実 CIF を読みつつ格子は phase.lattice へ上書きされる (warm-start 反映)。
    from GSASII import GSASIIscriptable as G2sc

    backend = GSASIIBackend()
    import tempfile
    from pathlib import Path

    # CIF 真値 (8.48) から離した格子を渡し、上書きされることを確認
    warm = PhaseInstance(
        phase_ref="pbso4",
        lattice=LatticeParams(8.60, 5.50, 7.05),
        structure_ref=_PBSO4_CIF,
    )
    with tempfile.TemporaryDirectory() as tmp:
        from tsumugin.backends.gsasii import _write_instprm

        instprm = Path(tmp) / "i.instprm"
        _write_instprm(instprm, backend.wavelength)
        gpx = G2sc.G2Project(newgpx=str(Path(tmp) / "s.gpx"))
        hist = gpx.add_simulated_powder_histogram(
            "t", str(instprm), 15.0, 70.0, Tstep=0.05
        )
        backend._add_phases(gpx, hist, (warm,), Path(tmp))
        cell = gpx.phases()[0].get_cell()
    assert cell["length_a"] == pytest.approx(8.60, abs=1e-3)
    assert cell["length_b"] == pytest.approx(5.50, abs=1e-3)
    assert cell["length_c"] == pytest.approx(7.05, abs=1e-3)


@pytest.mark.gsas
@pytest.mark.skipif(not _pbso4_present(), reason="PbSO4 CIF 未取得")
def test_structure_ref_refine_recovers_cell_on_real_structure():
    # 【Issue #130 L2】: 実構造 PbSO4 を用いた refine が実際に走り、摂動格子から真セルへ
    #   収束する (実多原子相でも cell/scale 解放が汎用的に機能することの end-to-end 確認)。
    backend = GSASIIBackend()
    tt = np.arange(15.0, 70.0, 0.05)
    truth = PhaseInstance(
        phase_ref="pbso4",
        lattice=LatticeParams(8.48, 5.398, 6.958),
        scale=1.0,
        structure_ref=_PBSO4_CIF,
    )
    y = backend.simulate((truth,), tt)
    start = truth.with_updates(lattice=LatticeParams(8.52, 5.42, 6.99))  # 摂動
    fitted = backend.refine(
        RefinementModel(
            phases=(start,),
            free_params=frozenset(
                {param_name(0, "lattice.a"), param_name(0, "lattice.b"),
                 param_name(0, "lattice.c"), param_name(0, "scale")}
            ),
            two_theta=tt,
            intensity=y,
        ),
        max_cycles=8,
    )
    assert fitted.phases[0].lattice.a == pytest.approx(8.48, abs=0.02)
    assert fitted.phases[0].lattice.c == pytest.approx(6.958, abs=0.02)


@pytest.mark.gsas
def test_apply_cell_preserves_cif_angles_overrides_only_lengths():
    # 【Issue #130 レビュー】: _apply_cell は実 CIF の角度 (α/β/γ) を保持し a/b/c のみ上書き。
    #   単斜 (β≠90) の CIF に JSON 未指定角の既定 90° を注入して正しい角を潰す footgun の回帰ガード。
    #   G2lat.calc_V を使うため gsas マーク (add_phase 実データは不要 = 高速)。
    from tsumugin.backends.gsasii import _apply_cell

    class _FakePhase:
        # General.Cell = [refine_flag, a, b, c, alpha, beta, gamma, vol]。β=95 の単斜を模す。
        data = {"General": {"Cell": [False, 5.0, 6.0, 7.0, 90.0, 95.0, 90.0, 0.0]}}

    ph = _FakePhase()
    _apply_cell(ph, LatticeParams(8.0, 9.0, 10.0))  # 角度は既定 90
    cell = ph.data["General"]["Cell"]
    assert cell[1:4] == [8.0, 9.0, 10.0]  # a/b/c は上書きされる
    assert cell[4] == 90.0 and cell[5] == 95.0 and cell[6] == 90.0  # β=95 保持 (潰さない)
    assert cell[7] > 0.0  # 体積が再計算される (単斜セルの正の体積)


# --- 特殊位置の吸着 (structure_ref 実 CIF 分岐; PR #251 の残り経路) ---


class _FakeG2Phase:
    def getHAPvalues(self, hist):
        return {"Scale": [1.0]}


class _RecordingGpx:
    """``add_phase`` に渡された CIF パスを記録する (GSAS 非依存)。"""

    def __init__(self):
        self.paths: list[str] = []

    def add_phase(self, path, **kwargs):
        self.paths.append(str(path))
        return _FakeG2Phase()


def _zno_cif(tmp_path, **kwargs):
    """`tests/autorietveld/test_special_position_snap._zno_cif` (4 桁の 1/3 の ZnO) を借りる。"""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parent / "autorietveld" / "test_special_position_snap.py"
    spec = importlib.util.spec_from_file_location("_special_position_snap_fixtures", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._zno_cif(tmp_path, **kwargs)


def _bare_backend() -> GSASIIBackend:
    backend = object.__new__(GSASIIBackend)  # GSAS-II の有無を問わず _add_phases だけ測る
    backend.wavelength = 1.5406
    return backend


def test_structure_ref_cif_is_snapped_before_gsas_reads_it(monkeypatch, tmp_path):
    """★discriminate/compare の実 CIF 分岐も、GSAS が読む前に 4 桁の 1/3 を特殊位置へ載せる。

    GSAS-II の ``SytSym`` は ``(0.3333, 0.6667, z)`` を一般位置 (多重度 3 倍) と読み、Rwp は良い
    まま完走する (PR #251 実測)。吸着の記録は ``notes`` (→ ``RefinementResult.warnings``) に残す
    — この経路には ledger が無い。
    """
    from tsumugin.autorietveld.cif_normalize import read_structure_cif


    monkeypatch.setattr("tsumugin.backends.gsasii._apply_cell", lambda g2ph, lattice, **_: None)
    cif = _zno_cif(tmp_path)
    phase = PhaseInstance(
        phase_ref="zno", lattice=LatticeParams(3.2495, 3.2495, 5.2069, gamma=120.0),
        structure_ref=str(cif),
    )
    gpx = _RecordingGpx()
    notes: list[str] = []
    _bare_backend()._add_phases(gpx, object(), (phase,), tmp_path / "work", notes=notes)

    (given,) = gpx.paths
    assert given != str(cif), "元の CIF をそのまま GSAS に渡した"
    atoms = {a.label: a for a in read_structure_cif(given).atoms}
    assert atoms["Zn1"].x == pytest.approx(1 / 3, abs=1e-10)
    assert atoms["O1"].y == pytest.approx(2 / 3, abs=1e-10)
    assert cif.read_text(encoding="utf-8").count("0.3333") == 2, "入力 CIF は書き換えない"
    (note,) = notes
    assert "zno" in note and "Zn1" in note and "O1" in note


def test_structure_ref_cif_needing_no_snap_adds_no_note(monkeypatch, tmp_path):
    """動かす原子が無い相は元の CIF をそのまま渡し、``warnings`` に何も足さない。"""

    monkeypatch.setattr("tsumugin.backends.gsasii._apply_cell", lambda g2ph, lattice, **_: None)
    cif = _zno_cif(tmp_path, zn=("0.333333333333", "0.666666666667", "0"),
                   o=("0.333333333333", "0.666666666667", "0.3817"))
    phase = PhaseInstance(phase_ref="zno", lattice=LatticeParams(3.25, 3.25, 5.21),
                          structure_ref=str(cif))
    gpx = _RecordingGpx()
    notes: list[str] = []
    _bare_backend()._add_phases(gpx, object(), (phase,), tmp_path / "work", notes=notes)
    assert gpx.paths == [str(cif)]
    assert notes == []


def test_structure_ref_cif_that_cannot_be_snapped_is_reported(monkeypatch, tmp_path):
    """射影できなかった相は**黙って素通しにしない** — 理由を ``warnings`` に残す。"""

    monkeypatch.setattr("tsumugin.backends.gsasii._apply_cell", lambda g2ph, lattice, **_: None)
    cif = _zno_cif(tmp_path, with_symops=False)
    text = cif.read_text(encoding="utf-8").replace("_symmetry_space_group_name_H-M 'P 63 m c'\n", "")
    cif.write_text(text, encoding="utf-8")
    phase = PhaseInstance(phase_ref="zno", lattice=LatticeParams(3.25, 3.25, 5.21),
                          structure_ref=str(cif))
    gpx = _RecordingGpx()
    notes: list[str] = []
    _bare_backend()._add_phases(gpx, object(), (phase,), tmp_path / "work", notes=notes)
    assert gpx.paths == [str(cif)]
    (note,) = notes
    assert "zno" in note and "H-M" in note


@pytest.mark.gsas
def test_refine_reports_snapped_atoms_and_gsas_sees_multiplicity_two(tmp_path):
    """★実 GSAS: 4 桁の 1/3 の ZnO を structure_ref で精密化 → 多重度 2・吸着は ``warnings`` に出る。"""
    from GSASII import GSASIIscriptable as G2sc

    from tsumugin.backends.gsasii import _write_instprm


    backend = GSASIIBackend()
    phase = PhaseInstance(
        phase_ref="zno", lattice=LatticeParams(3.2495, 3.2495, 5.2069, gamma=120.0),
        structure_ref=str(_zno_cif(tmp_path)),
    )
    instprm = tmp_path / "i.instprm"
    _write_instprm(instprm, backend.wavelength)
    gpx = G2sc.G2Project(newgpx=str(tmp_path / "s.gpx"))
    hist = gpx.add_simulated_powder_histogram("t", str(instprm), 20.0, 80.0, Tstep=0.05)
    backend._add_phases(gpx, hist, (phase,), tmp_path / "work")
    g2ph = gpx.phases()[0]
    cx, ct, cs, _ = g2ph.data["General"]["AtomPtrs"]
    mult = {row[ct - 1]: int(row[cs + 1]) for row in g2ph.data["Atoms"]}
    assert mult == {"Zn1": 2, "O1": 2}, mult

    tt = np.arange(20.0, 80.0, 0.05)
    y = backend.simulate((phase,), tt)
    result = backend.refine(RefinementModel(
        phases=(phase,), free_params=frozenset({param_name(0, "scale")}),
        two_theta=tt, intensity=y,
    ))
    assert any("Zn1" in w and "zno" in w for w in result.warnings), result.warnings


def test_phases_sharing_one_cif_add_one_note(monkeypatch, tmp_path):
    """二相仮説の端成分 2 相は同じ CIF を指す — 同じ吸着の文を 1 回の結果に 2 回載せない。"""
    monkeypatch.setattr("tsumugin.backends.gsasii._apply_cell", lambda g2ph, lattice, **_: None)
    cif = _zno_cif(tmp_path)
    pair = tuple(
        PhaseInstance(phase_ref="zno", lattice=LatticeParams(a, a, 5.21), structure_ref=str(cif))
        for a in (3.24, 3.26)
    )
    gpx = _RecordingGpx()
    notes: list[str] = []
    _bare_backend()._add_phases(gpx, object(), pair, tmp_path / "work", notes=notes)
    assert len(gpx.paths) == 2
    assert len(notes) == 1, notes
