"""fit-then-judge P1a: GSAS 経路にしか無い `PhaseSpec` の機能を TOPAS に黙って渡さない。

`uiso_equiv_groups` (Uiso の等値の組) と `fix_polar_origin` (極性方向の原点固定) は GSAS-II
経路だけが実装している。TOPAS バックエンドに渡すと何もせずに完走する (= 指定したつもりの
拘束が無い精密化になる) ので、TOPAS エンジンが構造を読む前に拒否する
(`topas.structure.PHASE_SPEC_FIELDS` の ``refused``)。
"""

from __future__ import annotations

import pytest

from tsumugin.autorietveld.backends import resolve_backend
from tsumugin.autorietveld.model import PhaseSpec
from tsumugin.errors import InvalidPhaseSpecError


@pytest.fixture
def stub_topas(monkeypatch):
    calls = []

    def fake(histograms, phases, **kwargs):
        calls.append((histograms, phases, kwargs))
        return "ran"

    monkeypatch.setattr("tsumugin.topas.engine.run_topas_rietveld", fake)
    return calls


@pytest.mark.parametrize(
    "spec",
    [
        PhaseSpec("x.cif", "x", uiso_equiv_groups=(("O1", "O2"),)),
        PhaseSpec("x.cif", "x", fix_polar_origin=True),
    ],
)
def test_topas_refuses_gsas_only_phase_features(spec):
    """TOPAS の相の指定の分類表 (`PHASE_SPEC_FIELDS`) で ``refused`` にしてあり、TOPAS エンジンが
    構造を読む前に呼ぶ `check_phase_spec_supported` が拒否する (#229 の仕組みに載せた)。"""
    from tsumugin.topas.structure import PHASE_SPEC_FIELDS, check_phase_spec_supported

    assert PHASE_SPEC_FIELDS["uiso_equiv_groups"][0] == "refused"
    assert PHASE_SPEC_FIELDS["fix_polar_origin"][0] == "refused"
    with pytest.raises(InvalidPhaseSpecError, match="TOPAS"):
        check_phase_spec_supported(spec)


def test_topas_passes_ordinary_phases_through(stub_topas):
    engine = resolve_backend("topas")
    assert engine([], [PhaseSpec("x.cif", "x")], recipe=()) == "ran"
    assert len(stub_topas) == 1


def test_gsas_backend_is_not_wrapped():
    from tsumugin import autorietveld

    assert resolve_backend("gsasii") is autorietveld.run_auto_rietveld


def test_topas_refuses_lorentzian_key_lists_it_cannot_translate(stub_topas):
    """TOPAS のゼロ点 ze は displacement 段の担当 — ["Zero"] をローレンツ段で解放しない (#222)。

    以前は TOPAS がキー列を真偽でしか読まなかったので列そのものを拒否していた。今は
    X/Y を TCHZ の y/x へ写すので、翻訳できる列は通し、できない列だけをエンジンの前で止める。
    """
    from tsumugin.autorietveld.model import RefinementStage
    from tsumugin.topas.flags import UnsupportedStageFlagError

    engine = resolve_backend("topas")
    stage = RefinementStage("l", {"profile_lorentzian": ["Zero"]})
    with pytest.raises(UnsupportedStageFlagError, match="Zero"):
        engine([], [PhaseSpec("x.cif", "x")], recipe=(stage,))
    assert stub_topas == []
    for value in (True, ["X"], ["X", "Y"]):
        ok = RefinementStage("l", {"profile_lorentzian": value})
        assert engine([], [PhaseSpec("x.cif", "x")], recipe=(ok,)) == "ran"


def test_topas_refuses_untranslatable_flag_values_before_refining(stub_topas):
    """名前と値だけで決まる誤りはエンジンを呼ぶ前に止める (段の revert に吸わせない, #222)。"""
    from tsumugin.autorietveld.model import RefinementStage
    from tsumugin.topas.flags import UnsupportedStageFlagError

    engine = resolve_backend("topas")
    stages = (
        RefinementStage("ok", {"coords": True}),
        RefinementStage("bad", {"coords": "heavy_first"}),
    )
    with pytest.raises(UnsupportedStageFlagError, match="heavy_first"):
        engine([], [PhaseSpec("x.cif", "x")], recipe=stages)
    assert stub_topas == []
