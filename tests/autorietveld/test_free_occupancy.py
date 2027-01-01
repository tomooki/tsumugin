"""free_occupancy_labels (単独占有率解放) の決定論テスト。

Ow のような共有でない部分占有サイトの占有率を、和=1 制約なしで解放する経路を検証する。
"""

from __future__ import annotations

from tsumugin.autorietveld.engine import _update_atom_flags
from tsumugin.autorietveld.model import (
    Geometry,
    HistogramSpec,
    PhaseSpec,
    Radiation,
)
from tsumugin.autorietveld.recipe import build_recipe


def test_update_atom_flags_frees_mixed_and_free_occ():
    info = {
        "labels": ["Na1", "O3", "Ow", "Cu"],
        "coord_atoms": ["Na1", "O3", "Ow"],
        "mixed": {"Na1", "O3"},
        "free_occ": {"Ow"},
    }
    flags: dict[str, str] = {}
    _update_atom_flags(flags, info, {"occupancy": True})
    # 混合占有 (Na1/O3) と単独解放 (Ow) の双方に F、非対象 Cu には付かない。
    assert "F" in flags.get("Na1", "")
    assert "F" in flags.get("O3", "")
    assert "F" in flags.get("Ow", "")
    assert "F" not in flags.get("Cu", "")


def test_phasespec_roundtrip_free_occupancy():
    p = PhaseSpec(
        structure_path="m6.cif",
        phase_name="NaCuHCF",
        mixed_occupancy_groups=(("Na1", "O3"),),
        free_occupancy_labels=("Ow",),
    )
    p2 = PhaseSpec.from_dict(p.to_dict())
    assert p2.free_occupancy_labels == ("Ow",)
    assert p2.mixed_occupancy_groups == (("Na1", "O3"),)


class _FakePhase:
    def __init__(self, pid, labels):
        self.id = pid
        # AtomPtrs=[cx,ct,cs,cia]; ct=1 → label は row[ct-1]=row[0]。
        self.data = {
            "Atoms": [[lab] for lab in labels],
            "General": {"AtomPtrs": [1, 1, 2, 3]},
        }


class _FakeGpx:
    def __init__(self):
        self.eqn = []
        self.equiv = []
        self.bounds = {"parmMin": {}, "parmMax": {}}

    def add_EqnConstr(self, total, vars_, weights):
        self.eqn.append((total, tuple(vars_)))

    def add_EquivConstr(self, vars_):
        self.equiv.append(tuple(vars_))

    def set_Controls(self, control, value, variable=None):
        self.bounds[control][variable] = value


def test_setup_constraints_bounds_and_sum_constraints():
    from tsumugin.autorietveld.engine import _setup_constraints

    ph = _FakePhase(0, ["Cu", "Na1", "O3", "Ow"])  # Afrac idx: Na1=1,O3=2,Ow=3
    spec = PhaseSpec(
        "m.cif", "NaCuHCF",
        mixed_occupancy_groups=(("Na1", "O3"),),
        free_occupancy_labels=("Ow",),
    )
    gpx = _FakeGpx()
    _setup_constraints(gpx, [ph], [], [spec])
    # 共有サイトに 占有率和=1 + Uiso 等価 + 座標 (dAx/dAy/dAz) 等価。
    assert (1.0, ("0::Afrac:1", "0::Afrac:2")) in gpx.eqn
    assert ("0::AUiso:1", "0::AUiso:2") in gpx.equiv
    for coord in ("dAx", "dAy", "dAz"):
        assert (f"0::{coord}:1", f"0::{coord}:2") in gpx.equiv
    # 混合占有 (Na1,O3) と単独解放 (Ow) の Afrac に [0,1] 拘束。
    for v in ("0::Afrac:1", "0::Afrac:2", "0::Afrac:3"):
        assert gpx.bounds["parmMin"][v] == 0.0
        assert gpx.bounds["parmMax"][v] == 1.0
    # 非占有原子 (Cu, Afrac:0) には拘束を張らない。
    assert "0::Afrac:0" not in gpx.bounds["parmMin"]


def test_update_atom_flags_uiso_restricted_to_free_uiso_labels():
    info = {
        "labels": ["Cu", "C1", "N1", "O2A"],
        "coord_atoms": [], "mixed": set(), "free_occ": set(), "equiv_occ": set(),
        "uiso_labels": ["Cu"],  # Cu のみ Uiso 解放
    }
    flags: dict[str, str] = {}
    _update_atom_flags(flags, info, {"uiso": True})
    assert "U" in flags.get("Cu", "")
    for lab in ("C1", "N1", "O2A"):
        assert "U" not in flags.get(lab, "")  # 軽元素/ゴーストは固定


def test_update_atom_flags_uiso_all_when_unrestricted():
    # 未指定は `None` で表す。`[]` は「明示的に凍結」であって未指定ではない (#189。
    # `[]` 側の挙動は tests/autorietveld/test_frozen_uiso.py が固定する)。
    info = {
        "labels": ["Cu", "C1"], "coord_atoms": [], "mixed": set(),
        "free_occ": set(), "equiv_occ": set(), "uiso_labels": None,
    }
    flags: dict[str, str] = {}
    _update_atom_flags(flags, info, {"uiso": True})
    assert "U" in flags.get("Cu", "") and "U" in flags.get("C1", "")  # 未指定なら全原子


def test_update_atom_flags_frees_equiv_occ_group():
    # 等値グループ (Fe=C=N) の全原子が occupancy 段階で解放される (mixed/free_occ でなくても)。
    info = {
        "labels": ["Fe", "C1", "N1", "Cu"],
        "coord_atoms": [],
        "mixed": set(),
        "free_occ": set(),
        "equiv_occ": {"Fe", "C1", "N1"},
    }
    flags: dict[str, str] = {}
    _update_atom_flags(flags, info, {"occupancy": True})
    for lab in ("Fe", "C1", "N1"):
        assert "F" in flags.get(lab, "")
    assert "F" not in flags.get("Cu", "")  # 非対象は解放しない


def test_setup_constraints_occupancy_sum_groups():
    from tsumugin.autorietveld.engine import _setup_constraints

    # H/D 混合: O1 位置に D/H 共配置, D+H=O1。
    ph = _FakePhase(0, ["O1", "DO11", "HO11"])  # O1=0, DO11=1, HO11=2
    spec = PhaseSpec("m.cif", "NaCuHCF", occupancy_sum_groups=(("O1", "DO11", "HO11"),))
    gpx = _FakeGpx()
    _setup_constraints(gpx, [ph], [], [spec])
    # Σ子 − 親 = 0: [DO11, HO11, O1] 係数 [1,1,-1] 総和 0。
    assert (0.0, ("0::Afrac:1", "0::Afrac:2", "0::Afrac:0")) in gpx.eqn


def test_setup_constraints_position_equiv_groups():
    from tsumugin.autorietveld.engine import _setup_constraints

    ph = _FakePhase(0, ["DO1", "HO1"])  # 共位置 D/H 対
    spec = PhaseSpec("m.cif", "NaCuHCF", position_equiv_groups=(("DO1", "HO1"),))
    gpx = _FakeGpx()
    _setup_constraints(gpx, [ph], [], [spec])
    for coord in ("dAx", "dAy", "dAz"):
        assert (f"0::{coord}:0", f"0::{coord}:1") in gpx.equiv


def test_setup_constraints_occupancy_equiv_groups():
    from tsumugin.autorietveld.engine import _setup_constraints

    ph = _FakePhase(0, ["Ow", "DOw1", "DOw2"])  # Afrac idx: Ow=0, DOw1=1, DOw2=2
    spec = PhaseSpec(
        "m.cif", "NaCuHCF",
        free_occupancy_labels=("Ow",),
        occupancy_equiv_groups=(("Ow", "DOw1", "DOw2"),),
    )
    gpx = _FakeGpx()
    _setup_constraints(gpx, [ph], [], [spec])
    # D 占有率を親 O に等値 (add_EquivConstr で 1 変数化)。
    assert ("0::Afrac:0", "0::Afrac:1", "0::Afrac:2") in gpx.equiv


def test_tof_profile_stage_refines_only_tof_histograms():
    from tsumugin.autorietveld.engine import _apply_stage, _tof_profile_keys
    from tsumugin.autorietveld.model import RefinementStage

    class _FakeHist:
        def __init__(self):
            self.refined = []

        def set_refinements(self, d):
            self.refined.append(d)

    xray_h, tof_h = _FakeHist(), _FakeHist()
    rads = [Radiation.XRAY_SYNCHROTRON, Radiation.NEUTRON_TOF]
    stage = RefinementStage("tofprof", {"tof_profile": True})
    _apply_stage(None, [xray_h, tof_h], [], [], [], rads, stage)
    # TOF ヒストグラムのみ profile 較正キーを解放。
    assert tof_h.refined == [{"Instrument Parameters": _tof_profile_keys()}]
    assert xray_h.refined == []
    assert _tof_profile_keys() == ["sig-1", "sig-2"]


def test_background_per_histogram_coeffs():
    from tsumugin.autorietveld.engine import _apply_stage
    from tsumugin.autorietveld.model import RefinementStage

    class _FakeHist:
        def __init__(self):
            self.refined = []

        def set_refinements(self, d):
            self.refined.append(d)

    xrd_h, nd_h = _FakeHist(), _FakeHist()
    # XRD(0)=30項, ND(1)=12項 (by_index)。
    stage = RefinementStage("bg", {"background": {"coeffs": 30, "by_index": {1: 12}}})
    _apply_stage(None, [xrd_h, nd_h], [], [], [], [], stage)
    assert xrd_h.refined == [{"Background": {"no. coeffs": 30, "refine": True}}]
    assert nd_h.refined == [{"Background": {"no. coeffs": 12, "refine": True}}]


def test_tof_profile_accepts_custom_key_list():
    from tsumugin.autorietveld.engine import _apply_stage
    from tsumugin.autorietveld.model import RefinementStage

    class _FakeHist:
        def __init__(self):
            self.refined = []

        def set_refinements(self, d):
            self.refined.append(d)

    tof_h = _FakeHist()
    stage = RefinementStage("tp3", {"tof_profile": ["sig-0", "sig-1", "sig-2"]})
    _apply_stage(None, [tof_h], [], [], [], [Radiation.NEUTRON_TOF], stage)
    assert tof_h.refined == [{"Instrument Parameters": ["sig-0", "sig-1", "sig-2"]}]


def test_preferred_orientation_stage_sets_and_refines():
    from tsumugin.autorietveld.engine import _apply_stage
    from tsumugin.autorietveld.model import RefinementStage

    class _FakePhase:
        name = "P"

        def __init__(self):
            self.po_order = None
            self.hap = []
            self.data = {"Histograms": {"h": {"Pref.Ori.": ["SH", 1.0, False, [0, 0, 1], 4, {"C(4,1)": 0.0}]}}}

        def HAPvalue(self, param, value):
            self.po_order = (param, value)

        def set_HAP_refinements(self, refs, histograms=None):
            self.hap.append(refs)

    ph = _FakePhase()
    # 既定 (True) は SH order 4。
    _apply_stage(None, [], [ph], [], [], [], RefinementStage("po", {"preferred_orientation": True}))
    assert ph.po_order == ("PO", 4)  # GSAS の引数名 (#188)
    assert {"Pref.Ori.": True} in ph.hap
    # 明示次数 (6) も反映。
    ph2 = _FakePhase()
    _apply_stage(None, [], [ph2], [], [], [], RefinementStage("po6", {"preferred_orientation": 6}))
    assert ph2.po_order == ("PO", 6)


class _PoPhase:
    """`HAPvalue` の約束 (``PO`` だけを受け、次数に応じた係数を並べる) だけを写した相。"""

    def __init__(self, name: str, harmonics: dict):
        self.name = name
        self.harmonics = harmonics  # 次数 → 係数名
        self.released = False
        self.data = {"Histograms": {"h": {"Pref.Ori.": ["MD", 1.0, False, [0, 0, 1], 0, {}]}}}

    def HAPvalue(self, param, value):
        if param != "PO":
            raise TypeError("can only concatenate tuple (not \"list\") to tuple")
        if value != 1:
            self.data["Histograms"]["h"]["Pref.Ori."][5] = dict.fromkeys(self.harmonics[value], 0.0)

    def set_HAP_refinements(self, refs, histograms=None):
        self.released = True


def _apply_po(phases, flags):
    from tsumugin.autorietveld.engine import _apply_stage
    from tsumugin.autorietveld.model import RefinementStage

    _apply_stage(None, [], phases, [], [], [], RefinementStage("po", flags))


def test_a_refused_orientation_model_is_not_swallowed():
    """モデルを設定できなかったのに March–Dollase のまま解放しない (#188)。"""
    import pytest

    class _Refusing(_PoPhase):
        def HAPvalue(self, param, value):
            raise RuntimeError("refused")

    ph = _Refusing("A", {})
    with pytest.raises(RuntimeError, match="refused"):
        _apply_po([ph], {"preferred_orientation": 4})
    assert not ph.released


def test_a_phase_without_harmonics_at_that_order_is_named():
    """立方晶 + 正方晶に 2 次: 立方晶には係数が無い。どの相が原因かを名指し、絞れば通る。"""
    import pytest

    def phases():
        return [_PoPhase("cubic", {2: []}), _PoPhase("tetra", {2: ["C(2,0)"]})]

    with pytest.raises(ValueError, match="cubic.*preferred_orientation_phases"):
        _apply_po(phases(), {"preferred_orientation": 2})
    cubic, tetra = phases()
    _apply_po([cubic, tetra], {"preferred_orientation": 2, "preferred_orientation_phases": ["tetra"]})
    assert tetra.released and not cubic.released


def test_march_dollase_needs_no_harmonics():
    ph = _PoPhase("A", {})
    _apply_po([ph], {"preferred_orientation": 1})
    assert ph.released


def test_unreadable_orientation_values_are_refused_before_gsas():
    import pytest

    from tsumugin.autorietveld.engine import run_auto_rietveld
    from tsumugin.autorietveld.model import Geometry, HistogramSpec, PhaseSpec, RefinementStage
    from tsumugin.errors import InvalidPhaseSpecError

    h = HistogramSpec(data_path="d.xye", instrument_path="i.instprm",
                      radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO)
    p = PhaseSpec(structure_path="a.cif", phase_name="A")
    for bad in (0, 3, -2, 4.0, "4", None):
        with pytest.raises(InvalidPhaseSpecError, match="preferred_orientation"):
            run_auto_rietveld([h], [p], recipe=(RefinementStage("po", {"preferred_orientation": bad}),))


def test_equiv_groups_from_sites_groups_by_parent():
    from tsumugin.autorietveld.deuterium import DeuteriumSite, equiv_groups_from_sites

    sites = (
        DeuteriumSite("DO11", "O1", (0.0, 0.0, 0.0), 0.25),
        DeuteriumSite("DO12", "O1", (0.1, 0.0, 0.0), 0.25),
        DeuteriumSite("DOw1", "Ow", (0.2, 0.0, 0.0), 0.17),
        DeuteriumSite("DOw2", "Ow", (0.3, 0.0, 0.0), 0.17),
    )
    groups = equiv_groups_from_sites(sites)
    assert groups == (("O1", "DO11", "DO12"), ("Ow", "DOw1", "DOw2"))


def test_recipe_adds_occupancy_stage_for_free_occ_only():
    # mixed_occupancy_groups は空だが free_occupancy_labels があれば occupancy 段階が入る。
    hist = HistogramSpec(
        "d.xye", "i.instprm",
        radiation=Radiation.XRAY_SYNCHROTRON, geometry=Geometry.DEBYE_SCHERRER,
        data_format="XYE",
    )
    phase = PhaseSpec("m.cif", "NaCuHCF", free_occupancy_labels=("Ow",))
    stages = build_recipe([hist], [phase])
    assert any("occupancy" in s.flags for s in stages)


def test_colocated_atoms_on_a_tied_special_position_equate_only_the_independent_axis():
    """★共位置の組が結束した特殊位置 (x,x,x) にあると、dAy/dAz は既にサイト対称で dAx の従属変数。

    それを原子間でさらに等値にすると GSAS は ``Constraint error`` で精密化を拒み、座標の段が毎回
    revert される (= 座標を一度も精密化しないフィットが完走する。合成 Fe(S,Se)2 で実測)。
    独立変数 (結束の代表軸) だけを等値にする。
    """
    from tsumugin.autorietveld.engine import _setup_constraints

    csx = {"x x x": [[1, 1, 1], [1.0, 1.0, 1.0], [1, 1, 1]], "1": [[1, 2, 3], [1.0, 1.0, 1.0], [1, 2, 3]]}

    class _Ph:
        id = 0
        data = {"Atoms": [["S1", "S", "x x x"], ["Se1", "Se", "x x x"], ["Fe2", "Fe", "1"], ["Mg2", "Mg", "1"]],
                "General": {"AtomPtrs": [3, 1, 2, 9]}}

    gpx = _FakeGpx()
    spec = PhaseSpec(structure_path="x.cif", phase_name="p", mixed_occupancy_groups=(("S1", "Se1"), ("Fe2", "Mg2")))
    _setup_constraints(gpx, [_Ph()], [], [spec], getcsxinel=csx.__getitem__)
    coords = [e for e in gpx.equiv if "::dA" in e[0]]
    assert ("0::dAx:0", "0::dAx:1") in coords
    assert not any(e[0] in ("0::dAy:0", "0::dAz:0") for e in coords), "従属軸を等値にした"
    for c in ("dAx", "dAy", "dAz"):
        assert (f"0::{c}:2", f"0::{c}:3") in coords, "一般位置は 3 軸とも等値"


def test_colocated_group_with_differing_site_symmetry_is_rejected():
    """組の原子の site symmetry が違う (= 本当は共位置でない・桁落ちで特殊位置から外れた) なら精密化の前に止める。

    3 軸の等値へ黙って戻すと、結束した側で GSAS が ``Constraint error`` を出し座標の段が毎回 revert される
    (座標を精密化しないフィットが完走する)。TOPAS (`structure_to_topas_phase`) も同じ入力を拒む。
    """
    import pytest

    from tsumugin.autorietveld.engine import _setup_constraints
    from tsumugin.errors import InvalidPhaseSpecError

    csx = {"x x x": [[1, 1, 1], [1.0, 1.0, 1.0], [1, 1, 1]], "1": [[1, 2, 3], [1.0, 1.0, 1.0], [1, 2, 3]]}

    class _Ph:
        id = 0
        data = {"Atoms": [["S1", "S", "x x x"], ["Se1", "Se", "1"]], "General": {"AtomPtrs": [3, 1, 2, 9]}}

    spec = PhaseSpec(structure_path="x.cif", phase_name="p", mixed_occupancy_groups=(("S1", "Se1"),))
    with pytest.raises(InvalidPhaseSpecError, match="site symmetry"):
        _setup_constraints(_FakeGpx(), [_Ph()], [], [spec], getcsxinel=csx.__getitem__)
