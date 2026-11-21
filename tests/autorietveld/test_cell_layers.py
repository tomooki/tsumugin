"""電池 operando セルの層補正 — 中立なデータモデル・µ の解決・numpy 参照実装 (設計 T1/T2)。

参照実装は INP 展開形 (`topas.cell_layers`) の**神託**なので、ここで Rowles & Buckley (2017) の式の
極限と独立な導出を押さえる。µ の解決は Bruker の参照 INP が固定値で持つ記録値 (Mo Kα, 緻密体) と比べる。
"""

from __future__ import annotations

import math
import re
from dataclasses import replace

import numpy as np
import pytest

from tsumugin.autorietveld.cell_layers import (
    CELL_LAYER_TERMS,
    DEFAULT_TERMS,
    CellLayer,
    CellLayerStack,
    PhaseAbsorption,
    cell_layer_warnings,
    layer_intensity_factor,
    layer_offset_deg,
    layer_profile_kernel,
    phase_absorption,
    resolve_layer_mu,
)
from tsumugin.autorietveld.model import Geometry, HistogramSpec, Radiation

pytest.importorskip("periodictable")

MO = 0.7093


def _pouch() -> CellLayerStack:
    """Bruker の CustomCells パウチ (README の層構成; Cu 箔が線源側)。"""
    return CellLayerStack(
        layers=(
            CellLayer("Cu", 0.010, phases=("Cu",)),
            CellLayer("anode", 0.046, phases=("Graphite",), packing_fraction=0.6, pore_fill="lp30"),
            CellLayer("separator", 0.020, material="pp", packing_fraction=0.5, pore_fill="lp30"),
            CellLayer("cathode", 0.139, phases=("NMC",), areal_loading_mg_cm2=40.0,
                      additives=(("carbon_black", 0.04), ("pvdf", 0.04)), pore_fill="lp30"),
            CellLayer("Al", 0.015, phases=("Al",)),
        ),
        radius_mm=280.0,
    )


# ---------------------------------------------------------------- データモデル


def test_stack_round_trips_through_json_dicts():
    stack = _pouch()
    again = CellLayerStack.from_dict(stack.to_dict())
    assert again == stack
    hist = HistogramSpec(
        data_path="d.xye", instrument_path="i.instprm", radiation=Radiation.XRAY_LAB,
        geometry=Geometry.DEBYE_SCHERRER, data_format="XYE", cell_layers=stack,
    )
    assert HistogramSpec.from_dict(hist.to_dict()) == hist


def test_null_fields_read_as_defaults():
    """往復 spec の規則: キー欠落と null は既定 (`_config_spec.spec_value`)。"""
    d = {"layers": [{"name": "Cu", "thickness_mm": 0.01, "phases": ["Cu"], "mu_cm": None,
                     "additives": None}],
         "radius_mm": 280, "terms": None, "incidence_deg": None, "refine_displacement": None}
    stack = CellLayerStack.from_dict(d)
    assert stack.terms is None and stack.incidence_deg == 90.0 and stack.refine_displacement
    assert stack.terms_for(True) == DEFAULT_TERMS
    assert stack.terms_for(False) == DEFAULT_TERMS - {"profile"}  # 反射の profile は v1 未実装
    assert HistogramSpec.from_dict({
        "data_path": "d", "instrument_path": "i", "radiation": "xray_lab",
        "geometry": "debye_scherrer", "cell_layers": None,
    }).cell_layers is None


def test_default_terms_are_all_five():
    """設計 §10-1 (案 A): 既定は 5 項すべて。"""
    assert DEFAULT_TERMS == frozenset(CELL_LAYER_TERMS) and len(DEFAULT_TERMS) == 5


def test_radius_is_required():
    """半径に既定値を置かない — 誤ると変位がそのまま格子へ流れる。"""
    with pytest.raises(KeyError, match="radius_mm"):  # 必須キーの欠落 (`spec_required` の規約)
        CellLayerStack.from_dict({"layers": [{"name": "Cu", "thickness_mm": 0.01, "phases": ["Cu"]}]})


@pytest.mark.parametrize("make, needle", [
    (lambda: CellLayer("Cu", 0.0, phases=("Cu",)), "thickness_mm"),
    (lambda: CellLayer("Cu", -0.01, phases=("Cu",)), "thickness_mm"),
    (lambda: CellLayer("C u", 0.01, phases=("Cu",)), "name"),
    (lambda: CellLayer("Cu", 0.01, phases="Cu"), "裸の文字列"),
    (lambda: CellLayer("Cu", 0.01, phases=("Cu",), mu_cm=-1.0), "mu_cm"),
    (lambda: CellLayer("Cu", 0.01, phases=("Cu",), packing_fraction=0.0), "packing_fraction"),
    (lambda: CellLayer("Cu", 0.01, phases=("Cu",), packing_fraction=1.2), "packing_fraction"),
    (lambda: CellLayer("Cu", 0.01, phases=("Cu",), areal_loading_mg_cm2=3.0, mu_cm=400.0), "2 つ以上"),
    (lambda: CellLayer("Cu", 0.01, phases=("Cu",), packing_fraction=0.5, mu_cm=400.0), "2 つ以上"),
    (lambda: CellLayer("win", 0.1, material="captonn"), "未知のプリセット"),
    (lambda: CellLayer("win", 0.1, material="kapton", pore_fill="lp3O"), "未知のプリセット"),
    (lambda: CellLayer("win", 0.1), "組成が決まりません"),
    (lambda: CellLayer("win", 0.1, mu_cm=1.0, pore_fill="lp30"), "併用"),
    (lambda: CellLayer("c", 0.1, phases=("NMC",), pore_fill="lp30"), "効きません"),
    (lambda: CellLayer("c", 0.1, phases=("NMC",), areal_loading_mg_cm2=30.0,
                       additives=(("C", 0.6), ("pvdf", 0.5))), "和が 1 以上"),
    (lambda: CellLayer("c", 0.1, phases=("NMC",), packing_fraction=0.6,
                       additives=(("C", 0.05),)), "目付量"),
    (lambda: CellLayer("c", 0.1, phases=("NMC",), material="kapton"), "相を持たない"),
], ids=lambda x: x if isinstance(x, str) else "")
def test_layer_rejects_non_physical_or_ambiguous_input(make, needle):
    with pytest.raises(ValueError, match=needle):
        make()


def test_material_with_packing_fraction_is_the_one_allowed_pair():
    layer = CellLayer("sep", 0.02, material="pp", packing_fraction=0.5)
    assert layer.mu_basis == "material"


@pytest.mark.parametrize("make, needle", [
    (lambda: CellLayerStack((CellLayer("a", 0.01, mu_cm=1.0), CellLayer("a", 0.01, mu_cm=1.0)), 280.0),
     "重複"),
    (lambda: CellLayerStack((CellLayer("a", 0.01, phases=("Al",)), CellLayer("b", 0.01, phases=("Al",))),
                            280.0), "複製"),
    (lambda: CellLayerStack((CellLayer("a", 0.01, mu_cm=1.0),), 280.0, terms=frozenset({"dispalcement"})),
     "未知の項"),
    (lambda: CellLayerStack((CellLayer("a", 0.01, mu_cm=1.0),), 280.0, terms=frozenset()), "空"),
    (lambda: CellLayerStack((CellLayer("a", 0.01, mu_cm=1.0),), 280.0, entry_displacement_mm=10.5), "±10"),
    (lambda: CellLayerStack((CellLayer("a", 0.01, mu_cm=1.0),), 280.0, incidence_deg=0.0), "incidence"),
    (lambda: CellLayerStack((), 280.0), "空"),
])
def test_stack_rejects_inconsistent_input(make, needle):
    with pytest.raises(ValueError, match=needle):
        make()


def test_layer_positions_follow_cumulative_thickness():
    """透過は下流ほど小さく (s_k = s₀ − Σt)、反射は深いほど大きく (s_k = s₀ + Σt)。"""
    stack = replace(_pouch(), entry_displacement_mm=1.0)
    assert stack.layer_displacements_mm(True) == pytest.approx((1.0, 0.99, 0.944, 0.924, 0.785))
    assert stack.layer_displacements_mm(False) == pytest.approx((1.0, 1.01, 1.056, 1.076, 1.215))


def test_with_fixed_pins_displacement_and_replaces_mu_bases():
    fixed = _pouch().with_fixed(0.8, {"cathode": 80.0, "Cu": 440.0})
    assert not fixed.refine_displacement and fixed.entry_displacement_mm == 0.8
    cathode = fixed.layers[3]
    assert cathode.mu_cm == 80.0 and cathode.mu_basis == "direct"
    assert cathode.areal_loading_mg_cm2 is None and cathode.pore_fill is None and not cathode.additives
    assert fixed.layers[2] == _pouch().layers[2]  # 渡していない層はそのまま


def test_thick_dense_electrode_is_warned_but_thin_foil_and_declared_dense_are_not():
    stack = CellLayerStack(
        (CellLayer("Cu", 0.010, phases=("Cu",)), CellLayer("cathode", 0.139, phases=("NMC",)),
         CellLayer("be", 0.25, phases=("Be",), packing_fraction=1.0)),
        280.0,
    )
    warnings = cell_layer_warnings(stack)
    assert len(warnings) == 1 and "'cathode'" in warnings[0]


# ---------------------------------------------------------------- 参照実装


def test_transmission_offset_matches_eq39_and_sign_convention():
    """透過: Δ2θ = (s/R)·sin2θ/sinω。線源側 (s > 0) へずれると見かけの 2θ が増える。"""
    tt = np.array([10.0, 20.0, 40.0])
    got = layer_offset_deg(tt, 1.0, 280.0, transmission=True)
    assert got == pytest.approx(np.degrees(np.sin(np.radians(tt)) / 280.0))
    assert (got > 0).all()
    assert layer_offset_deg(20.0, 1.0, 280.0, transmission=True, incidence_deg=60.0) == pytest.approx(
        math.degrees(math.sin(math.radians(20.0)) / 280.0 / math.sin(math.radians(60.0)))
    )


def test_reflection_offset_matches_topas_specimen_displacement():
    """反射: TOPAS ``Specimen_Displacement`` = −2(s/R)cosθ。試料の内側 (s > 0) へずれると低角へ。"""
    got = layer_offset_deg(np.array([30.0, 90.0]), 0.1, 217.5, transmission=False)
    assert got == pytest.approx(np.degrees(-2 * 0.1 / 217.5 * np.cos(np.radians([15.0, 45.0]))))
    assert (got < 0).all()


def test_transmission_self_intensity_reduces_to_eq24_in_symmetric_transmission():
    """ω = 90° − θ (対称透過) で自層強度 × 照射面積 1/sinω が Rowles 式 24 に定数倍 (2µt) で一致する。"""
    t, mu_cm = 0.139, 135.0
    mu = mu_cm / 10
    for tt in (10.0, 25.0, 40.0):
        omega = 90.0 - tt / 2
        mean = layer_intensity_factor(tt, [(t, mu_cm)], 0, transmission=True, incidence_deg=omega,
                                      terms=frozenset({"self_intensity"}))
        footprint = 1 / math.sin(math.radians(omega))
        cos_t = math.cos(math.radians(tt / 2))
        eq24 = 2 * mu * t * math.exp(-mu * t / cos_t) / cos_t
        assert float(mean) * footprint * 2 * mu * t == pytest.approx(eq24, rel=1e-12)


def test_transmission_self_intensity_is_the_depth_average_of_the_attenuation():
    """閉形式 = 深さ z の数値積分 (1/t)∫ exp(−µz/sinω − µ(t−z)/sinβ) dz (独立な導出)。"""
    t, mu_cm, tt = 0.139, 135.0, 30.0
    mu = mu_cm / 10
    z = np.linspace(0, t, 200001)
    sin_beta = math.cos(math.radians(tt))
    numeric = np.trapezoid(np.exp(-mu * z - mu * (t - z) / sin_beta), z) / t
    got = layer_intensity_factor(tt, [(t, mu_cm)], 0, transmission=True,
                                 terms=frozenset({"self_intensity"}))
    assert float(got) == pytest.approx(numeric, rel=1e-9)


@pytest.mark.parametrize("transmission", [True, False])
def test_intensity_factor_limits(transmission):
    """µ → 0 と t → 0 で減衰が消える (透過は 1、反射の自層は薄膜の照射体積 1/sinθ)。"""
    tt = np.array([12.0, 30.0, 70.0])
    layers0 = [(0.05, 0.0), (0.1, 0.0), (0.05, 0.0)]
    got = layer_intensity_factor(tt, layers0, 1, transmission=transmission)
    expected = np.ones_like(tt) if transmission else 1 / np.sin(np.radians(tt / 2))
    assert got == pytest.approx(expected)
    thin = [(1e-14, 400.0), (1e-14, 135.0), (1e-14, 13.0)]
    assert layer_intensity_factor(tt, thin, 1, transmission=transmission) == pytest.approx(expected, rel=1e-9)


def test_pre_and_post_layers_follow_eq25_and_eq26():
    layers = [(0.010, 438.0), (0.139, 135.0), (0.015, 13.7)]
    tt = np.array([10.0, 30.0])
    pre = layer_intensity_factor(tt, layers, 1, transmission=True, terms=frozenset({"pre_layers"}))
    assert pre == pytest.approx(np.full(2, math.exp(-0.438)))  # θ に依らない (ω 固定)
    post = layer_intensity_factor(tt, layers, 1, transmission=True, terms=frozenset({"post_layers"}))
    assert post == pytest.approx(np.exp(-0.015 * 1.37 / np.cos(np.radians(tt))))
    refl = layer_intensity_factor(tt, layers, 1, transmission=False, terms=frozenset({"pre_layers"}))
    assert refl == pytest.approx(np.exp(-2 * 0.438 / np.sin(np.radians(tt / 2))))
    # 反射の下流は回折に効かない
    assert layer_intensity_factor(tt, layers, 1, transmission=False,
                                  terms=frozenset({"post_layers"})) == pytest.approx(np.ones(2))


def test_reflection_self_intensity_is_eq6_over_2mut():
    tt = np.array([20.0, 60.0])
    t, mu_cm = 0.011, 135.0
    x = 2 * mu_cm / 10 * t
    got = layer_intensity_factor(tt, [(t, mu_cm)], 0, transmission=False,
                                 terms=frozenset({"self_intensity"}))
    assert got == pytest.approx((1 - np.exp(-x / np.sin(np.radians(tt / 2)))) / x)


def test_profile_kernel_spans_the_layer_and_weights_by_the_path_length():
    """核の幅は −(t/R)·sin2θ/sinω。重みの比 (出射面 ε_min / 入射面 ε = 0) は exp(µt(1/sinβ − 1/sinω)) —
    ω = 90° では出射路 t/sinβ の方が長いので、入射面 (z = 0) で回折した光ほど強く減衰する。"""
    eps, w = layer_profile_kernel(20.0, 0.139, 135.0, 280.0)
    assert eps[0] == pytest.approx(-math.degrees(0.139 / 280.0 * math.sin(math.radians(20.0))))
    assert eps[-1] == 0.0
    assert np.trapezoid(w, eps) == pytest.approx(1.0)
    assert w[0] / w[-1] == pytest.approx(math.exp(13.5 * 0.139 * (1 / math.cos(math.radians(20.0)) - 1)))
    _, flat = layer_profile_kernel(20.0, 0.139, 0.0, 280.0)
    assert flat == pytest.approx(np.full_like(flat, flat[0]))


# ---------------------------------------------------------------- µ の解決


def _nmc(a: float = 2.8696, c: float = 14.2241) -> PhaseAbsorption:
    """NMC622 (R-3m, 3a Li / 3b Ni0.6Co0.2Mn0.2 / 6c O)。"""
    volume = math.sqrt(3) / 2 * a * a * c
    return phase_absorption({"Li": 3, "Ni": 1.8, "Co": 0.6, "Mn": 0.6, "O": 6}, volume, MO)


def _cubic(element: str, n: int, a: float) -> PhaseAbsorption:
    return phase_absorption({element: n}, a**3, MO)


@pytest.mark.parametrize("name, absorption, reference", [
    ("Cu", lambda: _cubic("Cu", 4, 3.6150), 438.0),  # Bruker の固定値
    ("Al", lambda: _cubic("Al", 4, 4.0495), 13.7),  # Bruker の固定値
    # NMC は Bruker の固定値 135 ではなく、同じプロジェクトで TOPAS が**構造から計算した**
    # ``Phase_LAC_1_on_cm`` 130.0 (格子 2.860177 / 14.256868 Å) と比べる。135 は構造から出せない
    # 値 (TOPAS 自身の計算より 4% 大きい; 丸めか別の出典) で、ここの計算とは 8% 違う (2026-11-03 実測)。
    ("NMC", lambda: _nmc(2.860177, 14.256868), 130.0),
])
def test_dense_mu_matches_the_reference_project_within_5_percent(name, absorption, reference):
    """Bruker 参照プロジェクトの µ (Mo Kα, 緻密体) と 5% 以内 (設計 §7.1-4)。"""
    mu = absorption().mu_dense_cm
    assert mu == pytest.approx(reference, rel=0.05), f"{name}: {mu:.2f} vs {reference}"


def test_light_element_mu_is_recorded():
    """軽元素 (黒鉛・Be) は散乱の近似が効く側。差を記録して許容幅を決める (設計 §7.1-4 🟡)。

    実測 (2026-11-03): 黒鉛 1.30 (Bruker 1.3)・Be 0.50 (Bruker 0.46; +8%)。µt はどちらも 0.01 程度なので
    強度への影響は 1e-3 未満。
    """
    graphite = phase_absorption({"C": 4}, math.sqrt(3) / 2 * 2.464**2 * 6.711, MO).mu_dense_cm
    beryllium = phase_absorption({"Be": 2}, math.sqrt(3) / 2 * 2.2858**2 * 3.5843, MO).mu_dense_cm
    assert graphite == pytest.approx(1.3, rel=0.10)
    assert beryllium == pytest.approx(0.46, rel=0.15)


def test_photoabsorption_alone_would_miss_bruker_by_ten_percent():
    """散乱を足す理由の証人: f'' だけの µ (`mu_from_composition`) は Al で Bruker 値を 5% 超外す。"""
    from tsumugin.autorietveld.absorption import mu_from_composition, wavelength_to_energy_kev

    na = 6.02214076e23
    photo_only = mu_from_composition({"Al": 4 / na}, 4.0495**3 * 1e-24, wavelength_to_energy_kev(MO))
    assert abs(photo_only / 13.7 - 1) > 0.05
    assert _cubic("Al", 4, 4.0495).mu_dense_cm == pytest.approx(13.7, rel=0.05)


def test_loading_path_matches_a_hand_calculation():
    """目付量の経路: µ = (µ/ρ)_mix × (L/1000) / (t/10) を手計算と 1e-10 で一致させる。"""
    from tsumugin.autorietveld.cell_layers import _formula_mass_attenuation

    nmc = _nmc()
    layer = CellLayer("cathode", 0.139, phases=("NMC",), areal_loading_mg_cm2=40.0,
                      additives=(("carbon_black", 0.04), ("pvdf", 0.04)))
    mac = 0.92 * nmc.mass_attenuation_cm2_g + 0.04 * _formula_mass_attenuation("C", MO) \
        + 0.04 * _formula_mass_attenuation("C2H2F2", MO)
    expected = mac * 0.040 / 0.0139
    got = resolve_layer_mu(layer, {"NMC": nmc}, MO)
    assert got.source == "loading"
    assert got.mu_cm == pytest.approx(expected, rel=1e-10)
    assert got.mu_cm < nmc.mu_dense_cm  # 多孔質電極は緻密体より小さい


def test_pore_fill_adds_the_electrolyte_in_the_pores():
    from tsumugin.autorietveld.cell_layers import _material_mu_cm

    nmc = _nmc()
    dry = CellLayer("cathode", 0.139, phases=("NMC",), packing_fraction=0.6)
    wet = replace(dry, pore_fill="lp30")
    added = resolve_layer_mu(wet, {"NMC": nmc}, MO).mu_cm - resolve_layer_mu(dry, {"NMC": nmc}, MO).mu_cm
    assert added == pytest.approx(0.4 * _material_mu_cm("lp30", MO), rel=1e-12)
    assert added > 0


def test_loading_that_implies_more_solid_than_the_layer_holds_is_rejected():
    layer = CellLayer("cathode", 0.050, phases=("NMC",), areal_loading_mg_cm2=40.0)
    with pytest.raises(ValueError, match="体積分率"):
        resolve_layer_mu(layer, {"NMC": _nmc()}, MO)


@pytest.mark.parametrize("layer, source", [
    (CellLayer("Cu", 0.01, phases=("Cu",)), "dense"),
    (CellLayer("Cu", 0.01, phases=("Cu",), packing_fraction=0.5), "packing"),
    (CellLayer("win", 0.1, material="kapton"), "material"),
    (CellLayer("win", 0.1, mu_cm=3.3), "direct"),
])
def test_source_is_reported(layer, source):
    got = resolve_layer_mu(layer, {"Cu": _cubic("Cu", 4, 3.615)}, MO)
    assert got.source == source
    if source == "packing":
        assert got.mu_cm == pytest.approx(0.5 * _cubic("Cu", 4, 3.615).mu_dense_cm)
    if source == "direct":
        assert got.mu_cm == 3.3


def test_multiphase_layer_uses_the_order_free_mean_and_rejects_dissimilar_phases():
    graphite = PhaseAbsorption(0.58, 2.26)
    lic6 = PhaseAbsorption(0.56, 2.22)
    layer = CellLayer("anode", 0.046, phases=("G", "L"))
    flipped = CellLayer("anode", 0.046, phases=("L", "G"))
    mu = resolve_layer_mu(layer, {"G": graphite, "L": lic6}, MO).mu_cm
    assert mu == pytest.approx(0.57 * 2.24)
    assert resolve_layer_mu(flipped, {"G": graphite, "L": lic6}, MO).mu_cm == pytest.approx(mu)
    with pytest.raises(ValueError, match="食い違います"):
        resolve_layer_mu(layer, {"G": graphite, "L": PhaseAbsorption(5.0, 2.2)}, MO)


# --- #289: 系列のフレームの相集合へ射影 ----------------------------------------------------------


def test_restricted_to_keeps_only_the_given_phases():
    stack = CellLayerStack(
        layers=(
            CellLayer("electrode", 0.05, phases=("mono", "cubic"), mu_cm=80.0),
            CellLayer("Al", 0.015, phases=("Al",), mu_cm=130.0),
        ),
        radius_mm=280.0,
    )
    only = stack.restricted_to(["cubic"])
    assert only.layers[0].phases == ("cubic",)
    assert only.layers[1].phases == ()
    assert only.layers[1].mu_cm == 130.0 and only.radius_mm == 280.0
    assert stack.restricted_to(["mono", "cubic", "Al"]) == stack


def test_restricted_to_refuses_a_layer_left_without_a_composition():
    """相を失った層は µ の基底を失う (相から組成を解いていた) — 黙って緻密体扱いにしない。"""
    stack = CellLayerStack(layers=(CellLayer("electrode", 0.05, phases=("mono",)),), radius_mm=280.0)
    with pytest.raises(ValueError, match="mu_cm"):
        stack.restricted_to([])


# --- #295: 入射面の変位の箱 ----------------------------------------------------------------------


def test_entry_displacement_box_admits_a_window_several_mm_upstream():
    """窓が回折計中心から 3.6 mm 上流の透過セル (#295 の実例) を最上流の層から書ける。"""
    stack = CellLayerStack(layers=(CellLayer("win", 0.015, mu_cm=10.0),), radius_mm=280.0,
                           entry_displacement_mm=3.6)
    assert stack.entry_displacement_mm == 3.6
    with pytest.raises(ValueError, match="±10 mm"):
        CellLayerStack(layers=(CellLayer("win", 0.015, mu_cm=10.0),), radius_mm=280.0,
                       entry_displacement_mm=10.5)


@pytest.mark.parametrize("radius", [140.0, 280.0, 500.0])
@pytest.mark.parametrize("omega", [90.0, 60.0, 30.0, 15.0])
def test_transmission_first_order_displacement_is_accurate_within_the_box(omega, radius):
    """透過の厳密なずれは sinΔ = (s/R)·sin2θ/sinω (正弦定理)。箱の内側の**全層** (各層の入射面と最下流の
    出射面) で 1 次式との差は ω・R によらず 5e-4° 未満 — 箱を ±2 mm から広げてよい根拠そのものを固定する
    (近似が崩れるなら箱を戻すか厳密式へ)。

    `layer_offset_deg` と TOPAS の INP の式が一致することは tc.exe の一致試験
    (`tests/topas/test_cell_layers_tc.py`) が縛る。
    """
    from tsumugin.autorietveld.cell_layers import layer_offset_deg

    stack = CellLayerStack(
        layers=(CellLayer("win", 0.3, phases=("W",), mu_cm=10.0), CellLayer("el", 0.3, phases=("E",), mu_cm=10.0)),
        radius_mm=radius, incidence_deg=omega,
    )
    from tsumugin.autorietveld.cell_layers import REFLECTION_DISPLACEMENT_LIMIT_MM, TRANSMISSION_DISPLACEMENT_RATIO

    if TRANSMISSION_DISPLACEMENT_RATIO * radius * math.sin(math.radians(omega)) < REFLECTION_DISPLACEMENT_LIMIT_MM:
        pytest.skip("旧 ±2 mm の床が効く斜入射・小半径 — そこでの 1 次式の精度は従来どおり (保証しない)")
    lo, hi = stack.entry_displacement_bounds(transmission=True)
    tt = np.linspace(2.0, 150.0, 400)
    for s0 in (lo, hi):
        entries = replace(stack, entry_displacement_mm=s0).layer_displacements_mm(True)
        for s_k in (*entries, entries[-1] - stack.layers[-1].thickness_mm):
            first = layer_offset_deg(tt, s_k, radius, transmission=True, incidence_deg=omega)
            x = s_k / radius * np.sin(np.radians(tt)) / np.sin(np.radians(omega))
            assert np.max(np.abs(first - np.degrees(np.arcsin(x)))) < 5e-4, (s0, s_k)


def test_entry_displacement_bounds_follow_the_optics():
    layers = (CellLayer("win", 0.015, phases=("Al",), mu_cm=10.0), CellLayer("gap", 1.0, mu_cm=1.0),
              CellLayer("el", 0.5, phases=("E",), mu_cm=10.0))
    stack = CellLayerStack(layers=layers, radius_mm=280.0)
    # 透過: 相のある層の入射面と出射面 (電極の出射面 = s₀ − 1.515) まで箱に入れるので負側が狭い
    assert stack.entry_displacement_bounds(True) == pytest.approx((-8.485, 10.0))
    # 純吸収体の層 (電解液のすき間) は回折しないので測らない: 電極を外すと窓の出射面だけ
    assert replace(stack, layers=layers[:2]).entry_displacement_bounds(True) == pytest.approx((-9.985, 10.0))
    assert stack.entry_displacement_bounds(False) == (-2.0, 2.0)  # 反射は #295 以前と同じく s₀ に ±2 mm
    oblique = replace(stack, incidence_deg=30.0)
    assert oblique.entry_displacement_bounds(True) == pytest.approx((-3.485, 5.0))
    assert replace(oblique, entry_displacement_mm=5.0).entry_displacement_problem(True) == ""  # 端は通す
    assert "箱" in replace(oblique, entry_displacement_mm=6.0).entry_displacement_problem(True)
    assert "反射" in replace(stack, entry_displacement_mm=3.6).entry_displacement_problem(False)
    # 箱の値は R に比例する (誤差は s/R で決まる)
    assert replace(stack, radius_mm=140.0).entry_displacement_bounds(True)[1] == pytest.approx(5.0)
    # 斜入射の箱の値は旧 ±2 mm を床にする
    assert replace(stack, incidence_deg=10.0).entry_displacement_bounds(True)[1] == 2.0


def test_refinement_moves_at_most_the_window_from_the_start():
    """s₀ は格子と縮退するので、箱を広げても精密化は出発値 ±2 mm しか動かさない (箱との共通部分)。"""
    stack = CellLayerStack(layers=(CellLayer("win", 0.015, mu_cm=10.0),), radius_mm=280.0,
                           entry_displacement_mm=3.6)
    assert stack.refine_bounds(True) == pytest.approx((3.6, 1.6, 5.6))
    assert replace(stack, entry_displacement_mm=9.0).refine_bounds(True)[1:] == pytest.approx((7.0, 10.0))
    assert replace(stack, entry_displacement_mm=0.0).refine_bounds(True) == pytest.approx((0.0, -2.0, 2.0))
    assert replace(stack, entry_displacement_mm=1.5).refine_bounds(False) == pytest.approx((1.5, -0.5, 2.0))


def test_a_stack_too_thick_for_the_box_is_reported():
    """相のある層が厚く離れていて全部が箱に収まる s₀ が無い積み重ねは理由付きで止める。"""
    thick = CellLayerStack(
        layers=(CellLayer("win", 3.0, phases=("W",), mu_cm=1.0), CellLayer("gap", 3.0, mu_cm=1.0),
                CellLayer("el", 0.05, phases=("E",), mu_cm=1.0)),
        radius_mm=280.0, incidence_deg=15.0,  # box = max(10·sin15°, 2) = 2.59 mm < 6.05 mm / 2
    )
    with pytest.raises(ValueError, match="離れすぎ"):
        thick.entry_displacement_bounds(True)
    window = replace(thick, layers=thick.layers[1:])  # 散乱面は el の 2 面 (-3.0, -3.05): s₀ = 0 は箱の外
    lo, hi = window.entry_displacement_bounds(True)
    assert lo == pytest.approx(3.05 - 2.5882, abs=1e-3) and window.entry_displacement_problem(True) != ""


def test_refined_value_at_the_box_edge_reads_back():
    """TOPAS が箱の端に張り付けた s₀ (``%.8f``) を系列の固定値へ戻しても弾かない。"""
    stack = CellLayerStack(layers=(CellLayer("win", 0.015, mu_cm=10.0),), radius_mm=280.0, incidence_deg=60.0)
    edge = float(f"{stack.entry_displacement_bounds(True)[1]:.8f}")
    assert edge > stack.entry_displacement_bounds(True)[1]
    assert stack.with_fixed(edge).entry_displacement_problem(True) == ""


def test_restricted_to_refuses_an_indirect_mu_basis_on_a_shrinking_layer():
    """相の減る層の µ が目付量/充填率/緻密の基底だと、残った相から µ が解き直されて強度補正が動く。"""
    stack = CellLayerStack(
        layers=(CellLayer("electrode", 0.05, phases=("mono", "cubic"), packing_fraction=0.6),),
        radius_mm=280.0,
    )
    with pytest.raises(ValueError, match="mu_cm"):
        stack.restricted_to(["cubic"])
    assert stack.restricted_to(["mono", "cubic"]) is stack  # 減らないなら何もしない


def test_documented_box_rule_matches_the_constants():
    """③ への指示 (skill / PLAYBOOK / ② docstring / 設計) に書いた箱の数字は定数と一致する。

    定数を変えて文書を直し忘れると、誤った指示 (= 実装バグと同等に有害) が残るので落とす。
    """
    from pathlib import Path

    from tsumugin.autorietveld.cell_layers import (
        DISPLACEMENT_REFINE_WINDOW_MM,
        REFLECTION_DISPLACEMENT_LIMIT_MM,
        TRANSMISSION_DISPLACEMENT_RATIO,
    )

    rule = "max((10/280)·R·sinω, 2) mm (R = 280 で ω = 90° なら ±10 mm; 精密化は出発値 ±2 mm)"
    assert TRANSMISSION_DISPLACEMENT_RATIO == pytest.approx(10 / 280)
    assert REFLECTION_DISPLACEMENT_LIMIT_MM == 2.0 and DISPLACEMENT_REFINE_WINDOW_MM == 2.0
    root = Path(__file__).resolve().parents[2]
    for rel in (
        "plugins/tsumugin/skills/insitu/SKILL.md",
        "docs/tasks/m9-insitu-sequential/AGENT_PLAYBOOK.md",
        "src/tsumugin/mcp/insitu_tools.py",
        "src/tsumugin/mcp/rietveld_tools.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        assert rule in text, rel
        assert re.search(r"反射[^。\n]{0,4}±2 mm", text), rel  # 反射の箱 (s₀ に ±REFLECTION_...)


def test_box_does_not_change_with_the_frames_phase_set():
    """系列でフレームの相集合へ絞っても箱は変わらない — 同じ固定 s₀ がフレームによって通ったり弾かれたりしない。"""
    stack = CellLayerStack(
        layers=(CellLayer("win", 0.015, mu_cm=10.0), CellLayer("gap", 3.5, mu_cm=1.0),
                CellLayer("el", 0.05, phases=("mono", "cubic"), mu_cm=80.0)),
        radius_mm=280.0, entry_displacement_mm=-8.0, refine_displacement=False,
    )
    full = stack.entry_displacement_bounds(True)
    assert full == pytest.approx((-10.0 + 3.565, 10.0 + 3.515))  # 散乱面 (電極) は 3.5 mm 下流
    assert "箱" in stack.entry_displacement_problem(True)  # 電極の出射面が -11.565 mm で箱の外
    for phases in (["mono"], ["cubic"], []):
        only = stack.restricted_to(phases)
        assert only.entry_displacement_bounds(True) == pytest.approx(full), phases
        assert "箱" in only.entry_displacement_problem(True), phases  # 相が抜けても同じ判定
