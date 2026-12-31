"""M12 T8: TOPAS 段階解放エンジン。

`run_auto_rietveld` と同一の入出力契約を持つ兵行実装。段の受理/revert・失敗の縮退・
ledger 追記という**方針**は GSAS 経路と同じでなければならない (T7 で共通化する前段)。
"""

from __future__ import annotations

import math
import re
from dataclasses import replace
from pathlib import Path

import pytest

from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
    RefinementStage,
)
from tsumugin.errors import TopasRunError
from tsumugin.store import Ledger
from tsumugin.topas import engine as eng
from tsumugin.topas.finalize import FALSE_MINIMUM_LABEL

from .conftest import requires_real_data

_DATA = Path("docs/benchmark/testdata")
_PBSO4_CIF = _DATA / "PbSO4-Wyckoff.cif"
_PBSO4_XRA = _DATA / "PBSO4.XRA"
_PBSO4_PRM = _DATA / "INST_XRY.PRM"


_DATA: "tuple[Path, Path] | None" = None


def _histogram() -> HistogramSpec:
    assert _DATA is not None, "synthetic_data フィクスチャが未適用"
    return HistogramSpec(
        data_path=str(_DATA[0]),
        instrument_path=str(_DATA[1]),
        radiation=Radiation.XRAY_LAB,
        geometry=Geometry.BRAGG_BRENTANO,
        data_format="XYE",
    )


#: スタブ driver 経路は**実データを必要としない** — 構造ファイルは読めさえすればよい。
#: `docs/benchmark/testdata` は gitignore 対象で CI に無いため、合成 CIF を使って
#: CI でもこれらのテストが走るようにする (skip で逃げるとカバレッジが CI から消える)。
_SYNTHETIC: "PhaseSpec | None" = None


def _phase() -> PhaseSpec:
    assert _SYNTHETIC is not None, "synthetic_cif フィクスチャが未適用"
    return _SYNTHETIC


def _stages(*labels_rwp):
    return tuple(
        RefinementStage(label=label, flags={"background": {"coeffs": 6}})
        for label, _ in labels_rwp
    )


class _FakeRun:
    def __init__(self, rwp, gof=1.5, n_refined=3):
        vals = " ".join(f"p{i} 1.0`_0.01" for i in range(n_refined))
        self.out_text = f"r_p 1.0 r_wp {rwp} r_exp 5.0 gof {gof}\n{vals}\n"
        self.results_text = f"r_wp\t{rwp}\ngof\t{gof}\nwt_frac\tPbSO4\t100.0\t0.0\n"
        self.stdout = ""


@pytest.fixture(autouse=True)
def _use_synthetic_inputs(synthetic_cif, synthetic_data):
    """実データ非依存の入力を既定にする (CI で走らせるため)。"""
    global _SYNTHETIC, _DATA
    _SYNTHETIC = PhaseSpec(structure_path=str(synthetic_cif), phase_name="PbSO4")
    _DATA = synthetic_data
    yield
    _SYNTHETIC = _DATA = None


@pytest.fixture()
def stub_driver(monkeypatch):
    """tc.exe を呼ばずに段ごとの rwp を仕込む。"""
    calls: list[float] = []

    def make(sequence):
        it = iter(sequence)

        def fake_run_tc(inp_text, **kwargs):
            value = next(it)
            calls.append(value)
            if isinstance(value, Exception):
                raise value
            return _FakeRun(value)

        monkeypatch.setattr(eng, "run_tc", fake_run_tc)
        return calls

    return make


def test_improving_stages_are_accepted(stub_driver):
    stub_driver([30.0, 20.0, 12.0])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=_stages(("S0", 0), ("S1", 0), ("S2", 0)),
    )
    assert [s.rwp for s in result.stage_results] == [30.0, 20.0, 12.0]
    assert not any(s.reverted for s in result.stage_results)
    assert result.final_rwp == pytest.approx(12.0)


def test_worsening_stage_is_reverted(stub_driver):
    """悪化した段は revert され、最終 Rwp に影響しない (GSAS 経路と同じ方針)。"""
    stub_driver([30.0, 12.0, 25.0])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 0), ("S1", 0), ("S2", 0))
    )
    assert result.stage_results[2].reverted is True
    assert result.final_rwp == pytest.approx(12.0)


def test_silent_noop_stage_is_detected_not_swallowed(stub_driver):
    """**指標がビット同一で `reverted` も立たない段**を、区別できる事実として残す (M12 T7)。

    GSAS 経路にしか無かった検出 (REQ-SAR-102) を共有の段方針から受け取る。T4 実測で
    S3 phase_fractions / S5 occupancy がこの状態のまま完走していた — 最終 Rwp からは
    「効かなかった」のか「無言で失敗した」のかを区別できない。
    """
    ledger = Ledger()
    stub_driver([30.0, 30.0])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=_stages(("S0", 30.0), ("S1", 30.0)), ledger=ledger,
    )
    second = result.stage_results[1]
    assert not second.reverted, "no-op は revert しない (検出のみ)"
    assert "no-op" in second.note, f"note に出ていない: {second.note!r}"
    entries = [e for e in ledger.entries if e.kind == "m12_topas_stage"]
    assert entries[1].payload["noop"] is True
    assert entries[0].payload["noop"] is False, "初段まで no-op と誤報している"


def test_backend_failure_degrades_to_infinite_rwp_not_an_exception(stub_driver):
    """**不変条件**: バックエンドの失敗は例外でなく rwp=inf に変換しガードレールへ。"""
    stub_driver([30.0, TopasRunError("Abnormal program termination"), 25.0])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 0), ("S1", 0), ("S2", 0))
    )
    failed = result.stage_results[1]
    assert math.isinf(failed.rwp) and failed.reverted is True
    assert "TopasRunError" in failed.note
    # 失敗段は基準を汚さない: 続く段は「最後に成功した 30.0」と比べて採否が決まる。
    assert result.final_rwp == pytest.approx(25.0)
    assert result.stage_results[2].reverted is False


def test_result_declares_the_backend(stub_driver):
    """Rwp/BIC を跨いで比較するときの前提なので出所を常に載せる。"""
    stub_driver([15.0])
    result = eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_stages(("S0", 0)))
    assert result.backend == "topas"
    assert result.gpx_path == ""  # TOPAS に .gpx は無い (MEM 経路は適用不可)


def test_weight_fractions_are_normalised_to_unity(stub_driver):
    """TOPAS の MVW は百分率で返す。結果契約は 0-1 なので割る。"""
    stub_driver([15.0])
    result = eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_stages(("S0", 0)))
    assert result.phase_weight_fractions["PbSO4"] == pytest.approx(1.0)


def test_ledger_records_every_stage(stub_driver):
    stub_driver([30.0, 40.0])
    ledger = Ledger()
    eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 0), ("S1", 0)), ledger=ledger
    )
    kinds = [e.kind for e in ledger.entries]
    assert kinds.count("m12_topas_stage") == 2
    assert ledger.verify()  # 追記専用ハッシュチェーンを壊さない (NFR-105)


def test_unsupported_flag_is_reported_not_ignored(stub_driver):
    """未対応フラグを黙って無視すると「解放されていない段」が完走する (無言 no-op 病理)。"""
    stub_driver([30.0])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(RefinementStage(label="S0", flags={"hydrostatic_strain": True}),),
    )
    stage = result.stage_results[0]
    assert stage.reverted is True
    assert "UnsupportedStageFlagError" in stage.note


def test_untranslatable_flag_value_stops_the_run_before_any_refinement(stub_driver):
    """#222: 名前と値だけで決まる誤りは段の revert に吸わせない — 吸わせると残りの段が回って
    「座標段の無い結果」が完走する。精密化の前に入力の誤りとして止める。"""
    from tsumugin.topas.flags import UnsupportedStageFlagError

    calls = stub_driver([30.0, 20.0])
    with pytest.raises(UnsupportedStageFlagError, match="heavy_first"):
        eng.run_topas_rietveld(
            [_histogram()], [_phase()],
            recipe=(
                RefinementStage(label="S0", flags={"background": {"coeffs": 6}}),
                RefinementStage(label="S1", flags={"coords": "heavy_first"}),
            ),
        )
    assert not calls, "誤りのある段列で tc.exe を回した"


# ---------------- 実 tc.exe + 実データ ----------------


_real_data = pytest.mark.skipif(
    not (_PBSO4_CIF.exists() and _PBSO4_XRA.exists() and _PBSO4_PRM.exists()),
    reason="PbSO4 実データが無い",
)


@pytest.fixture(scope="module")
def real_pbso4_default(tmp_path_factory):
    """既定レシピの実 PbSO4 を実 tc.exe で **1 度だけ**回す (同じ結果を検める gated テストで共有)。

    ``(結果, keep_project の置き場所)`` を返す。skip/deselect されたテストからは評価されない。
    """
    project = tmp_path_factory.mktemp("pbso4-default") / "proj"
    result = eng.run_topas_rietveld(
        [HistogramSpec(
            data_path=str(_PBSO4_XRA), instrument_path=str(_PBSO4_PRM),
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
        )],
        [PhaseSpec(structure_path=str(_PBSO4_CIF), phase_name="PbSO4")],
        keep_project=str(project),
    )
    return result, project


@pytest.mark.topas
@_real_data
def test_real_pbso4_refines_end_to_end(real_pbso4_default):
    """実データ (gitignore 対象) が要る — CI では `_real_data` で skip される。"""
    """実 CIF + 実データ + 実装置ファイル → 実 tc.exe で自動 Rietveld が回ること。

    GSAS-II 経路の X 線単独 Rwp は 11.0% (M7 T3 の内訳)。同等圏に入ることを見る。
    """
    result, project = real_pbso4_default
    assert result.backend == "topas"
    assert math.isfinite(result.final_rwp), "全段が失敗した"
    assert result.final_rwp < 20.0, f"Rwp {result.final_rwp} が高すぎる"
    assert any(not s.reverted for s in result.stage_results)
    assert project.is_dir()  # 成果物が残る
    _assert_n_params_is_topas_own_count(result)


@pytest.mark.topas
@_real_data
def test_real_pbso4_reports_the_mirror_coordinate_it_did_not_refine(real_pbso4_default):
    """**実 tc.exe で、精密化しない y = 1/4 が 0.0 でなく 0.25 で返る**。

    実測の再現: 以前は S が ``(0.06328548, 0.0, 0.68430616)`` で返り、esd は None だった。
    Pnma の鏡面上 (Pb/S/O1/O2) の y は対称で厳密に 1/4 — esd は GSAS 経路と同じ ``0.0``。
    一般位置の O3 は 3 軸とも精密化した esd を持つ。固定値の ``Out()`` を TOPAS が受け付けて
    値を書くこと (未精密化軸の値の出所) もこの実行で確かめる。
    """
    result, _ = real_pbso4_default
    assert math.isfinite(result.final_rwp)
    coords = result.atom_coords["PbSO4"]
    esd = result.atom_coord_esd["PbSO4"]
    assert set(coords) == {"Pb", "S", "O1", "O2", "O3"}, "原子が欠けている"
    assert coords["S"][1] == 0.25
    for label in ("Pb", "S", "O1", "O2"):
        assert coords[label][1] == 0.25, f"{label} の y = {coords[label][1]}"
        assert esd[label][1] == 0.0, f"{label} の y は対称固定なのに esd = {esd[label][1]}"
        assert esd[label][0] > 0.0 and esd[label][2] > 0.0, f"{label} の x/z が精密化されていない"
    assert all(e is not None and e > 0.0 for e in esd["O3"]), f"O3 の esd = {esd['O3']}"
    assert not any("atom_coords" in w for w in result.validity.warnings)


@pytest.mark.topas
@_real_data
def test_real_pbso4_each_stage_starts_from_the_last_accepted_out(tmp_path):
    """**実 tc.exe で、段 N の INP の値 = 直前に受理した段の ``.out`` の精密化値** (#218)。

    Issue の再現そのもの: 以前は 8 段すべて受理されても、どの段の INP も CIF の出発値
    (a=8.48, Pb x=0.1882) から始まっていた。格子・Pb の x/z・scale・背景・TCHZ を確かめる。
    """
    from tsumugin.topas.parse import background_values_from_out, named_refined_values_from_out

    project = tmp_path / "proj"
    result = eng.run_topas_rietveld(
        [HistogramSpec(
            data_path=str(_PBSO4_XRA), instrument_path=str(_PBSO4_PRM),
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
            two_theta_limits=(20.0, 90.0),
        )],
        [PhaseSpec(structure_path=str(_PBSO4_CIF), phase_name="PbSO4")],
        keep_project=str(project),
    )
    number = r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?"
    carried: dict[str, float] = {}
    background: "tuple[float, ...]" = ()
    checked: set[str] = set()
    for index, stage in enumerate(result.stage_results):
        inp = (project / f"stage{index}.inp").read_text(encoding="utf-8")
        if "PbSO4_beq_all" in carried and "PbSO4_beq_all" not in inp:
            # 共有の ADP は原子別の段で解ける — 各原子がその値から始まること。
            pooled = carried.pop("PbSO4_beq_all")
            starts = [float(v) for v in re.findall(rf"beq \S+ ({number})", inp)]
            assert len(starts) == 5 and set(starts) == {pooled}, f"stage{index}: {starts}"
            checked.add("PbSO4_beq_all")
        if stage.label == FALSE_MINIMUM_LABEL:
            continue  # ピーク形状をわざと狭い値へ戻す段 (採否は別のテスト)
        for name, expected in carried.items():
            found = re.search(rf"(?<![\w!])!?{re.escape(name)}(?:\s*,\s*|\s+)({number})", inp)
            assert found, f"stage{index}: {name} の宣言が INP に無い"
            assert float(found.group(1)) == expected, (
                f"stage{index}: {name} = {found.group(1)} (受理済み .out は {expected})"
            )
            checked.add(name)
        if background:
            line = next(x for x in inp.splitlines() if x.strip().startswith("bkg"))
            assert tuple(float(t) for t in line.split()[2:]) == background, f"stage{index}"
        if stage.reverted:
            continue  # 棄却した段の値は持ち越さない
        out = (project / f"stage{index}.out").read_text(encoding="utf-8")
        carried.update(named_refined_values_from_out(out))
        background = background_values_from_out(out)[0] or background
    for name in ("PbSO4_a", "PbSO4_b", "PbSO4_c", "PbSO4_Pb_x", "PbSO4_Pb_z",
                 "PbSO4_scale_h0", "pky0_PbSO4", "pkw0_PbSO4", "PbSO4_beq_all"):
        assert name in checked, f"{name} の持ち越しを一度も検算していない"
    assert background, "背景係数の持ち越しを一度も検算していない"
    assert math.isfinite(result.final_rwp)


@pytest.mark.topas
@_real_data
def test_real_pbso4_saves_the_project_by_default(tmp_path, monkeypatch):
    """★規定「全解析で成果物を保存する」(NFR-108) が **TOPAS でも** 実 tc.exe で成立する。

    GSAS の ``.gpx`` に対応するのは TOPAS では**プロジェクトディレクトリ** (INP/.out/
    results.txt)。``keep_project`` を渡さなくても既定で残り、``project_path`` がそれを指し、
    索引に ``backend="topas"`` の行が入ることを見る。

    データは tmp へコピーして使う — 既定の置き場所が**データ隣接**なので、追跡済みの
    ``docs/benchmark/testdata/`` を汚さないため。
    """
    import shutil

    from tsumugin.gpxstore import DEFAULT_DIR_NAME, ENV_VAR, read_manifest

    monkeypatch.delenv(ENV_VAR, raising=False)  # 隔離を外して**本番の既定**を見る
    for src in (_PBSO4_CIF, _PBSO4_XRA, _PBSO4_PRM):
        shutil.copyfile(src, tmp_path / src.name)
    hist = HistogramSpec(
        data_path=str(tmp_path / _PBSO4_XRA.name),
        instrument_path=str(tmp_path / _PBSO4_PRM.name),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
    )
    phase = PhaseSpec(structure_path=str(tmp_path / _PBSO4_CIF.name), phase_name="PbSO4")

    result = eng.run_topas_rietveld([hist], [phase])

    saved = Path(result.project_path)
    assert saved.is_dir(), result.project_path
    assert saved.parent.parent == tmp_path / DEFAULT_DIR_NAME
    assert saved.name == "PBSO4"  # データ名から決まる (どのデータの精密化か分かる)
    assert any(saved.iterdir()), "空のディレクトリしか残っていない"
    assert result.gpx_path == "", "TOPAS に .gpx は無い (project_path が成果物)"

    entries = read_manifest(str(saved.parent))
    assert len(entries) == 1
    assert entries[0]["backend"] == "topas"
    assert entries[0]["path"] == str(saved)
    assert entries[0]["rwp"] == pytest.approx(result.final_rwp)


@pytest.mark.topas
@_real_data
def test_real_pbso4_save_gpx_false_writes_nothing(tmp_path, monkeypatch):
    """TOPAS 経路でも opt-out (``save_gpx=False``) は 1 バイトも書かない。"""
    import shutil

    from tsumugin.gpxstore import DEFAULT_DIR_NAME, ENV_VAR

    monkeypatch.delenv(ENV_VAR, raising=False)
    for src in (_PBSO4_CIF, _PBSO4_XRA, _PBSO4_PRM):
        shutil.copyfile(src, tmp_path / src.name)
    hist = HistogramSpec(
        data_path=str(tmp_path / _PBSO4_XRA.name),
        instrument_path=str(tmp_path / _PBSO4_PRM.name),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
    )
    phase = PhaseSpec(structure_path=str(tmp_path / _PBSO4_CIF.name), phase_name="PbSO4")

    result = eng.run_topas_rietveld([hist], [phase], save_gpx=False)

    assert result.project_path == ""
    assert not (tmp_path / DEFAULT_DIR_NAME).exists()


def test_explicit_keep_project_survives_save_gpx_false(monkeypatch, tmp_path):
    """★明示 ``keep_project`` は ``save_gpx=False`` でもそのパスへ残る (2026-10-09 実測)。

    ``run_topas_rietveld(keep_project=<dir>, save_gpx=False)`` が <dir> に何も残さず、例外も
    出さなかった。opt-out が止めるのは既定保存であって名指しされた保存ではない (優先順位の
    正本は `gpxstore.plan_output`)。ここは **engine の配線**を縛る — 方針関数だけ直しても
    engine が ``save_gpx`` で先に分岐すれば、方針関数のテストは緑のまま同じ欠落が戻るため。

    スタブ driver は INP を書かないので、実 tc.exe と同じく INP を書く代役を使い、
    **中身が複製されたこと**まで見る (ディレクトリの有無だけでは「作っただけ」を見分けられない)。
    """

    def fake_run_tc(inp_text, *, workdir, basename, **kwargs):
        (Path(workdir) / f"{basename}.inp").write_text(inp_text, encoding="utf-8")
        return _FakeRun(30.0)

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    keep = tmp_path / "kept-project"
    ledger = Ledger()

    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 0)), ledger=ledger,
        keep_project=str(keep), save_gpx=False,
    )

    assert result.project_path == str(keep)
    assert {p.name for p in keep.iterdir()} >= {"stage0.inp", "hist0.xye"}
    assert "m12_project_saved" in [e.kind for e in ledger.entries]


def _inp_writing_driver(monkeypatch) -> None:
    """実 tc.exe と同じく INP を作業ディレクトリへ書く代役 (複製される中身を作る)。"""

    def fake_run_tc(inp_text, *, workdir, basename, **kwargs):
        (Path(workdir) / f"{basename}.inp").write_text(inp_text, encoding="utf-8")
        return _FakeRun(30.0)

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)


@pytest.mark.parametrize("with_ledger", [True, False], ids=["ledger", "no-ledger"])
def test_fallback_to_temp_is_reported_on_the_result(
    monkeypatch, tmp_path, with_ledger, unwritable_gpx_root
):
    """★頼まれた根に書けず一時領域へ退避したら、理由を**結果**に載せる (台帳任意)。

    非トートロジー: 退避理由は ``m12_project_fallback`` として台帳に書かれるが、台帳は任意
    (``None`` なら何も残らない) で、② の単発 `auto_rietveld(backend="topas")` は台帳を
    返さない。結果に載らないと ③ に見えるのは一時領域を指す ``project_path`` だけになる。
    """
    _inp_writing_driver(monkeypatch)
    ledger = Ledger() if with_ledger else None

    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 0)), ledger=ledger,
        gpx_dir=str(tmp_path / "chosen"),
    )

    assert result.project_path.startswith(str(unwritable_gpx_root)), result.project_path
    assert "一時領域へ退避" in result.artifact_fallback_reason
    if ledger is not None:  # 台帳を渡したなら従来どおり 1 行 (結果と同じ理由)
        rows = [e.payload for e in ledger.entries if e.kind == "m12_project_fallback"]
        assert [r["reason"] for r in rows] == [result.artifact_fallback_reason]


def test_no_fallback_reason_when_nothing_was_saved_at_the_fallback(
    monkeypatch, tmp_path, unsavable_gpx_fallback
):
    """退避先にも保存できなかったら理由は載せない — 「一時領域に在る」と言うのは嘘になる。

    その失敗は台帳の ``m12_project_error`` の担当 (``project_path`` は "")。退避先を
    「ディレクトリを作れない場所」(親が通常ファイル) に向けて、退避は起きたが保存は失敗した
    状態を作る。
    """
    _inp_writing_driver(monkeypatch)
    ledger = Ledger()

    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 0)), ledger=ledger,
        gpx_dir=str(tmp_path / "chosen"),
    )

    assert result.project_path == ""
    assert result.artifact_fallback_reason == ""
    assert "m12_project_error" in [e.kind for e in ledger.entries]


def test_no_fallback_reason_when_the_root_is_writable(monkeypatch, tmp_path):
    """書ける根なら理由は空 (常に理由を載せる実装で上を満たせないように)。"""
    _inp_writing_driver(monkeypatch)

    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 0)), gpx_dir=str(tmp_path / "chosen")
    )

    assert result.project_path.startswith(str(tmp_path / "chosen"))
    assert result.artifact_fallback_reason == ""


def test_validity_gate_rejects_non_physical_uiso(stub_driver, monkeypatch):
    """**Rwp が下がっても Uiso が負なら不合格**にする (中立層の `check_validity` を共用)。

    これを繋がないと「Rwp 10% だが Uiso 負・占有率 1 超」が合格として返る。
    実 fluoroapatite で実際にそうなった (占有率を全解放していた頃)。
    """
    def runner(inp_text, **kwargs):
        class R:
            out_text = "r_p 1 r_wp 9.0 r_exp 5 gof 1.2\np 1.0`_0.01\n"
            results_text = (
                "r_wp\t9.0\ngof\t1.2\n"
                "beq\tPbSO4\tPb\t-2.5\t0.1\n"   # 負の beq → 負の Uiso
            )
            stdout = ""
        return R()

    monkeypatch.setattr(eng, "run_tc", runner)
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 0))
    )
    assert result.final_rwp == pytest.approx(9.0)
    assert result.validity.passed is False
    assert any(not ok and "uiso" in name for name, ok, _ in result.validity.checks)


def test_occupancy_is_released_only_for_declared_sites(synthetic_cif):
    """占有率はスケール因子と大域的に縮退するので**全サイト一斉解放をしない**。

    実 fluoroapatite で全解放すると occ 0.68-2.24 (1 超 = 非物理) に落ちながら
    Rwp だけは 10% に見えた。
    """
    from tsumugin.autorietveld.cif_normalize import read_structure_cif
    from tsumugin.autorietveld.model import PhaseSpec as PS
    from tsumugin.topas.flags import apply_stage
    from tsumugin.topas.inp import TopasDocument, TopasHistogram
    from tsumugin.topas.structure import structure_to_topas_phase

    structure = read_structure_cif(str(synthetic_cif))
    spec = PS(structure_path=str(synthetic_cif), phase_name="PbSO4",
              free_occupancy_labels=("O1",))
    phase = structure_to_topas_phase(structure, "PbSO4", spec=spec)
    doc = TopasDocument(histograms=(TopasHistogram(data_path="d.xye"),), phases=(phase,))
    out = apply_stage(doc, RefinementStage(label="occ", flags={"occupancy": True}))
    released = {s.label for s in out.phases[0].sites if s.occupancy.refine}
    assert released == {"O1"}


# ---------------- 段の間の精密化値の持ち越し (#218) ----------------


def _topas_like_out(inp_text: str, rwp: float, refined: "dict[str, float]",
                    background: "tuple[float, ...] | list[tuple[float, ...]]" = ()) -> str:
    """tc.exe の ``.out`` 書き戻しを模す: **INP そのもの**に精密化値を ``value`_esd`` で埋める。

    ``refined`` の名前は INP 中で ``!`` 無しに宣言されているもの (= 解放されたもの) だけ
    書き換える (``!`` 付きは TOPAS も値を動かさない)。``background`` は ``bkg @`` 行の係数
    (タプルなら全行に同じ値、リストなら行ごと)。
    """
    text = inp_text
    for name, value in refined.items():
        text = re.sub(
            rf"(?<![\w!])({re.escape(name)})([ \t]*,[ \t]*|[ \t]+)"
            r"([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)",
            lambda m, v=value: f"{m.group(1)}{m.group(2)}{v!r}`_0.001",
            text,
        )
    if background:
        rows = iter(background if isinstance(background, list) else [])

        def coeffs(match):
            row = next(rows, None) if isinstance(background, list) else background
            return f"{match.group(1)}  " + "  ".join(f"{v!r}`_0.5" for v in row)

        text = re.sub(r"(?m)^(\s*bkg @).*$", coeffs, text)
    header = f"r_p 1.0 r_wp {rwp} r_exp 5.0 gof 1.5\n"
    return header + text


_OUT_CALL = re.compile(r'Out\(\s*([A-Za-z_]\w*)\s*,\s*"([^"]*)"\s*(?:,\s*"([^"]*)"\s*)?\)')
_NUMBER = r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?"


def _topas_like_results(out_text: str, rwp: float) -> str:
    """tc.exe の ``Out()`` を模す: 名前を ``.out`` (精密化後の INP) の**宣言の値**で評価する。

    実 TOPAS と同じく、固定値 (``!name 0.25``) でも名前で指せば値を書く。esd は値に
    ``value`_esd`` の印があればそれ、無ければ 0 (TOPAS は固定値の esd に 0 を書く)。
    式 (``Get(r_wp)``・``1-x``) と MVW の報告値は評価しない — この偽物が答えるのは
    「宣言された値」だけで、TOPAS が計算する量は固定のレコードで足す。
    """
    lines = [f"r_wp\t{rwp}", "gof\t1.5"]
    for name, fmt, esd_fmt in _OUT_CALL.findall(out_text):
        if name.startswith("mvw_"):
            continue
        found = re.search(
            rf"(?<![\w!.])!?{re.escape(name)}(?:[ \t]*,[ \t]*|[ \t]+)({_NUMBER})(?:`_({_NUMBER}))?",
            out_text,
        )
        if found is None:
            continue
        value = float(found.group(1))
        esd = float(found.group(2)) if found.group(2) else 0.0
        record = fmt.replace("%.8f", f"{value:.8f}", 1)
        if esd_fmt:
            record += esd_fmt.replace("%.8f", f"{esd:.8f}", 1)
        # INP の書式には**リテラルの** ``\t``/``\n`` (バックスラッシュ + 文字) が入っている。
        lines.append(record.replace("\\t", "\t").replace("\\n", "\n").rstrip("\n"))
    lines.append("wt_frac\tPbSO4\t100.0\t0.0")
    return "\n".join(lines) + "\n"


@pytest.fixture()
def topas_like_driver(monkeypatch):
    """段ごとに (rwp, 精密化値, 背景) を仕込み、受け取った INP を記録する偽 tc.exe。

    ``.out`` は INP に精密化値を埋めたもの、results は INP の ``Out()`` をその値で評価したもの。
    """
    seen: list[str] = []

    def make(script):
        it = iter(script)

        def fake_run_tc(inp_text, **kwargs):
            rwp, refined, background = next(it)
            seen.append(inp_text)

            class R:
                out_text = _topas_like_out(inp_text, rwp, refined, background)
                results_text = _topas_like_results(out_text, rwp)
                stdout = ""

            return R()

        monkeypatch.setattr(eng, "run_tc", fake_run_tc)
        return seen

    return make


_BKG = (111.459139, 13.479005, -5.96622276, -1.92068456, 5.79465128, -0.982759569)


def test_next_stage_starts_from_the_refined_values_of_the_accepted_stage(topas_like_driver):
    """**段 N の INP の値 = 段 N−1 (受理) の ``.out`` の精密化値** (#218 受入条件 1)。

    以前は毎段 CIF の出発値から INP を描き直しており、「段階解放」が実際には
    「累積フラグで出発値から解き直す」になっていた (実 PbSO4 で 8 段すべての INP が
    a=8.48 のままだった)。
    """
    seen = topas_like_driver([
        (30.0, {"PbSO4_scale_h0": 0.000232608191}, _BKG),
        (20.0, {"PbSO4_a": 8.482776, "PbSO4_scale_h0": 0.00024}, _BKG),
        (12.0, {"PbSO4_Pb_x": 0.18779}, ()),
    ])
    eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(
            RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
            RefinementStage(label="S1", flags={"cell": True}),
            RefinementStage(label="S2", flags={"coords": True}),
        ),
    )
    stage1, stage2 = seen[1], seen[2]
    assert "scale PbSO4_scale_h0 0.000232608191\n" in stage1
    assert "bkg @ " + " ".join(repr(v) for v in _BKG) + "\n" in stage1, "背景係数が持ち越されていない"
    assert "a PbSO4_a 8.482776\n" in stage2, "格子が CIF の出発値から解き直されている"
    assert "scale PbSO4_scale_h0 0.00024\n" in stage2


def test_stage_after_a_reverted_stage_starts_from_the_last_accepted_values(topas_like_driver):
    """**棄却された段の次段は、直前に受理した段の値から始まる** (#218 受入条件 2)。

    棄却段の値 (a=9.9) も、CIF の出発値も使わない。
    """
    seen = topas_like_driver([
        (30.0, {"PbSO4_scale_h0": 0.00025}, _BKG),
        (40.0, {"PbSO4_a": 9.9, "PbSO4_scale_h0": 0.0009}, (1.0,) * 6),  # 悪化 → revert
        (20.0, {}, ()),
    ])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(
            RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
            RefinementStage(label="S1", flags={"cell": True}),
            RefinementStage(label="S2", flags={"coords": True}),
        ),
    )
    assert result.stage_results[1].reverted is True
    stage2 = seen[2]
    assert "scale PbSO4_scale_h0 0.00025\n" in stage2, "受理済みの値を捨てている"
    assert "9.9" not in stage2 and "0.0009" not in stage2, "棄却した段の値が漏れている"
    assert "bkg @ " + " ".join(repr(v) for v in _BKG) + "\n" in stage2


def test_value_refined_earlier_survives_freezing(topas_like_driver):
    """段 1 で精密化した座標を ``freeze_others`` で凍結したとき、**精密化値で**凍結する。

    名前を付けずに描くと (固定の無名値) 名前で戻す先が無く、CIF の値へ黙って巻き戻る。
    """
    seen = topas_like_driver([
        (30.0, {"PbSO4_Pb_x": 0.18779, "PbSO4_Pb_z": 0.16743}, ()),
        (20.0, {}, ()),
    ])
    eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(
            RefinementStage(label="S0", flags={"coords": True}),
            RefinementStage(label="S1", flags={"freeze_others": True, "uiso": True}),
        ),
    )
    assert "site Pb x !PbSO4_Pb_x 0.18779 " in seen[1]
    assert " z !PbSO4_Pb_z 0.16743 " in seen[1]


def test_joint_carries_shared_structure_and_per_histogram_terms(topas_like_driver):
    """joint: 共有 ``prm`` (構造) は 1 本・scale/背景/ε は**ヒストグラムごと**に持ち越す。

    背景係数は名前を持たないので bkg 行の**順番**で xdd に対応させる。取り違えると
    X 線の背景が中性子側に入る (どちらも Rwp を見ただけでは分からない)。
    """
    bkg_x = (111.4, 13.5, -5.9, -1.9, 5.8, -0.98)
    bkg_n = (52.0, -3.1, 0.7, 0.2, -0.4, 0.1)
    seen = topas_like_driver([
        (30.0, {"PbSO4_scale_h0": 0.00025, "PbSO4_scale_h1": 0.0031}, [bkg_x, bkg_n]),
        (20.0, {"PbSO4_a": 8.4821}, [bkg_x, bkg_n]),
        (15.0, {"eps_PbSO4_a_h1": -0.00126}, [bkg_x, bkg_n]),
        (14.0, {}, ()),
    ])
    hist = _histogram()
    eng.run_topas_rietveld(
        [replace(hist, temperature=295.0), replace(hist, temperature=10.0)], [_phase()],
        recipe=(
            RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
            RefinementStage(label="S1", flags={"cell": True}),
            RefinementStage(label="S2", flags={"hydrostatic_strain": True}),
            RefinementStage(label="S3", flags={"coords": True}),
        ),
    )
    stage1, stage3 = seen[1], seen[3]
    bkg_lines = [line.strip() for line in stage1.splitlines() if line.strip().startswith("bkg")]
    assert bkg_lines == [
        "bkg @ " + " ".join(repr(v) for v in bkg_x),
        "bkg @ " + " ".join(repr(v) for v in bkg_n),
    ], "背景係数がヒストグラムの順に持ち越されていない"
    assert "scale PbSO4_scale_h0 0.00025\n" in stage1
    assert "scale PbSO4_scale_h1 0.0031\n" in stage1
    assert "prm PbSO4_a 8.4821\n" in stage3, "共有 prm に格子が持ち越されていない"
    assert stage3.count("a =PbSO4_a;") == 1, "先頭 xdd の参照式が書き換わった"
    assert "prm eps_PbSO4_a_h1 -0.00126 min" in stage3, "ε が持ち越されていない"


# ---------------- 精密化しなかった軸の座標 (atom_coords) ----------------
#
# 以前は ``coord`` レコード (= 解放した軸だけ) から三つ組を作り、**欠けた軸を 0.0 で埋めて
# いた**。実 PbSO4 で S (x, 1/4, z) が ``(0.0633, 0.0, 0.6843)`` と返る — CIF 出力・BVS・
# GSAS との一致判定がどれも黙って誤った座標を読む。GSAS 経路は原子行を読むので、精密化
# したかどうかによらず全原子の (x,y,z) が載り、esd は 3 状態 (`atomrows.coord_esd_states`)。
# 偽 tc.exe (`topas_like_driver`) は ``Out()`` を INP の宣言値で評価して results を書く。

_SCALE_ONLY = RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True})
_COORDS = RefinementStage(label="S1", flags={"coords": True})
#: 合成 CIF (Pnma) の座標段で解放される軸 (Pb/S は鏡面上で y=1/4 固定、O1 は一般位置)。
_REFINED_COORDS = {
    "PbSO4_Pb_x": 0.18789637, "PbSO4_Pb_z": 0.1673483,
    "PbSO4_S_x": 0.06328548, "PbSO4_S_z": 0.68430616,
    "PbSO4_O1_x": 0.0951, "PbSO4_O1_y": 0.0262, "PbSO4_O1_z": 0.8061,
}


def test_unrefined_mirror_axis_reports_its_value_not_zero(topas_like_driver):
    """**解放しなかった軸は文書の値 (y=1/4) で返す** — 0.0 で埋めない。

    esd は GSAS 経路と同じ 3 状態: 解放した軸は su、サイト対称で固定される軸は ``0.0``
    (「厳密に 1/4」= 真の陳述)。None にすると GSAS との一致判定が「片方だけ対称固定 =
    対称性の仮定が違う」と誤った理由で INCOMPARABLE を出す (`agreement._verdict`)。
    """
    topas_like_driver([(30.0, {}, ()), (20.0, _REFINED_COORDS, ())])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=(_SCALE_ONLY, _COORDS),
    )
    coords = result.atom_coords["PbSO4"]
    esd = result.atom_coord_esd["PbSO4"]
    assert coords["S"] == (0.06328548, 0.25, 0.68430616)
    assert esd["S"] == (0.001, 0.0, 0.001)
    assert coords["Pb"] == (0.18789637, 0.25, 0.1673483)
    assert coords["O1"] == (0.0951, 0.0262, 0.8061)
    assert esd["O1"] == (0.001, 0.001, 0.001)


def test_atoms_whose_coordinates_were_never_refined_are_still_reported(topas_like_driver):
    """座標段を一度も受理していなくても**全原子が CIF (吸着後) の値で載る** (GSAS と同じ)。

    GSAS は原子行を読むので精密化の有無によらず全原子を返す。片方のバックエンドだけ原子が
    欠けると、一致判定はその原子を黙って比較対象から外す。esd は対称固定が ``0.0``、
    動かせたのに動かさなかった軸は ``None`` (この精密化では決まっていない)。
    """
    topas_like_driver([(30.0, {}, ())])
    result = eng.run_topas_rietveld([_histogram()], [_phase()], recipe=(_SCALE_ONLY,))
    assert result.atom_coords["PbSO4"] == {
        "Pb": (0.188, 0.25, 0.167),
        "S": (0.063, 0.25, 0.686),
        "O1": (0.095, 0.026, 0.806),
    }
    assert result.atom_coord_esd["PbSO4"] == {
        "Pb": (None, 0.0, None),
        "S": (None, 0.0, None),
        "O1": (None, None, None),
    }


def test_coordinates_frozen_after_refinement_keep_the_carried_value(topas_like_driver):
    """段 1 で精密化し後段で凍結した座標は**持ち越した精密化値**で返す (CIF 値でも 0 でもない)。

    最後に受理した段では解放していないので esd は ``None`` — GSAS も最終の共分散に載らない
    変数の su は持たない。
    """
    topas_like_driver([
        (30.0, _REFINED_COORDS, ()),
        (20.0, {}, ()),
    ])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(
            RefinementStage(label="S0", flags={"coords": True}),
            RefinementStage(label="S1", flags={"freeze_others": True, "uiso": True}),
        ),
    )
    assert result.atom_coords["PbSO4"]["S"] == (0.06328548, 0.25, 0.68430616)
    assert result.atom_coord_esd["PbSO4"]["S"] == (None, 0.0, None)


def test_joint_reports_unrefined_coordinates_through_the_shared_names(topas_like_driver):
    """joint では座標が共有 ``prm`` に持ち上がる。**持ち上げ先の名前で**値を回収する。"""
    topas_like_driver([(30.0, {}, ())])
    hist = _histogram()
    result = eng.run_topas_rietveld(
        [replace(hist, temperature=295.0), replace(hist, temperature=10.0)], [_phase()],
        recipe=(_SCALE_ONLY,),
    )
    assert result.atom_coords["PbSO4"]["S"] == (0.063, 0.25, 0.686)
    assert result.atom_coord_esd["PbSO4"]["S"] == (None, 0.0, None)


def test_coordinate_assembly_never_invents_a_value_or_a_zero_esd():
    """組み立て側の規律 (レコードが欠けた・壊れた場合):

    - 3 軸そろわない原子は**載せず、名前を返す** — 欠けた軸を 0.0 で埋めると実在しない位置に
      なり、黙って落とすと原子が消えたことが見えない。
    - 精密化した軸の esd が 0 でも、対称固定でなければ ``None`` (0.0 =「厳密に固定」を捏造
      しない; GSAS の `coord_esd_states` が偽ゼロを落とすのと同じ)。未精密化のレコードは
      値に何が付いていても su を持たない。
    - 同じ軸に両方のレコードがあれば精密化値 (``coord``) が勝つ。
    - **相名に ``/`` が入っても**相ごと消えない (キーは ``相/ラベル/軸`` を後ろから読む)。
    """
    from tsumugin.topas.inp import Param, TopasDocument, TopasHistogram, TopasPhase, TopasSite
    from tsumugin.topas.parse import parse_records

    sulfur = TopasSite("S", "S", Param(0.06), Param(0.25), Param(0.68),
                       free_coord_axes=("x", "z"), fixed_coord_axes=("y",))
    oxygen = TopasSite("O9", "O", Param(0.1), Param(0.2), Param(0.3),
                       free_coord_axes=("x", "y", "z"))
    doc = TopasDocument(
        histograms=(TopasHistogram(data_path="d.xye"),),
        phases=(TopasPhase(phase_name="Pb/S", space_group="Pnma", cell={},
                           sites=(sulfur, oxygen)),),
    )
    records = parse_records(
        "coord\tPb/S\tS\tx\t0.0633\t0.0\n"           # 精密化したが esd が 0
        "coord_unrefined\tPb/S\tS\tz\t0.5\n"          # ↓ 精密化値に負ける
        "coord\tPb/S\tS\tz\t0.6843\t0.0005\n"
        "coord_unrefined\tPb/S\tS\ty\t0.25\t0.01\n"   # 未精密化に付いた数値は su ではない
        "coord\tPb/S\tO9\tx\t0.1\t0.001\n"            # y/z のレコードが無い原子
    )
    coords, esd, gaps = eng._atom_coord_maps(records, doc)
    assert coords == {"Pb/S": {"S": (0.0633, 0.25, 0.6843)}}
    assert esd == {"Pb/S": {"S": (None, 0.0, 0.0005)}}
    assert gaps == ("Pb/S/O9 (y,z)",)


def test_no_accepted_stage_reports_the_starting_coordinates(stub_driver):
    """**全段が失敗/revert しても全原子が出発値で載る** (GSAS は精密化前の原子行を返す)。

    受理した run が無いので TOPAS の評価値は無いが、持ち越しも起きていないので各サイトの
    値がそのまま TOPAS に渡した値である。`refined_cells` が参照セルへ戻るのと同じ扱い。
    """
    stub_driver([TopasRunError("Abnormal program termination")])
    result = eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_stages(("S0", 0)))
    assert math.isinf(result.final_rwp)
    assert result.atom_coords["PbSO4"] == {
        "Pb": (0.188, 0.25, 0.167),
        "S": (0.063, 0.25, 0.686),
        "O1": (0.095, 0.026, 0.806),
    }
    assert result.atom_coord_esd["PbSO4"]["S"] == (None, 0.0, None)
    assert not any("atom_coords" in w for w in result.validity.warnings)


def test_atoms_without_a_full_coordinate_triple_are_reported_not_dropped_silently(
    monkeypatch,
):
    """3 軸そろわない原子は結果から外すが、**外したことを validity と ledger に残す**。"""

    class _Run:
        out_text = "r_p 1.0 r_wp 12.0 r_exp 5.0 gof 2.4\n"
        results_text = (
            "r_wp\t12.0\ngof\t2.4\n"
            "coord_unrefined\tPbSO4\tPb\tx\t0.188\n"
            "coord_unrefined\tPbSO4\tPb\ty\t0.25\n"
            "coord_unrefined\tPbSO4\tPb\tz\t0.167\n"
            "coord_unrefined\tPbSO4\tS\tx\t0.063\n"
        )
        stdout = ""

    monkeypatch.setattr(eng, "run_tc", lambda *a, **k: _Run())
    ledger = Ledger()
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 12.0)), ledger=ledger,
    )
    assert set(result.atom_coords["PbSO4"]) == {"Pb"}
    warning = next(w for w in result.validity.warnings if "atom_coords" in w)
    assert "PbSO4/S (y,z)" in warning and "PbSO4/O1 (x,y,z)" in warning
    gaps = [e for e in ledger.entries if e.kind == "m12_topas_coord_gaps"]
    assert len(gaps) == 1 and gaps[0].payload["atoms"] == [
        "PbSO4/S (y,z)", "PbSO4/O1 (x,y,z)",
    ]


# ---------------- 対称操作の補完失敗 (#219) ----------------


def test_symop_completion_failure_stops_the_run_instead_of_freezing_coordinates(
    tmp_path, stub_driver, monkeypatch
):
    """CIF に対称操作が無く補完にも失敗したら、**座標を黙って凍結したまま完走しない** (#219)。

    以前は空タプルで続行し、座標段は「無言 no-op」としか ledger に残らなかった。
    特殊位置の吸着 (#172) も効かないので単位胞の原子数まで変わりうる。
    """
    from tsumugin.errors import TopasRunError, TsumuginError
    from tsumugin.topas import symmetry

    cif = tmp_path / "nosymops.cif"
    cif.write_text(
        "\n".join(
            line
            for line in Path(_SYNTHETIC.structure_path).read_text(encoding="ascii").splitlines()
            if "_symmetry_equiv_pos" not in line and not line.strip().startswith("'")
        )
        + "\n",
        encoding="ascii",
    )

    def boom(space_group):
        raise TopasRunError("Cannot locate lam from riet_app_3 in data structures")

    monkeypatch.setattr(symmetry, "read_sg_symops", lambda sg, home=None: ())
    monkeypatch.setattr(symmetry, "_generate_sg_file", boom)
    stub_driver([30.0, 20.0])
    with pytest.raises(TsumuginError) as excinfo:
        eng.run_topas_rietveld(
            [_histogram()],
            [PhaseSpec(structure_path=str(cif), phase_name="PbSO4")],
            recipe=_stages(("S0", 0), ("S1", 0)),
        )
    assert type(excinfo.value).__name__ == "TopasSymmetryError"


# ---------------- 新フラグの INP が実 tc.exe に受理されるか (#173) ----------------


@pytest.mark.topas
@pytest.mark.parametrize(
    ("label", "flags"),
    [
        ("preferred_orientation", {"preferred_orientation": 4}),
        ("absorption", {"absorption": True}),
    ],
)
def test_new_flags_produce_inp_that_tc_actually_accepts(label, flags):
    """**tc.exe は構文エラーでも終了コード 0 を返す** — 実行して受理を確かめる。

    翻訳表を「それらしく」書くだけでは、段が rwp=inf → revert に落ちて**黙って何も
    しなかった**ことになる。マニュアルが暗号化 PDF で読めない以上、1 フラグずつ実 tc.exe で
    検算するのが唯一の担保 (実際 `Cylindrical_I_Correction(=name;)` はこれで落ちた)。
    """
    hist = _histogram()
    if flags.get("absorption"):
        # 円筒吸収は反射光学系に当てられない (平板に円筒の式を当てない方針)。
        hist = replace(hist, geometry=Geometry.DEBYE_SCHERRER)
    result = eng.run_topas_rietveld(
        [hist],
        [_phase()],
        recipe=(
            RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
            RefinementStage(label=f"S1 {label}", flags=flags),
        ),
    )
    stage = result.stage_results[-1]
    assert math.isfinite(stage.rwp), f"{label}: tc.exe が INP を受理していない (rwp=inf)"
    _assert_n_params_is_topas_own_count(result)


@pytest.mark.topas
def test_hydrostatic_strain_produces_inp_that_tc_actually_accepts():
    """`hydrostatic_strain` は **joint 専用**なので上のパラメータ表には載せられない。

    同じ観測を 2 本にした最小の joint で、``a = <共有> * (1 + ε);`` を実 tc.exe が
    受理する (= 段が rwp=inf に落ちない) ことを確かめる。
    """
    hist = _histogram()
    result = eng.run_topas_rietveld(
        [replace(hist, temperature=295.0), replace(hist, temperature=10.0)],
        [_phase()],
        recipe=(
            RefinementStage(label="S0", flags={"background": {"coeffs": 6}, "scale": True}),
            RefinementStage(label="S1 cell", flags={"cell": True}),
            RefinementStage(label="S2 strain", flags={"hydrostatic_strain": True}),
        ),
    )
    stage = result.stage_results[-1]
    assert math.isfinite(stage.rwp), "tc.exe が INP を受理していない (rwp=inf)"
    assert stage.n_params > result.stage_results[-2].n_params, (
        "ε が 1 つも増えていない — 段が無言 no-op になっている"
    )
    _assert_n_params_is_topas_own_count(result)


@pytest.mark.topas
@requires_real_data
def test_freeze_others_inp_is_accepted_and_really_freezes_then_releases(tmp_path):
    """#222: ``freeze_others`` の新しい INP (選択配向の係数・``Simple_Axial_Model`` の ``!``) を
    実 tc.exe が受理し、**凍結した値が本当に動かず**、再適用で**本当に動き出す**こと。

    段のループ (受理/revert) を通さず文書を直接回す — 合成データだと段が revert されて
    選択配向の係数展開形 (精密化後の形) が次段に届かず、凍結の INP を検められないため。
    """
    from tsumugin.topas.carry import carry_refined_values
    from tsumugin.topas.driver import run_tc
    from tsumugin.topas.flags import apply_stage
    from tsumugin.topas.parse import named_refined_values_from_out

    hist = HistogramSpec(
        data_path=str(_PBSO4_XRA), instrument_path=str(_PBSO4_PRM),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
    )
    doc = eng._build_document(
        [hist], [PhaseSpec(structure_path=str(_PBSO4_CIF), phase_name="PbSO4")], tmp_path,
        background_coeffs=6, max_cyc=12,
    )

    def run(doc, label, flags):
        doc = apply_stage(doc, RefinementStage(label=label, flags=flags))
        inp = doc.render()
        out = run_tc(inp, workdir=tmp_path, basename=label)
        rwp, _, _ = eng._metrics(out.out_text, out.results_text)
        assert math.isfinite(rwp), f"{label}: tc.exe が INP を受理していない"
        refined = named_refined_values_from_out(out.out_text)
        doc, _ = carry_refined_values(doc, out.out_text)
        return doc, inp, refined

    doc, _, _ = run(doc, "s0", {"background": {"coeffs": 6}, "scale": True, "cell": True})
    doc, _, refined = run(doc, "s1", {
        "preferred_orientation": 4, "profile_asymmetry": True, "size_strain": True,
        "profile": True, "displacement": True,
    })
    po = sorted(name for name in refined if name.startswith("po_PbSO4_h0_c"))
    released = {"axial_h0", "csl_PbSO4_h0", "strl_PbSO4_h0", "ze0", *po}
    assert po and released <= set(refined), "前提: 凍結する対象が s1 で精密化されている"

    doc, inp, refined = run(doc, "s2", {"freeze_others": True})
    assert all(f"!{name} " in inp for name in po), "選択配向の係数が ! 付きで残っていない"
    assert "Simple_Axial_Model(!axial_h0," in inp
    assert not released & set(refined), f"凍結したのに動いた: {sorted(released & set(refined))}"

    _, _, refined = run(doc, "s3", {"preferred_orientation": 4, "profile_asymmetry": True})
    assert set(po) | {"axial_h0"} <= set(refined), "再適用で係数が解放されていない"


# ---------------- joint の総合指標 (#174) ----------------

#: 実測: joint (X 線 + CW 中性子 PbSO4) の ``.out`` 先頭行は**全ヒストグラム込み**の r_wp、
#: xdd0 の中に置いた ``Out(Get(r_wp))`` は**その xdd だけ**の r_wp を返す。
_JOINT_OUT = "r_p 8.08 r_wp 10.7719291 r_exp 4.99 gof 2.15572354\n"
_JOINT_RESULTS = "r_wp\t8.63512963\ngof\t1.75145516\nhist_rwp\th0\t8.63512963\n"


def test_joint_metrics_come_from_the_global_out_header():
    """**joint では ``results.txt`` の r_wp は第 1 ヒストグラムのものでしかない**。

    `Out(Get(r_wp))` は書かれた ``xdd`` ブロックの値を返す。これを総合値として使うと、
    第 2 ヒストグラムの当てはまりが悪化していても段が受理され、しかも**報告された数字が
    名乗っている量と違う**ことになる (実 PbSO4 joint で 8.635 と 10.772)。
    """
    rwp, gof, _ = eng._metrics(_JOINT_OUT, _JOINT_RESULTS)
    assert rwp == pytest.approx(10.7719291)
    assert gof == pytest.approx(2.15572354)


def test_single_histogram_metrics_are_unchanged():
    """単一ヒストグラムでは両者が一致するので、切り替えても値は変わらない (非回帰)。"""
    out = "r_p 6.18 r_wp 8.09334778 r_exp 4.93 gof 1.64156606\n"
    rwp, gof, _ = eng._metrics(out, "r_wp\t8.09334778\ngof\t1.64156606\n")
    assert rwp == pytest.approx(8.09334778)


def test_metrics_fall_back_to_the_records_when_the_out_header_is_missing():
    """``.out`` が壊れていても results.txt があれば段の判定はできる。"""
    rwp, gof, _ = eng._metrics("iters 0\n", "r_wp\t9.0\ngof\t1.2\n")
    assert rwp == pytest.approx(9.0) and gof == pytest.approx(1.2)


def test_per_histogram_rwp_is_reported():
    """総合値だけでなく**ヒストグラムごと**の r_wp も残す (どちらが悪いか分からないと直せない)。"""
    result = eng._per_histogram_rwp(_JOINT_RESULTS)
    assert result == {0: pytest.approx(8.63512963)}


# ---------------- 解放パラメータ数: 報告値を数えない ----------------

#: 実 tc.exe の ``.out`` (GSAS-II チュートリアル PbSO4, 公開データ) の S2 (cell+displacement)。
#: 精密化したのは ze0 + 背景 6 + scale + 格子 3 + TCHZ 3 = **14** で、TOPAS 自身の相関行列
#: ``C_matrix_normalized`` も 14 行。``MVW(...)`` の体積 ``318.521`_0.008`` と重量分率
#: ``100.000`_0.000`` は TOPAS が計算して書き戻す**報告値**だが、同じ ``value`_esd`` 記法を持つ。
_S2_OUT = r"""' generated by tsumugin (do not edit by hand)
r_p  11.2402923 r_wp  14.4391214 r_exp  4.93892969 gof  2.9235325
r_wp_dash  19.8124404 r_exp_dash  6.77688395
do_errors
iters 1200
xdd "hist0.xye"
   prm ze0 -0.046862591`_0.000483029713 min -0.5 max 0.5 del = .01 Yobs_dx_at(X1);
   th2_offset = ze0;
   One_on_X(!oox0, 0)
   bkg @  141.563014`_0.727519294  39.9097028`_1.17939629  15.4348254`_1.06701539  14.44522`_1.05791364 -8.02849886`_0.943640831 -9.40639641`_0.93028814
   str
      phase_name "PbSO4"
      space_group Pnma
      a PbSO4_a  8.479139`_0.000126
      b PbSO4_b  5.398019`_0.000082
      c PbSO4_c  6.959088`_0.000106
      site Pb x !PbSO4_Pb_x 0.1882 y !PbSO4_Pb_y 0.25 z !PbSO4_Pb_z 0.167 occ Pb !PbSO4_Pb_occ 1.0 beq !PbSO4_Pb_beq 0.7895683520871487
      TCHZ_Peak_Type(pku0_PbSO4, 0.0435481457`_0.00173722982, pkv0_PbSO4,-0.0357996052`_0.00212763159, pkw0_PbSO4, 0.0183637685`_0.00054885659, !pkz0_PbSO4, 0.0, !pkx0_PbSO4, 0.0, !pky0_PbSO4, 0.03)
      scale PbSO4_scale_h0  0.000197388971`_5.812e-07
      MVW( 1213.050, 318.521`_0.008, mvw_wt_PbSO4_h0  100.000`_0.000)
      Out(mvw_wt_PbSO4_h0, "wt_frac\tPbSO4\t%.8f", "\t%.8f\n")
C_matrix_normalized
{
                             1   2   3   4   5   6   7   8   9  10  11  12  13  14
ze0                    1:  100  -1  -0  -1  -1   0  -0  -0  52  53  56  -3   1   4
bkg2630385173784       2:   -1 100  37  45  23  27   6 -35   0  -0  -0  -6   3  -3
bkg2630385174000       3:   -0  37 100  36  53  20  33 -10  -1   1  -1  -4   3  -2
bkg2630385174216       4:   -1  45  36 100  30  46  16  10  -2   1  -1  -1   3  -3
bkg2630385174432       5:   -1  23  53  30 100  26  47  -4  -1   0  -1   4  -3   1
bkg2630385174648       6:    0  27  20  46  26 100  17   2  -0   1   0   2  -4   5
bkg2630385174864       7:   -0   6  33  16  47  17 100   1  -0   1  -1  -3   4  -5
PbSO4_scale_h0         8:   -0 -35 -10  10  -4   2   1 100  -1   1  -1   6  -2   3
PbSO4_a                9:   52   0  -1  -2  -1  -0  -0  -1 100   9  12  -2  -1   6
PbSO4_b               10:   53  -0   1   1   0   1   1   1   9 100   9  -3   1   1
PbSO4_c               11:   56  -0  -1  -1  -1   0  -1  -1  12   9 100   1  -2   5
pku0_PbSO4            12:   -3  -6  -4  -1   4   2  -3   6  -2  -3   1 100 -93  78
pkv0_PbSO4            13:    1   3   3   3  -3  -4   4  -2  -1   1  -2 -93 100 -94
pkw0_PbSO4            14:    4  -3  -2  -3   1   5  -5   3   6   1   5  78 -94 100
}
"""


def _correlation_matrix_size(out_text: str) -> int:
    """TOPAS 自身が数えた精密化パラメータ数 (``C_matrix_normalized`` の行数)。

    行は ``名前  番号:  相関…`` (列見出しは空白始まり、``{``/``}`` に ``:`` は無い)。名前が
    列幅を超えて番号と接しても数えられるよう、名前と番号の間の空白は要求しない。
    """
    _, _, matrix = out_text.partition("C_matrix_normalized")
    return len(re.findall(r"(?m)^\S[^\n:]*\d:", matrix))


def _assert_n_params_is_topas_own_count(result) -> None:
    """**実 tc.exe の全段で ``n_params`` = TOPAS 自身の相関行列の行数**。

    数える側は既知の報告値 (``MVW``) を除いているだけなので、報告値を書き戻す macro が INP に
    増えると黙って過大計数に戻る。実 tc.exe を回すテストの成果物で毎回これを検算する
    (追加の精密化はしない — 段の ``.out`` は成果物として既に残っている)。
    """
    project = Path(result.project_path)
    assert project.is_dir(), f"成果物が無い: {result.project_path!r}"
    checked = 0
    for index, stage in enumerate(result.stage_results):
        if not math.isfinite(stage.rwp):
            continue  # tc.exe が失敗した段には相関行列が無い
        out = (project / f"stage{index}.out").read_text(encoding="utf-8")
        expected = _correlation_matrix_size(out)
        assert expected > 0, f"stage{index}: 相関行列が無い (do_errors が外れた?)"
        assert stage.n_params == expected, (
            f"{stage.label}: n_params={stage.n_params} だが TOPAS が精密化したのは {expected}"
        )
        checked += 1
    assert checked, "比べた段が無い (精密化が回っていない)"


def test_n_params_does_not_count_the_values_mvw_reports():
    """**``MVW`` の体積・重量分率は解放パラメータではない**。

    数えると相 × ヒストグラムごとに 1–2 個の過大計数になる。``n_params`` は無言 no-op 検出と
    BIC (``χ² + n_params·ln n_obs``) に入るので、相数の違うモデルの比較が相の数だけ偏る。
    実 PbSO4 の S0 (背景 6 + scale 1) が 8 と報告されていた。
    """
    _, _, n_params = eng._metrics(_S2_OUT, "")
    assert _correlation_matrix_size(_S2_OUT) == 14  # fixture の前提 (TOPAS 自身の計数)
    assert n_params == 14, f"n_params={n_params}: MVW の報告値を精密化パラメータと数えている"


#: 同じ S2 の INP から ``do_errors`` だけを外して実 tc.exe で回した ``.out`` (Rwp は同一)。
#: esd は付かず**バッククォートだけ**が精密化値 (と MVW の報告値) に残り、相関行列も出ない。
_S2_OUT_WITHOUT_ERRORS = r"""r_p  11.2402923 r_wp  14.4391214 r_exp  4.93892969 gof  2.9235325
iters 1200
xdd "hist0.xye"
   prm ze0 -0.046862591` min -0.5 max 0.5 del = .01 Yobs_dx_at(X1);
   bkg @  141.563014`  39.9097028`  15.4348254`  14.44522` -8.02849886` -9.40639641`
   str
      a PbSO4_a  8.479139`
      b PbSO4_b  5.398019`
      c PbSO4_c  6.959088`
      site Pb x !PbSO4_Pb_x 0.1882 y !PbSO4_Pb_y 0.25 z !PbSO4_Pb_z 0.167 occ Pb !PbSO4_Pb_occ 1.0 beq !PbSO4_Pb_beq 0.7895683520871487
      TCHZ_Peak_Type(pku0_PbSO4, 0.0435481457`, pkv0_PbSO4,-0.0357996052`, pkw0_PbSO4, 0.0183637685`, !pkz0_PbSO4, 0.0, !pkx0_PbSO4, 0.0, !pky0_PbSO4, 0.03)
      scale PbSO4_scale_h0  0.000197388971`
      MVW( 1213.050, 318.521`, mvw_wt_PbSO4_h0  100.000`)
      Out(mvw_wt_PbSO4_h0, "wt_frac\tPbSO4\t%.8f", "\t%.8f\n")
"""


def test_n_params_without_do_errors_counts_the_backticked_values():
    """**印はバッククォート** — esd を要求すると ``do_errors`` 無しで全段 ``n_params=0`` になる。

    0 が続くと無言 no-op 検出の「母数が増えない」が常に成立し、BIC から母数の項が消える。
    持ち越し (`named_refined_values_from_out`) は同じ ``.out`` をバッククォートで正しく読むので、
    2 つのパーサが「何が精密化されたか」で食い違うことにもなる。
    """
    _, _, n_params = eng._metrics(_S2_OUT_WITHOUT_ERRORS, "")
    assert n_params == 14, f"n_params={n_params} (do_errors 付きの同じ段は 14)"


def test_validity_receives_phase_fractions_as_a_sequence():
    """**`check_validity` は相分率を「値の並び」で取る** — dict を渡すと和がキー文字列になる。

    単相では和=1 検査が (要素 1 つなので) たまたま通り、**多相で初めて TypeError になる**。
    T4 (NAC+CaF2) を回して露見した。
    """
    report = eng._validity(
        refined_cells={"A": (5.0, 5.0, 5.0, 90.0, 90.0, 90.0)},
        reference_cells={},
        atom_uiso={"A": {"X": 0.01}},
        atom_occupancy={"A": {"X": 1.0}},
        weight_fractions={"A": 60.0, "B": 40.0},
        converged=True,
    )
    assert isinstance(report.passed, bool)
    assert any("fraction" in name or "分率" in note for name, _, note in report.checks)


# ---------------- ベンチマーク回帰ガード (#172-#174) ----------------

_M7 = Path("docs/benchmark/testdata/m7")

#: T4 の実測 Rwp (**GSAS T4 と同一のデータリミット**で測った値, 2026-08-19)。
#: **合格基準ではない** — 合格基準は ≤15% (GSAS ~12.8%) で、W2 で TOF のピーク形状を
#: 詰めてから課す。
#:
#: ⚠ 以前記録されていた 30.9% は**リミットが違う**測定 (11BM 2-40° / PG3 7000-100000・
#: 26500-200000 µs) の値で、GSAS の 12.8% とは比較できない。同一条件での初回測定は 68.61% で、
#: **既定設定 (背景 6 項・種付けなし) の決定論値**である。調整済み設定 (背景 20 項 + 放射光の
#: profile 種付け) は下の `test_benchmark_t4_tuned_configuration` で 19.25% — そちらが到達点。
#: ⚠ 一時 43.49% と記録したが、それは **tc.exe のスレッド依存の非決定性**を引いた値だった
#: (同一入力が 43.49/67.62/43.49/29.29% に散らばる)。`driver` が 1 スレッドに固定してからは
#: この値でビット同一に再現する。
#:
#: **2026-10-09 (#218) で 67.62 → 32.95%**。段の間で精密化値を持ち越すようになり、それまで
#: 「CIF の出発値から累積フラグで解き直して」発散 → revert されていた S4 coords / S6 uiso /
#: S7 Lorentzian / S8 非対称が受理されるようになった。⚠ その結果 **validity は fail に
#: なった** (CaF2 の Uiso < 0) — 以前 pass だったのは Uiso 段が revert されていたからで、
#: 調整済み設定と同じ既知の状態が既定でも表に出ただけである (Rwp だけで合格にしない)。
#:
#: **2026-10-19 (#250) で 32.95 → 32.74%**。NAC (I2₁3) の Al1/Na1/F3 は結束した特殊位置
#: (x,x,x) で、それまで TOPAS は一度も解放していなかった (GSAS は解放する)。S4 coords の母数が
#: 3 増え (40 → 43)、3 原子に座標 esd が付くようになった。validity は変わらず fail (CaF2 Uiso)。
#:
#: **2026-10-20 (#221) で 32.74 → 20.13%**。プロファイルの種付けが既定 ON になった (11BM 放射光の
#: 内訳 30.97 → 9.33%)。種付けなしの値 (32.74%) は ``seed_profile=False`` で再現する。
#:
#: **2026-10-20 (#179) で 20.13 → 9.72%** (内訳 8.16 / 11.89 / 10.00; GSAS 14.6 / 10.9 / 10.5)。
#: TOF 経路の写像が 4 か所間違っていた: (1) 旧 GSAS 形式の TOF は Y にビン幅を掛けて保存する
#: 約束なのに割っていなかった (観測/計算が ∝ d でずれる)、(2) ファイルの σ を捨てて √y で
#: 重みを付けていた、(3) GSAS の位置式の ``difB/d`` を落としていた (2.665 Å バンクは 43.7 µs)、
#: (4) ``exp_conv_const`` を時定数と読み違え、TOF の指数テールが ln(1000) = 6.9 倍短かった。
#: validity は変わらず fail (CaF2 Ca の Uiso < 0) — **GSAS も同じデータ・同じ段列で
#: Uiso = −0.0109 (validity fail)** なので TOPAS 固有の欠陥ではない。
#:
#: **2026-12-22 で 9.72 → 9.59%** (規則準拠の段列)。validity は変わらず fail (CaF2 Uiso)。
_T4_RWP_MEASURED = 9.59
_T4_RWP_CEILING = 10.2
#: TOF 2 本の内訳の悪化検出 (実測 11.89 / 10.00)。#179 以前は 30.6 / 44.1% だった。
_T4_TOF_RWP_CEILINGS = (13.0, 11.0)
#: 同条件での観測点数 (11BM 2.5-32° + PG3-1066 11750-103794 µs + PG3-2665 全域)。
_T4_N_OBS = 40150


def _benchmark_available(*paths: Path) -> bool:
    return all(p.is_file() for p in paths)


@pytest.mark.topas
@pytest.mark.skipif(
    not _benchmark_available(_M7 / "labdata" / "FAP.cif", _M7 / "labdata" / "FAP.XRA"),
    reason="M7 実データが無い (gitignore 対象)",
)
def test_benchmark_t1_fluoroapatite():
    """**六方晶の相対強度**の回帰ガード (#172)。

    特殊位置の座標が 1e-8 精度で書けていないと 4f サイトが一般位置へ化け、単位胞に存在しない
    原子が増えて Rwp 42% になる。ピーク位置は正しいままなので Rwp だけでは原因が分からない。
    """
    d = _M7 / "labdata"
    result = eng.run_topas_rietveld(
        [HistogramSpec(
            data_path=str(d / "FAP.XRA"), instrument_path=str(d / "INST_XRY.PRM"),
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
        )],
        [PhaseSpec(structure_path=str(d / "FAP.cif"), phase_name="FAP")],
    )
    assert result.final_rwp < 11.1, (
        f"Rwp {result.final_rwp:.2f} (実測 10.78 — 規則準拠の段列 2026-12-22; GSAS 9.83)"
    )
    assert result.validity.passed, "Uiso/占有率が非物理 (Rwp だけで合格にしない)"
    _assert_n_params_is_topas_own_count(result)


@pytest.mark.topas
@pytest.mark.skipif(
    not _benchmark_available(
        _M7 / "cwneutron" / "garnet.raw", _M7 / "cwneutron" / "garnet_YFeAlO.cif"
    ),
    reason="M7 実データが無い (gitignore 対象)",
)
def test_benchmark_t2_garnet_cw_neutron():
    """**CW 中性子の Lorentz 因子**の回帰ガード (#174)。

    ``1/(sin²θ·cosθ)`` を落とすと強度の 2θ 依存が系統的にずれ、Rwp が 12% で頭打ちになる。
    混合占有が GSAS と同じ値 (16a Fe≈0.58) に落ちることも見る — **両エンジンが同じ構造へ
    収束するか**が M12 で最も重要な観測点。
    """
    d = _M7 / "cwneutron"
    result = eng.run_topas_rietveld(
        [HistogramSpec(
            data_path=str(d / "garnet.raw"), instrument_path=str(d / "inst_d1a.prm"),
            radiation=Radiation.NEUTRON_CW, geometry=Geometry.DEBYE_SCHERRER,
        )],
        [PhaseSpec(
            structure_path=str(d / "garnet_YFeAlO.cif"), phase_name="garnet",
            mixed_occupancy_groups=(("Fe1", "Al1"), ("Al2", "Fe2")),
        )],
    )
    assert result.final_rwp < 5.8, f"Rwp {result.final_rwp:.2f} (実測 5.54, GSAS 4.33)"
    assert result.validity.passed
    assert result.atom_occupancy["garnet"]["Fe1"] == pytest.approx(0.58, abs=0.05)
    _assert_n_params_is_topas_own_count(result)


@pytest.mark.topas
@pytest.mark.skipif(
    not _benchmark_available(
        _M7 / "cwcombined" / "PBSO4.XRA", _M7 / "cwcombined" / "PBSO4.CWN"
    ),
    reason="M7 実データが無い (gitignore 対象)",
)
def test_benchmark_t3_joint_reports_the_global_rwp():
    """**joint の総合 Rwp** の回帰ガード (#174)。

    ``Out(Get(r_wp))`` は書かれた ``xdd`` の値なので、それを総合値と名乗ると第 2
    ヒストグラムが悪化していても段が受理される。総合値が内訳の**いずれよりも小さくない**
    ことを見る (hist0 だけを報告していたら破れる)。
    """
    d = _M7 / "cwcombined"
    result = eng.run_topas_rietveld(
        [
            # 【温度は測定条件】: GSAS T3 は X 線 295 K / 中性子 10 K で、その差を
            #   per-histogram Dij で吸収して 6.66% を出している。温度を与えないと
            #   TOPAS 側は共有セル 1 本で両方を説明しようとする (#173/#178)。
            HistogramSpec(
                data_path=str(d / "PBSO4.XRA"), instrument_path=str(d / "INST_XRY.PRM"),
                radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
                temperature=295.0,
            ),
            HistogramSpec(
                data_path=str(d / "PBSO4.CWN"), instrument_path=str(d / "inst_d1a.prm"),
                radiation=Radiation.NEUTRON_CW, geometry=Geometry.DEBYE_SCHERRER,
                temperature=10.0,
            ),
        ],
        [PhaseSpec(
            structure_path="docs/benchmark/testdata/PbSO4-Wyckoff.cif", phase_name="PbSO4"
        )],
    )
    assert len(result.histogram_rwp) == 2, "内訳が取れていない"
    assert result.final_rwp >= min(result.histogram_rwp) - 1e-9
    # 【基準 ≤9% (2026-12-03 に ≤8% から緩和, ユーザー判断)】: 偏光因子を装置ファイルの
    #   Polariz. 0.7 (49.1°) から組み、#300 でガウス分散に下限を付けた両方の上で 8.39%。
    #   それ以前の 7.46% は X 線側のガウス分散が一部の角度で負のまま出ていた値で、物理的に
    #   あり得ない形で基準を満たしていた。26.4° 固定なら下限ありでも 7.17% (経路の差)。
    #   **2026-12-22**: 規則準拠の段列 (サイズ/歪みを TCHZ と同時に解かない) で 7.53% になり、
    #   緩める前の ≤8% を満たすので戻す。
    assert result.final_rwp < 8.0, f"Rwp {result.final_rwp:.2f} (実測 7.53; GSAS 6.66)"
    # 到達可能な Rwp の検査が joint (共有セル・ε・中性子) でも実 tc.exe に受理されること。
    pawley = result.final_checks["pawley"]
    assert pawley["performed"] is True, pawley
    assert pawley["rwp"] < result.final_rwp and len(pawley["histogram_rwp"]) == 2
    assert result.validity.passed
    # 【段が実際に走ったことを見る】: 温度差の段が落ちて revert されても総合 Rwp は
    #   8.29% で「基準の近く」に見えてしまう (実測: ε の箱が広すぎると tc.exe が
    #   `Invalid d spacing` で異常終了する)。**Rwp だけを見るガードでは検出できない**。
    strain = [s for s in result.stage_results if "hydrostatic_strain" in s.label]
    assert strain, "温度差があるのに歪み段がレシピに出ていない"
    assert not strain[0].reverted, f"歪み段が revert された: {strain[0].note}"
    # 【ε が実 tc.exe から返ること】: 単体テストは自作の results.txt を読ませているだけ
    #   なので、`Out(eps…)` を TOPAS が実際に受理して書くかは実データでしか分からない
    #   (tc.exe は構文エラーでも終了コード 0 を返す)。値は 10 K 側の収縮 (実測 -0.115%) で、
    #   熱膨張 α≈4e-6/K × 285 K ≈ 0.11% と一致し、箱 (±2%) からは 1 桁離れている。
    eps = result.cell_strain.get("PbSO4", {})
    assert set(eps) == {"a_h1", "b_h1", "c_h1"}, f"ε が返っていない: {result.cell_strain}"
    for axis, value in eps.items():
        assert -0.005 < value < 0.0, f"{axis}: {value} (10 K 側は縮むはず)"
    _assert_n_params_is_topas_own_count(result)


@pytest.mark.topas
@pytest.mark.skipif(
    not _benchmark_available(_M7 / "cwcombined" / "PBSO4.XRA"),
    reason="M7 実データが無い (gitignore 対象)",
)
def test_benchmark_t3_reaches_the_true_cell_from_a_3_percent_larger_start():
    """**低角から始める段列**の回帰ガード (R13・R83)。

    全域から始めると、この出発格子では誤った指数付けのまま Rwp 64% で止まる (段は 1 つも
    「失敗」しない)。
    """
    d = _M7 / "cwcombined"
    result = eng.run_topas_rietveld(
        [HistogramSpec(
            data_path=str(d / "PBSO4.XRA"), instrument_path=str(d / "INST_XRY.PRM"),
            radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO,
        )],
        [PhaseSpec(
            structure_path="docs/benchmark/testdata/PbSO4-Wyckoff.cif", phase_name="PbSO4"
        )],
        initial_cells={
            "PbSO4": (8.482 * 1.03, 5.398 * 1.03, 6.959 * 1.03, 90.0, 90.0, 90.0)
        },
    )
    assert result.final_rwp < 9.0, f"Rwp {result.final_rwp:.2f} (実測 8.55)"
    assert result.refined_cells["PbSO4"][0] == pytest.approx(8.482, abs=0.003)


def _t4_histograms(d: Path) -> list[HistogramSpec]:
    """GSAS T4 と**同一の測定条件** (リミット / 温度) のヒストグラム 3 本。

    ``data_format`` は測定条件ではなく「どのローダで読むか」である。GSAS 経路は GSAS-II の
    importer が形式を自分で判別するので ``"GSAS"`` で通るが、TOPAS 経路は
    `reference.io.load_pattern` が読む。PG3 の ``.gsa`` は BANK レコードが ``SLOG … FXYE``
    = **自由形式 X Y E の対数ビン**なので FXYE ローダが正しい (``parse_gsas_powder`` は
    CONST 固定ビンしか読めず SLOG を拒否する = Issue #181)。
    """
    return [
        HistogramSpec(
            data_path=str(d / "11BM_NAC.fxye"), instrument_path=str(d / "11bm_gsas.prm"),
            radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
            data_format="FXYE", two_theta_limits=(2.5, 32.0), temperature=298.0,
        ),
        HistogramSpec(
            data_path=str(d / "PG3_22048.gsa"), instrument_path=str(d / "POWGEN_1066.instprm"),
            radiation=Radiation.NEUTRON_TOF, geometry=Geometry.DEBYE_SCHERRER,
            data_format="FXYE", two_theta_limits=(11750.0, 103794.0), temperature=298.0,
        ),
        HistogramSpec(
            data_path=str(d / "PG3_22049.gsa"), instrument_path=str(d / "POWGEN_2665.instprm"),
            radiation=Radiation.NEUTRON_TOF, geometry=Geometry.DEBYE_SCHERRER,
            data_format="FXYE", temperature=298.0,
        ),
    ]


@pytest.mark.topas
@pytest.mark.skipif(
    not _benchmark_available(
        _M7 / "tofcw" / "11BM_NAC.fxye",
        _M7 / "tofcw" / "PG3_22048.gsa",
        _M7 / "tofcw" / "PG3_22049.gsa",
        _M7 / "tofcw" / "NAC.cif",
    ),
    reason="M7 実データが無い (gitignore 対象)",
)
def test_benchmark_t4_multiphase_tof_synchrotron():
    """T4 (NAC+CaF2 / TOF×2 + 放射光 多相) を **GSAS T4 と同一条件**で測る (#179)。

    仕様は `tests/autorietveld/test_engine_t4.py` と**同じ `HistogramSpec`** にする。
    データリミットが違うまま両者の Rwp を並べても比較にならない — M7 で「T4 非収束の主因は
    データリミット未設定」と実測で結論づけている以上、**リミットは測定条件そのもの**である。

    #179 で TOF の写像を直し、**GSAS と同じ合格基準 (≤15%) を満たす** (実測 9.72%)。加えて
    実測を固定した悪化検出と、TOF 2 本の内訳の悪化検出を置く (総合だけ見ると、重みの大きい
    放射光が TOF の崩れを隠す)。
    """
    d = _M7 / "tofcw"
    histograms = _t4_histograms(d)
    phases = [
        PhaseSpec(structure_path=str(d / "NAC.cif"), phase_name="NAC"),
        PhaseSpec(structure_path=str(d / "CaF2.cif"), phase_name="CaF2"),
    ]
    result = eng.run_topas_rietveld(histograms, phases, max_cyc=10)

    assert len(result.histogram_rwp) == 3, "内訳が取れていない (3 ヒストグラム)"
    # 【条件そのものを固定する】: Rwp の上限だけを見るガードは、**リミットを広げて
    #   都合のよい値を出す**変更を検出できない (実測: 11BM 2-40° へ広げると 30.3% と
    #   「良く」なるが GSAS の 12.8% とは比較できない値になる)。精密化に使った観測点数を
    #   固定して、測定条件が動いたら落ちるようにする。
    assert result.n_obs == _T4_N_OBS, (
        f"観測点数が {result.n_obs} (期待 {_T4_N_OBS}) — データリミットが動いている。"
        "条件が変われば Rwp は比較できない"
    )
    assert result.final_rwp <= 15.0, "GSAS と同じ合格基準 (≤15%) を割った"
    assert result.final_rwp < _T4_RWP_CEILING, (
        f"Rwp {result.final_rwp:.2f} が実測 {_T4_RWP_MEASURED} から悪化 "
        f"(内訳 {[round(v, 2) for v in result.histogram_rwp]})"
    )
    for rwp, ceiling, name in zip(
        result.histogram_rwp[1:], _T4_TOF_RWP_CEILINGS, ("PG3-1066", "PG3-2665")
    ):
        assert rwp < ceiling, f"{name} の Rwp {rwp:.2f} が悪化 (TOF の写像を疑う; #179)"
    # 格子は GSAS (NAC 10.25024 / CaF2 5.46404) の近くに落ちること。両相とも相対 ~1e-4 だけ
    # 大きい (共通の較正差; 相ごとの欠陥なら比が揃わない)。
    assert result.refined_cells["NAC"][0] == pytest.approx(10.2502, rel=3e-4)
    assert result.refined_cells["CaF2"][0] == pytest.approx(5.4640, rel=3e-4)
    # 【既知の赤旗】: CaF2 の Ca が Uiso < 0。**GSAS も同じ条件で −0.0109** (validity fail) なので
    #   TOPAS 固有の欠陥ではなく、データ/モデル側の未解決事項。直ったら落ちて記録の更新を強制する。
    assert not result.validity.passed, (
        "CaF2 の Uiso が負でなくなった — 記録を更新すること (この赤旗は既知の状態の固定)"
    )
    assert result.atom_uiso["CaF2"]["CA1"] < 0.0
    _assert_n_params_is_topas_own_count(result)


@pytest.mark.topas
@pytest.mark.skipif(
    not _benchmark_available(
        _M7 / "tofcw" / "11BM_NAC.fxye",
        _M7 / "tofcw" / "PG3_22048.gsa",
        _M7 / "tofcw" / "PG3_22049.gsa",
        _M7 / "tofcw" / "NAC.cif",
    ),
    reason="M7 実データが無い (gitignore 対象)",
)
def test_benchmark_t4_tuned_configuration():
    """T4 の**到達点** — 背景 20 項 (+ 既定のプロファイル種付け) (#179)。

    既定との差は**背景 20 項だけ** (既定 9.59% → 9.20%, 2026-12-22; #179 以前は 20.13 → 19.23%)。11BM の
    背景を 6 項より細かく表せる (M9 CaTeO3 で 24 項が要った前例と同型) が、#179 で TOF の写像を
    直した後は差が小さい。種付け (``seed_profile``) は #221 で既定 ON に
    なった — TOPAS は装置ファイルのプロファイルを読まないので、汎用初期値から遠い放射光では
    **桁で効く** (種付けなしの既定は 32.74%)。下の ``seed_profile=True`` は既定と同じ値を
    明示しているだけで、到達点の構成を字面に残すために置いている。

    ⚠ #218 以前に記録した「24 項にすると X 線 Lorentzian 段が revert されて 67% へ跳ねる」
    「CW 中性子では種付けで悪化する (garnet 5.54 → 9.76%)」は、どちらも**段を出発値から解き
    直していた**ことの産物で、#218 後は再現しない (24 項 21.11% / garnet 5.557 → 5.557%)。

    ⚠ **物理妥当性は現在落ちる**: CaF2 の Ca が Uiso < 0 になる。**GSAS も同じデータ・同じ段列で
    Uiso = −0.0109** なので TOPAS 固有ではない (#179 で確認)。`assert not passed` は**既知の状態の
    記録**であり、直ったらこのテストが落ちて記録の更新を強制する。**Rwp だけで合格にしない**
    規律のための明示的な赤旗である。
    """
    d = _M7 / "tofcw"
    result = eng.run_topas_rietveld(
        _t4_histograms(d),
        [
            PhaseSpec(structure_path=str(d / "NAC.cif"), phase_name="NAC"),
            PhaseSpec(structure_path=str(d / "CaF2.cif"), phase_name="CaF2"),
        ],
        max_cyc=10,
        background_coeffs=20,
        seed_profile=True,
    )
    assert result.final_rwp < 10.0, f"Rwp {result.final_rwp:.2f} (実測 9.20, GSAS 12.76)"
    assert result.histogram_rwp[0] < 8.0, "放射光の種付けが効いていない (実測 6.88)"
    assert not result.validity.passed, (
        "CaF2 の Uiso が負でなくなった — 記録を更新すること (この赤旗は既知の状態の固定)"
    )
    _assert_n_params_is_topas_own_count(result)

def test_cell_strain_is_reported_from_the_records(stub_driver, monkeypatch):
    """段が効いた理由 (ε がいくつだったか) を結果から読めること。

    ``refined_cells`` は**構造としての 1 本のセル**なので、温度差をどれだけ吸収したかは
    そこからは読めない。出さないと「段が効いた」も「ε が箱に張り付いた (非物理)」も
    結果に現れない。
    """
    class _Run:
        out_text = "r_p 1.0 r_wp 12.0 r_exp 5.0 gof 2.4\n"
        results_text = (
            "r_wp\t12.0\ngof\t2.4\n"
            "cell_strain\tPbSO4\ta\th1\t0.0031\t0.0002\n"
        )
        stdout = ""

    monkeypatch.setattr(eng, "run_tc", lambda *a, **k: _Run())
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 12.0)),
    )
    assert result.cell_strain == {"PbSO4": {"a_h1": 0.0031}}


def test_stage_results_carry_the_noop_and_revert_decisions(stub_driver):
    """TOPAS も段の判定 (no-op・revert 理由) を結果に載せる — ② が "unrecorded"/null に縮退しない
    (fit-then-judge P1a セルフレビュー N2)。"""
    stub_driver([30.0, 30.0, TopasRunError("Abnormal program termination"), 40.0])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=_stages(("S0", 30.0), ("S1", 30.0), ("S2", 0), ("S3", 0)),
    )
    first, noop, failed, worse = result.stage_results
    assert first.is_noop is False and first.revert_reason is None
    assert noop.is_noop is True and noop.revert_reason is None
    assert failed.reverted and failed.revert_reason == "error"
    assert worse.reverted and worse.revert_reason == "worse"


def test_ledger_uses_the_same_revert_reason_vocabulary_as_the_result(stub_driver):
    """ledger (`m12_topas_stage`) と結果で revert 理由の語彙を揃える (受理 None・失敗 "error")。"""
    ledger = Ledger()
    stub_driver([30.0, TopasRunError("Abnormal program termination")])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()], recipe=_stages(("S0", 30.0), ("S1", 0)), ledger=ledger
    )
    entries = [e.payload for e in ledger.entries if e.kind == "m12_topas_stage"]
    assert [e["revert_reason"] for e in entries] == [s.revert_reason for s in result.stage_results]
    assert [e["revert_reason"] for e in entries] == [None, "error"]


# ---------------- 結束した特殊位置 (#250) ----------------

_TIED_CIF = """\
data_tied
_cell_length_a    10.20000
_cell_length_b    10.20000
_cell_length_c    10.20000
_cell_angle_alpha 90.0000
_cell_angle_beta  90.0000
_cell_angle_gamma 90.0000
_symmetry_space_group_name_H-M   'P 1'
_symmetry_Int_Tables_number      1
loop_
 _symmetry_equiv_pos_as_xyz
 {ops}
loop_
 _atom_site_label
 _atom_site_type_symbol
 _atom_site_fract_x
 _atom_site_fract_y
 _atom_site_fract_z
 _atom_site_occupancy
 _atom_site_U_iso_or_equiv
 {atoms}
"""


def _tied_spec(tmp_path, ops, atoms) -> PhaseSpec:
    path = tmp_path / "tied.cif"
    path.write_text(
        _TIED_CIF.format(ops="\n ".join(f"'{op}'" for op in ops), atoms="\n ".join(atoms)),
        encoding="ascii",
    )
    return PhaseSpec(structure_path=str(path), phase_name="T")


def test_coords_stage_moves_a_tied_site_through_its_lead_axis(monkeypatch, tmp_path):
    """★実行経路で: 座標段の INP は (x,x,x) の主軸を解放し、従属軸を式で書く (#250)。"""
    sent: list[str] = []

    def fake_run_tc(inp_text, **kwargs):
        sent.append(inp_text)
        return _FakeRun(30.0 - len(sent))

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    spec = _tied_spec(
        tmp_path,
        ("x,y,z", "z,x,y", "y,z,x", "y,x,z", "x,z,y", "z,y,x"),
        ("K1 K 0.30000 0.30000 0.30000 0.250 0.02000",),
    )
    eng.run_topas_rietveld(
        [_histogram()], [spec],
        recipe=(
            RefinementStage(label="S0", flags={"background": {"coeffs": 6}}),
            RefinementStage(label="S1", flags={"coords": True}),
        ),
    )
    assert "site K1 x !T_K1_x 0.3 y =T_K1_x; z =T_K1_x; " in sent[0]
    assert "site K1 x T_K1_x 0.3 y =T_K1_x; z =T_K1_x; " in sent[1]


def _plane_tied_spec(tmp_path, **kw) -> PhaseSpec:
    """A は 3 軸が平面 z = (x+y)/2 に結束 (主軸 1 本で書けない)、B は一般位置。"""
    spec = _tied_spec(
        tmp_path,
        ("x,y,z", "x,y,x+y-z"),
        ("A O 0.10000 0.30000 0.20000 1.000 0.01000",
         "B O 0.12300 0.45600 0.78900 1.000 0.01000"),
    )
    return replace(spec, **kw)


_WITH_COORDS = (
    RefinementStage(label="S0", flags={"background": {"coeffs": 6}}),
    RefinementStage(label="S1", flags={"coords": True}),
)


def test_tied_axes_that_cannot_be_released_are_warned_not_silently_fixed(stub_driver, tmp_path):
    """主軸 1 本で書けない結束 (像が 2 次元) は解放しない — が、**黙らない**:
    ``ValidityReport.warnings`` と ledger に「解放できなかった軸」を残す (#250)。"""
    stub_driver([30.0, 20.0])
    ledger = Ledger()
    result = eng.run_topas_rietveld(
        [_histogram()], [_plane_tied_spec(tmp_path)], recipe=_WITH_COORDS, ledger=ledger,
    )
    warned = [w for w in result.validity.warnings if "解放できなかった" in w]
    assert len(warned) == 1 and "T/A (x,y,z)" in warned[0], result.validity.warnings
    assert "T/B" not in warned[0]
    entries = [e for e in ledger.entries if e.kind == "m12_topas_unreleased_coords"]
    assert len(entries) == 1
    assert entries[0].payload["atoms"] == ["T/A (x,y,z)"]


@pytest.mark.parametrize(
    ("spec_kw", "recipe"),
    [
        ({"frozen_coord_labels": ("A",)}, _WITH_COORDS),
        ({}, (RefinementStage(label="S0", flags={"background": {"coeffs": 6}}),
              RefinementStage(label="S1", flags={"uiso": True}))),
    ],
    ids=["frozen by the user", "no coords stage"],
)
def test_unreleased_axes_are_not_reported_when_nothing_would_release_them(
    stub_driver, tmp_path, spec_kw, recipe
):
    """利用者が凍結した原子・座標段の無いレシピでは、どちらのエンジンでも座標は動かない —
    「エンジンの限界」として警告しない (意図した凍結をノイズで覆わない)。"""
    stub_driver([30.0, 20.0])
    ledger = Ledger()
    result = eng.run_topas_rietveld(
        [_histogram()], [_plane_tied_spec(tmp_path, **spec_kw)], recipe=recipe, ledger=ledger,
    )
    assert not [w for w in result.validity.warnings if "解放できなかった" in w]
    assert not [e for e in ledger.entries if e.kind == "m12_topas_unreleased_coords"]


# ---------------- 種付けの既定 (#221) ----------------


def _seedable_histogram(tmp_path) -> HistogramSpec:
    """Caglioti 係数を持つ CW 装置ファイル (種付けの材料がある) のヒストグラム。"""
    prm = tmp_path / "seed.instprm"
    prm.write_text(
        "".join(f"{line}\n" for line in (
            "#GSAS-II instrument parameter file",
            "Type:PXC",
            "Bank:1.0",
            "Lam:1.540600",
            "Zero:0.0",
            "Polariz.:0.7",
            "U:2.0",
            "V:-2.0",
            "W:5.0",
            "X:0.0",
            "Y:0.0",
            "Z:0.0",
            "SH/L:0.002",
        )),
        encoding="ascii",
    )
    return replace(_histogram(), instrument_path=str(prm))


def _first_inp(monkeypatch, tmp_path, **kw) -> str:
    sent: list[str] = []

    def fake_run_tc(inp_text, **kwargs):
        sent.append(inp_text)
        return _FakeRun(30.0)

    monkeypatch.setattr(eng, "run_tc", fake_run_tc)
    eng.run_topas_rietveld(
        [_seedable_histogram(tmp_path)], [_phase()], recipe=_stages(("S0", 0)), **kw
    )
    return sent[0]


def test_the_profile_is_seeded_from_the_instrument_file_by_default(monkeypatch, tmp_path):
    """★#221: TOPAS 経路は既定で装置ファイルの Caglioti 係数から TCHZ を始める。

    #218 後の実測で種付けが悪化させる構成は無く (9 構成、Rwp の差は最大 +0.017 ポイント・
    validity は不変)、放射光では桁で効く (T4 32.74 → 20.13%)。GSAS は装置ファイルの
    U,V,W から始めるので、既定 ON は両エンジンの出発点を揃えることでもある。
    """
    default = _first_inp(monkeypatch, tmp_path)
    seeded = _first_inp(monkeypatch, tmp_path, seed_profile=True)
    unseeded = _first_inp(monkeypatch, tmp_path, seed_profile=False)
    assert default == seeded
    assert default != unseeded, "種付けしても INP が変わらない — 材料のある装置ファイルではない"


# ---------------- 逐次経路の初期値 (#249 第 1 段) ----------------
#
# 逐次 (M9)・アンカー (M10) の runner は、直前フレームの格子と相分率を次フレームの出発値に
# 渡し、少数相の格子を分率で凍結する。GSAS 経路 (`run_auto_rietveld`) と同じ意味で効くことを
# **INP に書かれた値**で確かめる (受け取って捨てる実装はここで落ちる)。

_SCALE_DECL = re.compile(r"(?m)^\s*scale !?(\w+_scale_h\d+) (\S+)$")


def _scales(inp_text: str) -> "dict[str, float]":
    """INP の ``scale`` 宣言 → 値。"""
    return {name: float(value) for name, value in _SCALE_DECL.findall(inp_text)}


def _two_phases() -> "list[PhaseSpec]":
    return [_phase(), replace(_phase(), phase_name="Minor")]


def test_initial_cells_seed_the_first_stage(topas_like_driver):
    """直前フレームの格子 (``initial_cells``) から始まる。種の無い相は CIF の格子のまま。"""
    seen = topas_like_driver([(30.0, {}, ())])
    eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(RefinementStage(label="S0", flags={"cell": True}),),
        initial_cells={"PbSO4": (8.5, 5.41, 6.97, 90.0, 90.0, 90.0)},
    )
    first = seen[0]
    assert "a PbSO4_a 8.5\n" in first
    assert "b PbSO4_b 5.41\n" in first
    assert "c PbSO4_c 6.97\n" in first
    assert "a Minor_a 8.48\n" in first, "種を渡していない相の格子が変わった"


def test_initial_cells_leave_symmetry_tied_axes_as_references():
    """対称で従属する軸 (``b =Get(a);``) は参照式のまま — 値を書くと結束が切れる。"""
    from tsumugin.topas.inp import Param, TopasPhase

    phase = TopasPhase(
        phase_name="C", space_group="Fm-3m",
        cell={"a": Param(5.0), "b": Param.reference("Get(a)"),
              "c": Param.reference("Get(a)")},
    )
    seeded = eng._seed_cell(phase, (5.1, 5.2, 5.3))
    assert seeded.cell["a"].value == 5.1
    assert seeded.cell["b"].expression == "Get(a)"
    assert seeded.cell["c"].expression == "Get(a)"


def test_initial_cells_leave_angles_fixed_at_special_values():
    """特殊値に固定した角 (単斜の α/γ = 90°) には種を書かない — 種の丸めで 90° から外れる。"""
    from tsumugin.topas.inp import Param, TopasPhase

    phase = TopasPhase(
        phase_name="M", space_group="P21/c",
        cell={"a": Param(5.0), "b": Param(6.0), "c": Param(7.0),
              "al": Param(90.0), "be": Param(100.0), "ga": Param(90.0)},
        free_cell_keys=("a", "b", "c", "be"),
    )
    seeded = eng._seed_cell(phase, (5.1, 6.1, 7.1, 89.9997, 100.2, 90.0003))
    assert [seeded.cell[k].value for k in ("a", "b", "c", "be")] == [5.1, 6.1, 7.1, 100.2]
    assert seeded.cell["al"].value == 90.0
    assert seeded.cell["ga"].value == 90.0


def test_seeded_cell_is_the_validity_reference(topas_like_driver):
    """種を渡した相の格子妥当性は**種**と比べる (GSAS と同じ: フレーム間ドリフトを見る)。

    a=8.53 は CIF (8.48) から 0.59% (許容 0.5% 超) だが、種 8.53 からは 0%。熱膨張する系列で
    CIF と比べると後半フレームが必ず不合格になる (`run_auto_rietveld` の reference_cells 規則)。
    """
    topas_like_driver([(30.0, {"PbSO4_a": 8.53}, ())])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(RefinementStage(label="S0", flags={"cell": True}),),
        initial_cells={"PbSO4": (8.53, 5.4, 6.96)},
    )
    checks = {name: ok for name, ok, _ in result.validity.checks}
    assert checks["lattice_PbSO4_a"] is True
    assert checks["lattice_PbSO4_b"] is True


def test_explicit_reference_cells_win_over_the_seed(topas_like_driver):
    topas_like_driver([(30.0, {"PbSO4_a": 8.53}, ())])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(RefinementStage(label="S0", flags={"cell": True}),),
        initial_cells={"PbSO4": (8.53, 5.4, 6.96)},
        reference_cells={"PbSO4": (8.48, 5.4, 6.96, 90.0, 90.0, 90.0)},
    )
    checks = {name: ok for name, ok, _ in result.validity.checks}
    assert checks["lattice_PbSO4_a"] is False


def test_initial_fractions_split_the_starting_scales(topas_like_driver):
    """相分率の種は**比**として効く: 種を渡した相の出発 scale の合計を比で配り直す。

    TOPAS の相分率は相ごとの ``scale`` そのもので、和の拘束が無い。GSAS の HAP Scale の
    ように相対値をそのまま書くと、出発 scale の桁 (既定 1e-4) が崩れる。
    """
    seen = topas_like_driver([(30.0, {}, ())])
    eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(RefinementStage(label="S0", flags={"scale": True}),),
        initial_fractions={"PbSO4": 0.75, "Minor": 0.25},
    )
    scales = _scales(seen[0])
    assert scales["PbSO4_scale_h0"] == pytest.approx(1.5e-4)
    assert scales["Minor_scale_h0"] == pytest.approx(0.5e-4)


@pytest.mark.parametrize(
    "fractions",
    [
        {"PbSO4": 0.0, "Minor": 0.0},
        {"PbSO4": float("nan"), "Minor": float("inf")},
        {"Ghost": 1.0},
        {},
    ],
    ids=["all-zero", "non-finite", "unknown-phase", "empty"],
)
def test_initial_fractions_that_cannot_seed_leave_the_default_start(topas_like_driver, fractions):
    """種にできない分率は**何もしない** (全相 0 で始めると精密化が動けない; GSAS と同じ fail-open)。"""
    seen = topas_like_driver([(30.0, {}, ())])
    eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(RefinementStage(label="S0", flags={"scale": True}),),
        initial_fractions=fractions,
    )
    assert _scales(seen[0]) == {"PbSO4_scale_h0": 1e-4, "Minor_scale_h0": 1e-4}


def test_minor_phase_cell_is_frozen_by_the_live_fraction(topas_like_driver):
    """格子段の時点の**精密化済み** scale で分率を測り、閾値未満の相の格子を解放しない (#80)。"""
    seen = topas_like_driver([
        (30.0, {"PbSO4_scale_h0": 1.9e-4, "Minor_scale_h0": 0.1e-4}, ()),
        (20.0, {}, ()),
    ])
    ledger = Ledger()
    result = eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(
            RefinementStage(label="S0", flags={"scale": True}),
            RefinementStage(label="S1", flags={"cell": True}),
        ),
        auto_freeze_minor_cells=0.2,
        ledger=ledger,
    )
    cell_stage = seen[1]
    assert "a PbSO4_a 8.48\n" in cell_stage
    assert "a !Minor_a 8.48\n" in cell_stage, "分率 5% の相の格子を解放した"
    assert "auto_frozen_cells=Minor" in result.stage_results[1].note
    entries = [e.payload for e in ledger.entries if e.kind == "m12_topas_stage"]
    assert entries[1]["auto_frozen_cells"] == ["Minor"]
    assert entries[0]["auto_frozen_cells"] == []


def test_seeded_fractions_drive_the_freeze_before_any_scale_stage(topas_like_driver):
    """scale 段より前の格子段は**種の分率**で判定する (GSAS は HAP Scale の種で判定する)。"""
    seen = topas_like_driver([(30.0, {}, ())])
    eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(RefinementStage(label="S0", flags={"cell": True}),),
        initial_fractions={"PbSO4": 0.9, "Minor": 0.1},
        auto_freeze_minor_cells=0.2,
    )
    assert "a PbSO4_a 8.48\n" in seen[0]
    assert "a !Minor_a 8.48\n" in seen[0]


def test_no_threshold_releases_every_cell(topas_like_driver):
    """閾値 None (既定) は従来動作: 分率を見ずに全相の格子を解放する (非回帰)。"""
    seen = topas_like_driver([
        (30.0, {"PbSO4_scale_h0": 1.9e-4, "Minor_scale_h0": 0.1e-4}, ()),
        (20.0, {}, ()),
    ])
    eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(
            RefinementStage(label="S0", flags={"scale": True}),
            RefinementStage(label="S1", flags={"cell": True}),
        ),
    )
    assert "a Minor_a 8.48\n" in seen[1]


def test_manual_freeze_is_not_reported_as_automatic(topas_like_driver):
    """``refine_cell=False`` の相は手動凍結 — 自動凍結として記録しない (GSAS と同じ)。"""
    seen = topas_like_driver([
        (30.0, {"PbSO4_scale_h0": 1.9e-4, "Minor_scale_h0": 0.1e-4}, ()),
        (20.0, {}, ()),
    ])
    phases = [_phase(), replace(_phase(), phase_name="Minor", refine_cell=False)]
    result = eng.run_topas_rietveld(
        [_histogram()], phases,
        recipe=(
            RefinementStage(label="S0", flags={"scale": True}),
            RefinementStage(label="S1", flags={"cell": True}),
        ),
        auto_freeze_minor_cells=0.2,
    )
    assert "a !Minor_a 8.48\n" in seen[1]
    assert "auto_frozen_cells" not in result.stage_results[1].note


def test_single_phase_is_never_frozen(topas_like_driver):
    """単相の分率は 1.0 — どんな閾値でも凍結しない。"""
    seen = topas_like_driver([(30.0, {}, ())])
    eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(RefinementStage(label="S0", flags={"cell": True}),),
        auto_freeze_minor_cells=0.99,
    )
    assert "a PbSO4_a 8.48\n" in seen[0]


def test_freeze_skips_the_release_but_keeps_an_earlier_one(topas_like_driver):
    """自動凍結は**その段で解放しない**だけ — 前の段で解放済みの格子は落とさない。

    GSAS の格子段は解放を足すだけで、閾値未満の相は ``Cell: True`` を立てないだけである。
    """
    seen = topas_like_driver([
        (30.0, {}, ()),
        (25.0, {"PbSO4_scale_h0": 1.9e-4, "Minor_scale_h0": 0.1e-4}, ()),
        (20.0, {}, ()),
    ])
    eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(
            RefinementStage(label="S0", flags={"cell": True}),
            RefinementStage(label="S1", flags={"scale": True}),
            RefinementStage(label="S2", flags={"cell": True}),
        ),
        auto_freeze_minor_cells=0.2,
    )
    assert "a Minor_a 8.48\n" in seen[0], "等分 (0.5) の段で凍結した"
    assert "a Minor_a 8.48\n" in seen[2], "前の段で解放した格子を落とした"


def test_absorber_layers_are_refused_before_any_refinement(stub_driver):
    """吸収層 (電解液・窓材) は TOPAS 未実装 — 黙って捨てずに精密化の前に止める。

    捨てると高角の強度が補正されないまま完走し、Rwp にも note にも現れない。
    """
    from tsumugin.autorietveld.absorption import AbsorberLayer
    from tsumugin.errors import TopasInputError

    calls = stub_driver([30.0])
    hist = replace(_histogram(), absorber_layers=(AbsorberLayer(thickness_cm=0.2, mu_cm=0.4),))
    with pytest.raises(TopasInputError, match="absorber_layers"):
        eng.run_topas_rietveld([hist], [_phase()], recipe=_stages(("S0", 30.0)))
    assert calls == []


@pytest.mark.parametrize("changes", [
    {"absorption": 0.7},
    {"profile_bounds": {"U": (0.0, None)}},
    {"bank": 2},
], ids=lambda c: next(iter(c)))
def test_histogram_fields_topas_ignored_are_refused_before_any_refinement(stub_driver, changes):
    """吸収の初期値・実測の装置分解能・装置パラメータの拘束・TOF のバンクは TOPAS が読まない。

    以前は黙って捨てて完走していた: 装置分解能を固定したつもりで U,V,W が解放される・
    2 番目のバンクを頼んで先頭のバンクを解く、が Rwp にも note にも現れない。
    **2 本目のヒストグラムだけ**に指定しても止まること (先頭だけ検めない)。
    """
    from tsumugin.errors import TopasInputError

    calls = stub_driver([30.0])
    hists = [_histogram(), replace(_histogram(), **changes)]
    with pytest.raises(TopasInputError, match=next(iter(changes))):
        eng.run_topas_rietveld(hists, [_phase()], recipe=_stages(("S0", 30.0)))
    assert calls == []



def test_non_numeric_fractions_are_ignored_not_raised(topas_like_driver):
    """JSON 往復の null・文字列は種にできない値として扱う (例外で精密化を止めない)。"""
    seen = topas_like_driver([(30.0, {}, ())])
    eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(RefinementStage(label="S0", flags={"scale": True}),),
        initial_fractions={"PbSO4": None, "Minor": "x"},  # type: ignore[dict-item]
    )
    assert _scales(seen[0]) == {"PbSO4_scale_h0": 1e-4, "Minor_scale_h0": 1e-4}


def test_boolean_freeze_threshold_is_refused_before_any_refinement(stub_driver):
    calls = stub_driver([30.0])
    with pytest.raises(TypeError, match="auto_freeze_minor_cells"):
        eng.run_topas_rietveld(
            [_histogram()], _two_phases(), recipe=_stages(("S0", 30.0)),
            auto_freeze_minor_cells=True,
        )
    assert calls == []


# ---------------- 系列で固定する量 (#249 受け入れ条件 3) ----------------


def _po_fixed():
    from tsumugin.autorietveld.model import FixedPreferredOrientation

    return FixedPreferredOrientation(order=4, coefficients={"y20": -0.066, "y40": 0.012})


def _fixed_stages():
    """固定した量を解放しうる段を全部並べる (固定が段で外れないことを見る)。"""
    return (
        RefinementStage(label="S0", flags={"scale": True}),
        RefinementStage(label="S1", flags={"displacement": True}),
        RefinementStage(label="S2", flags={"preferred_orientation": 4}),
        RefinementStage(label="S3", flags={"size_strain": True}),
        RefinementStage(label="S4", flags={"cell": True, "freeze_others": ["cell"]}),
    )


def test_background_peaks_are_fixed_pseudo_voigts_in_every_stage(topas_like_driver):
    """背景ピークは**観測空間の固定擬 Voigt** — 精密化変数を増やさず、全段に同じ行で入る。

    ``PV(area, xo, fwhm, g)`` の ``g`` はガウス成分 (= 1 − lorentzian_fraction)。
    """
    from tsumugin.autorietveld.model import BackgroundPeak

    seen = topas_like_driver([(30.0, {}, ())] * 5)
    hist = replace(_histogram(), background_peaks=(
        BackgroundPeak(position=25.5, fwhm=0.08, area=120.0, lorentzian_fraction=0.25),
        BackgroundPeak(position=33.0, fwhm=0.1, area=40.0),
    ))
    eng.run_topas_rietveld([hist], [_phase()], recipe=_fixed_stages())
    for inp in seen:
        assert "PV(120.0, 25.5, 0.08, 0.75)" in inp
        assert "PV(40.0, 33.0, 0.1, 0.5)" in inp


@pytest.mark.parametrize("changes", [
    {"background_peaks": "peak"},
    {"fixed_zero_deg": 0.01},
], ids=lambda c: next(iter(c)))
def test_series_fixed_histogram_values_are_refused_on_tof(stub_driver, tmp_path, changes):
    """背景ピーク・固定ゼロ点は 2θ (CW) の量 — TOF に黙って当てない。"""
    from tsumugin.autorietveld.model import BackgroundPeak
    from tsumugin.errors import TopasInputError

    if changes.get("background_peaks") == "peak":
        changes = {"background_peaks": (BackgroundPeak(position=1000.0, fwhm=5.0, area=1.0),)}
    data = tmp_path / "d.fxye"
    data.write_text("t\nBANK 1 3 3 SLOG 1000.0 3000.0 0.001 0 FXYE\n"
                    "1000.0 10.0 1.0\n2000.0 11.0 1.0\n3000.0 12.0 1.0\n", encoding="utf-8")
    inst = tmp_path / "i.instprm"
    inst.write_text("Type:PNT\ndifC:5000.0\ndifA:0.0\nZero:0.0\n", encoding="utf-8")
    hist = HistogramSpec(data_path=str(data), instrument_path=str(inst),
                         radiation=Radiation.NEUTRON_TOF, geometry=Geometry.DEBYE_SCHERRER,
                         data_format="FXYE", **changes)
    calls = stub_driver([30.0])
    with pytest.raises(TopasInputError, match=next(iter(changes))):
        eng.run_topas_rietveld([hist], [_phase()], recipe=_stages(("S0", 30.0)))
    assert calls == []


def test_fixed_zero_is_written_as_a_constant_that_no_stage_releases(topas_like_driver):
    """固定ゼロ点は ``th2_offset`` の定数 — ``displacement`` 段も解放しない (宣言そのものが無い)。"""
    seen = topas_like_driver([(30.0, {}, ())] * 5)
    hist = replace(_histogram(), fixed_zero_deg=-0.0123)
    eng.run_topas_rietveld([hist], [_phase()], recipe=_fixed_stages())
    for inp in seen:
        assert "th2_offset = -0.0123;" in inp
        assert "ze0" not in inp, "ゼロ点の prm が残っている (段で解放されうる)"


def test_without_a_fixed_zero_the_displacement_stage_still_releases_it(topas_like_driver):
    """非回帰: 固定しなければ従来どおり ``displacement`` 段がゼロ点を解放する。"""
    seen = topas_like_driver([(30.0, {}, ())] * 5)
    eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_fixed_stages())
    assert "prm !ze0" in seen[0] and "prm ze0" in seen[1]


def test_fixed_preferred_orientation_is_frozen_in_every_stage(topas_like_driver):
    """固定した選択配向は全段で係数が ``!`` 付き — ``preferred_orientation`` 段も解放しない。"""
    seen = topas_like_driver([(30.0, {}, ())] * 5)
    phase = replace(_phase(), fixed_preferred_orientation=_po_fixed())
    eng.run_topas_rietveld([_histogram()], [phase], recipe=_fixed_stages())
    expected = ("PO_Spherical_Harmonics(po_PbSO4_h0, 4 load sh_Cij_prm { y00 !po_PbSO4_h0_c00 1 "
                "y20 !po_PbSO4_h0_c20 -0.066 y40 !po_PbSO4_h0_c40 0.012 } )")
    for inp in seen:
        assert expected in inp
        assert inp.count("PO_Spherical_Harmonics") == 1


def test_preferred_orientation_stage_still_releases_unfixed_phases(topas_like_driver):
    """固定は相ごと — 固定しない相は ``preferred_orientation`` 段で従来どおり解放される。"""
    seen = topas_like_driver([(30.0, {}, ())] * 5)
    phases = _two_phases()
    phases = [replace(phases[0], fixed_preferred_orientation=_po_fixed()), phases[1]]
    eng.run_topas_rietveld([_histogram()], phases, recipe=_fixed_stages())
    assert "PO_Spherical_Harmonics(po_Minor_h0, 4)" in seen[2]
    assert "y20 !po_PbSO4_h0_c20 -0.066" in seen[2]


def test_fixed_size_stays_fixed_while_size_strain_releases_only_the_strain(topas_like_driver):
    """size を固定すると ``size_strain`` 段は microstrain だけを解放する (縮退の切り分け)。"""
    seen = topas_like_driver([(30.0, {}, ())] * 3 + [(20.0, {"strl_PbSO4_h0": 0.05}, ())]
                             + [(19.0, {}, ())])
    phase = replace(_phase(), fixed_crystallite_size_nm=85.0)
    eng.run_topas_rietveld([_histogram()], [phase], recipe=_fixed_stages())
    for inp in seen:
        assert "CS_L(!csl_PbSO4_h0, 85.0)" in inp
    assert "Strain_L(strl_PbSO4_h0, " in seen[3], "size_strain 段で microstrain が解放されない"


def test_series_fixed_values_are_reported_for_the_next_series(topas_like_driver):
    """代表フレームで決めた値を系列へ渡せるよう、結果がゼロ点・選択配向・サイズを返す。

    ゼロ点は ``hist_profile[i]["Zero"]``、選択配向は ``preferred_orientation[相]["h<i>"]``
    (`FixedPreferredOrientation` の形そのもの)、サイズは ``crystallite_size_nm[相]["h<i>"]``。
    """
    from tsumugin.autorietveld.model import FixedPreferredOrientation

    topas_like_driver([
        (30.0, {}, ()),
        (25.0, {"ze0": -0.0207}, ()),
        (24.0, {}, ()),
        (20.0, {"csl_PbSO4_h0": 152.5, "strl_PbSO4_h0": 0.04}, ()),
        (19.0, {}, ()),
    ])
    phase = replace(_phase(), fixed_preferred_orientation=_po_fixed())
    result = eng.run_topas_rietveld([_histogram()], [phase], recipe=_fixed_stages())
    assert result.hist_profile[0]["Zero"] == pytest.approx(-0.0207)
    assert result.crystallite_size_nm["PbSO4"]["h0"] == pytest.approx(152.5)
    po = result.preferred_orientation["PbSO4"]["h0"]
    assert FixedPreferredOrientation.from_dict(po) == _po_fixed(), "そのまま渡せる形でない"


def test_a_fixed_zero_is_reported_as_the_fixed_value(topas_like_driver):
    topas_like_driver([(30.0, {}, ())])
    hist = replace(_histogram(), fixed_zero_deg=0.031)
    result = eng.run_topas_rietveld([hist], [_phase()], recipe=_stages(("S0", 30.0)))
    assert result.hist_profile[0]["Zero"] == pytest.approx(0.031)


@pytest.mark.topas
@_real_data
def test_real_representative_values_can_be_fixed_for_a_series(tmp_path):
    """実 tc.exe: 代表フレームで決めたゼロ点・選択配向・サイズを**そのまま**固定値として渡せる。

    1 回目 (代表) は displacement / preferred_orientation / size_strain を解放して値を取る。2 回目は
    その値で固定 + 背景ピークを 1 本置く。tc.exe が固定の行 (係数展開形の選択配向・``!`` 名の CS_L・
    定数の th2_offset・PV) を受理し、固定した値が動かずに報告され、Rwp が代表と同等圏に留まること。
    """
    from tsumugin.autorietveld.model import BackgroundPeak, FixedPreferredOrientation

    hist = HistogramSpec(
        data_path=str(_PBSO4_XRA), instrument_path=str(_PBSO4_PRM),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
    )
    phase = PhaseSpec(structure_path=str(_PBSO4_CIF), phase_name="PbSO4")
    from tsumugin.topas.recipe import build_topas_recipe

    stages = (
        *build_topas_recipe([hist], [phase]),
        RefinementStage(label="po", flags={"preferred_orientation": 4}),
        RefinementStage(label="ss", flags={"size_strain": True}),
    )
    first = eng.run_topas_rietveld([hist], [phase], recipe=stages, save_gpx=False)
    assert math.isfinite(first.final_rwp)
    zero = first.hist_profile[0]["Zero"]
    po = first.preferred_orientation["PbSO4"]["h0"]
    size = first.crystallite_size_nm["PbSO4"]["h0"]
    assert po["coefficients"], "選択配向の係数が報告されていない"

    fixed_po = FixedPreferredOrientation.from_dict(po)
    second = eng.run_topas_rietveld(
        [replace(hist, fixed_zero_deg=zero,
                 background_peaks=(BackgroundPeak(position=12.0, fwhm=0.1, area=1.0),))],
        [replace(phase, fixed_preferred_orientation=fixed_po, fixed_crystallite_size_nm=size)],
        recipe=stages, save_gpx=False,
    )
    assert math.isfinite(second.final_rwp)
    assert second.hist_profile[0]["Zero"] == pytest.approx(zero)
    assert FixedPreferredOrientation.from_dict(
        second.preferred_orientation["PbSO4"]["h0"]) == fixed_po
    assert second.crystallite_size_nm["PbSO4"]["h0"] == pytest.approx(size)
    assert second.final_rwp < first.final_rwp * 1.1, (first.final_rwp, second.final_rwp)


def test_fixed_size_is_not_put_on_tof_histograms():
    """``CS_L`` は角度分散のモデル — TOF に張ると実 tc.exe が Negative FWHM で落ちる (size_strain と同じ)。"""
    from tsumugin.topas.flags import seed_fixed_values
    from tsumugin.topas.inp import TopasHistogram, TopasPhase

    phase = TopasPhase(phase_name="P", space_group="Pnma", cell={}, fixed_crystallite_size_nm=80.0)
    cw, tof = TopasHistogram(data_path="a.xye"), TopasHistogram(data_path="b.xye", is_tof=True)
    seeded = seed_fixed_values([cw, tof], [phase])
    assert seeded[0].phase_terms["P"].size_lorentzian.value == 80.0
    assert "P" not in seeded[1].phase_terms or seeded[1].phase_terms["P"].size_lorentzian is None


# ---------------- FR-318 電気化学制約 (#249 第 3 段の TOPAS 版) ----------------


def _site_line(inp: str, label: str) -> str:
    return next(line for line in inp.splitlines() if line.strip().startswith(f"site {label} "))


def test_initial_occupancies_seed_the_value_and_stay_fixed(topas_like_driver):
    """fix モードの占有率シーダー: 値だけ差し替え、占有率段の対象でない原子は固定のまま (GSAS と同じ)。"""
    seen = topas_like_driver([(30.0, {}, ())] * 2)
    eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(RefinementStage(label="S0", flags={"scale": True}),
                RefinementStage(label="S1", flags={"occupancy": True})),
        initial_occupancies={"PbSO4": {"Pb": 0.75, "Nope": 0.5}},  # 未知ラベルは無視 (GSAS と同じ)
    )
    for inp in seen:
        line = _site_line(inp, "Pb")
        assert " occ Pb !" in line and " 0.75 " in line, line
        assert " 1.0 " in _site_line(inp, "S"), "種を渡していない原子まで変わった"


@pytest.mark.parametrize("value", [1.2, -0.1])
def test_initial_occupancies_out_of_range_are_refused_before_refinement(stub_driver, value):
    from tsumugin.errors import TopasInputError

    calls = stub_driver([30.0])
    with pytest.raises(TopasInputError, match="Pb"):
        eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_stages(("S0", 30.0)),
                               initial_occupancies={"PbSO4": {"Pb": value}})
    assert calls == []


def test_initial_occupancy_of_a_constrained_site_is_refused(stub_driver):
    """混合占有の組 (x と 1−x) の片方だけを種にすると組の拘束と食い違う — 黙って書かず止める。"""
    from tsumugin.errors import TopasInputError

    calls = stub_driver([30.0])
    phase = replace(_phase(), mixed_occupancy_groups=(("Pb", "S"),))
    with pytest.raises(TopasInputError, match="Pb"):
        eng.run_topas_rietveld([_histogram()], [phase], recipe=_stages(("S0", 30.0)),
                               initial_occupancies={"PbSO4": {"Pb": 0.6}})
    assert calls == []


def test_content_constraint_ties_the_last_scale_through_cell_counts(topas_like_driver):
    """lock_fractions: ``Σ cᵢ·(単位胞の数)ᵢ = 0``。TOPAS の単位胞の数は **scale × 胞体積** に比例する。

    GSAS の HAP Scale は単位胞の数そのものに比例するので係数をそのまま Scale に掛けるが、TOPAS で
    同じ係数を scale に掛けると、胞体積の違う相どうしで別の拘束になる。体積は MVW の名前付き
    ``cell_volume`` を参照するので、格子が動いても拘束は崩れない。最後の相の scale が式になり、
    どの段でも解放されない。
    """
    seen = topas_like_driver([(30.0, {}, ())] * 2)
    eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(RefinementStage(label="S0", flags={"scale": True}),
                RefinementStage(label="S1", flags={"cell": True})),
        content_constraint={"PbSO4": 2.0, "Minor": -1.0},
    )
    for inp in seen:
        assert "MVW(0, vol_PbSO4_h0 0, mvw_wt_PbSO4_h0 0)" in inp
        assert "MVW(0, vol_Minor_h0 0, mvw_wt_Minor_h0 0)" in inp
        assert ("scale Minor_scale_h0 =-(2.0 * PbSO4_scale_h0 * vol_PbSO4_h0) "
                "/ (-1.0 * vol_Minor_h0);") in inp
    assert "scale PbSO4_scale_h0 " in seen[0], "独立な相の scale が解放されていない"


@pytest.mark.parametrize("constraint", [
    {"PbSO4": 2.0},                      # 1 相だけ
    {"PbSO4": 0.0, "Minor": 1e-15},      # 縮退 (係数が全て ~0)
    {"PbSO4": 2.0, "Minor": math.nan},   # 非有限は除く → 1 相
], ids=["one", "degenerate", "nan"])
def test_content_constraint_needs_two_informative_phases(topas_like_driver, constraint):
    """GSAS の `_apply_content_constraint` と同じ: 張れる相が 2 未満・係数が全て ~0 なら張らない。"""
    seen = topas_like_driver([(30.0, {}, ())])
    eng.run_topas_rietveld([_histogram()], _two_phases(), recipe=_stages(("S0", 30.0)),
                           content_constraint=constraint)
    assert "vol_" not in seen[0] and "_scale_h0 =" not in seen[0]


def test_chem_comp_restraints_are_refused_on_topas(stub_driver):
    """soft (ChemComp) は TOPAS 未実装 — 受け取って捨てない。"""
    from tsumugin.errors import TopasInputError

    calls = stub_driver([30.0])
    with pytest.raises(TopasInputError, match="chem_comp_restraints"):
        eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_stages(("S0", 30.0)),
                               chem_comp_restraints={"PbSO4": [{"labels": ["Pb"], "total": 2.0}]})
    assert calls == []


def test_atom_multiplicity_is_counted_from_the_symmetry_operations(topas_like_driver):
    """x_XRD = Σ occ·mult/Z の mult。TOPAS は原子行に多重度を持たないので対称操作の軌道から数える。

    合成 CIF の 4 操作では特殊位置 (y=1/4) の Pb が 2、一般位置の O1 が 4。
    """
    topas_like_driver([(30.0, {}, ())])
    result = eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_stages(("S0", 30.0)))
    assert result.atom_multiplicity["PbSO4"]["Pb"] == 2.0
    assert result.atom_multiplicity["PbSO4"]["O1"] == 4.0


def test_check_occupancy_uiso_warns_when_both_stages_are_present(topas_like_driver):
    """組成を占有率から導出する解析の事前警告 (REQ-318-005) — GSAS と同じ検査を TOPAS にも掛ける。"""
    topas_like_driver([(30.0, {}, ())] * 2)
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(RefinementStage(label="S0", flags={"occupancy": True}),
                RefinementStage(label="S1", flags={"uiso": True})),
        check_occupancy_uiso=True,
    )
    assert any("REQ-318-005" in w for w in result.validity.warnings)


@pytest.mark.topas
@_real_data
def test_real_fr318_constraints_on_topas(tmp_path):
    """実 tc.exe: FR-318 の 3 つ (多重度・fix の占有率・lock_fractions) が TOPAS で意味どおり効く。

    - 多重度: Pnma の PbSO4 は Pb/S/O1/O2 が 4c (4)、O3 が一般位置 (8)
    - fix: 種の占有率 0.9 が全段を通して動かない (占有率段の対象でない)
    - lock_fractions: 同じ構造の 2 相に ``2·n(PbSO4) − n(Minor) = 0`` (n = 単位胞の数)。同じ単位胞
      質量なので重量分率の比は単位胞の数の比 = 2 — scale × 胞体積で張れていれば格子が動いても崩れない
      (scale だけで張ると、両相の胞体積が離れた分だけずれる)
    """
    hist = HistogramSpec(
        data_path=str(_PBSO4_XRA), instrument_path=str(_PBSO4_PRM),
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="GSAS",
    )
    phase = PhaseSpec(structure_path=str(_PBSO4_CIF), phase_name="PbSO4")
    project = tmp_path / "single"
    single = eng.run_topas_rietveld([hist], [phase], initial_occupancies={"PbSO4": {"Pb": 0.9}},
                                    keep_project=str(project))
    assert single.atom_multiplicity["PbSO4"] == {"Pb": 4.0, "S": 4.0, "O1": 4.0, "O2": 4.0, "O3": 8.0}
    assert single.atom_occupancy["PbSO4"]["Pb"] == pytest.approx(0.9), "固定した占有率が返らない"
    assert single.atom_occupancy_esd["PbSO4"]["Pb"] is None
    # 全段で固定のままか (占有率段の対象でない) を各段の INP と .out で見る。
    files = sorted(project.glob("stage*.inp")) + sorted(project.glob("stage*.out"))
    assert files, "段の INP/.out が残っていない"
    for path in files:
        line = _site_line(path.read_text(encoding="utf-8"), "Pb")
        assert re.search(r" occ Pb !\S+ 0\.9(?:\s|`)", line), (path.name, line)

    pair = [phase, replace(phase, phase_name="Minor", refine_cell=True)]
    locked = eng.run_topas_rietveld([hist], pair, content_constraint={"PbSO4": 2.0, "Minor": -1.0},
                                    save_gpx=False)
    assert math.isfinite(locked.final_rwp)
    w = locked.phase_weight_fractions
    assert w["Minor"] / w["PbSO4"] == pytest.approx(2.0, rel=1e-4), w


def test_auto_freeze_fails_open_when_the_scale_is_tied_by_the_content_constraint(topas_like_driver):
    """lock_fractions で式になった scale は値を持たない — 出発値 (1e-4) で分率を測って凍結しない。

    出発値で測ると 2 相とも 0.5 になり、閾値 0.6 で**両相の格子が凍結**される (拘束とは無関係の理由で)。
    """
    seen = topas_like_driver([(30.0, {}, ())])
    result = eng.run_topas_rietveld(
        [_histogram()], _two_phases(),
        recipe=(RefinementStage(label="S0", flags={"cell": True}),),
        content_constraint={"PbSO4": 2.0, "Minor": -1.0},
        auto_freeze_minor_cells=0.6,
    )
    assert "auto_frozen_cells" not in result.stage_results[0].note
    assert "a PbSO4_a 8.48\n" in seen[0] and "a Minor_a 8.48\n" in seen[0], "格子が解放されていない"


def test_content_constraint_never_divides_by_a_zero_coefficient(topas_like_driver):
    """xᵢ = x_total の相 (cᵢ = 0) が最後に来ても、その相の scale を式にしない (0 除算になる)。"""
    seen = topas_like_driver([(30.0, {}, ())])
    eng.run_topas_rietveld([_histogram()], _two_phases(), recipe=_stages(("S0", 30.0)),
                           content_constraint={"PbSO4": 2.0, "Minor": 0.0})
    assert "scale PbSO4_scale_h0 =-(0.0 * Minor_scale_h0 * vol_Minor_h0) / (2.0 * vol_PbSO4_h0);" \
        in seen[0]


def test_unrefined_occupancies_are_reported_without_an_esd(topas_like_driver):
    """x = Σ occ·mult/Z は固定した占有率でも計算する — GSAS と同じく全原子の値を返し、esd は None。

    以前の TOPAS は精密化した占有率しか返さず、可動イオンの占有率を固定した系列 (fix モード・
    診断) では x_XRD が「占有率が無い」で算出不能になっていた。
    """
    seen = topas_like_driver([(30.0, {}, ())])
    result = eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_stages(("S0", 30.0)),
                                    initial_occupancies={"PbSO4": {"Pb": 0.75}})
    assert r'"occ_unrefined\tPbSO4\tPb\t%.8f\n"' in seen[0]
    assert result.atom_occupancy["PbSO4"]["Pb"] == pytest.approx(0.75)
    assert result.atom_occupancy_esd["PbSO4"]["Pb"] is None


def test_unrefined_uiso_is_reported_without_an_esd(topas_like_driver):
    """uiso 段の無い run でも全原子の Uiso を返し、esd は None (GSAS と同じ)。

    以前の TOPAS は解放した beq しか ``Out`` しておらず、実 PbSO4 で ``atom_uiso == {}`` だった。
    """
    seen = topas_like_driver([(30.0, {}, ())])
    result = eng.run_topas_rietveld([_histogram()], [_phase()], recipe=_stages(("S0", 30.0)))
    assert r'"beq_unrefined\tPbSO4\tPb\t%.8f\n"' in seen[0]
    assert set(result.atom_uiso["PbSO4"]) == set(result.atom_occupancy["PbSO4"]) == {"Pb", "S", "O1"}
    assert all(v is None for v in result.atom_uiso_esd["PbSO4"].values())
    beq = float(re.search(r" beq !\S+ ([0-9.]+)", _site_line(seen[0], "Pb")).group(1))
    assert result.atom_uiso["PbSO4"]["Pb"] == pytest.approx(beq / (8 * math.pi**2))


def test_refined_uiso_wins_over_the_unrefined_record(topas_like_driver):
    """uiso 段を受理したら精密化値 (esd 付き) が載り、``beq_unrefined`` は出ない。"""
    refined = {f"PbSO4_{label}_beq": 0.8 for label in ("Pb", "S", "O1")}  # 偽 tc.exe は esd も書く
    seen = topas_like_driver([(30.0, refined, ())])
    result = eng.run_topas_rietveld(
        [_histogram()], [_phase()],
        recipe=(RefinementStage(label="S0", flags={"uiso": True}),),
    )
    assert "beq_unrefined" not in seen[0]
    esds = result.atom_uiso_esd["PbSO4"]
    assert set(esds) == {"Pb", "S", "O1"}
    assert all(v is not None and v > 0.0 for v in esds.values())


@pytest.mark.parametrize("esd", [0.0, -1.0, float("nan"), None])
def test_a_scalar_esd_that_is_not_positive_is_undetermined(esd):
    """占有率・beq の esd は「正の su / None」の 2 状態 (GSAS と同じ)。0 は「厳密に決まった」と読まれる。"""
    from tsumugin.topas.parse import TopasRecords

    records = TopasRecords(keyed={"occ": {"ph/K1": (0.8, esd), "ph/K2": (0.7, 0.01)}})
    values, esds = eng._atom_scalar_maps(records, "occ")
    assert values == {"ph": {"K1": 0.8, "K2": 0.7}}
    assert esds == {"ph": {"K1": None, "K2": 0.01}}
