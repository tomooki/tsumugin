"""`HistogramSpec` の各フィールドを TOPAS 経路がどう扱うか (`HISTOGRAM_SPEC_FIELDS`)。

以前の TOPAS 経路は ``absorption`` (吸収の初期値)・``instrument_profile`` (実測の装置分解能)・
``profile_bounds`` (装置パラメータの物理拘束)・``bank`` (TOF のバンク選択) を一度も読まず、
渡しても何もせずに完走していた (= 呼べるが黙って間違う)。`PhaseSpec` と同じく分類そのものを
強制し、TOPAS が実装していない指定は**精密化の前に** `TopasInputError` で止める。
"""

from __future__ import annotations

from dataclasses import fields, replace

import pytest

from tsumugin.autorietveld.absorption import AbsorberLayer
from tsumugin.autorietveld.model import Geometry, HistogramSpec, InstrumentProfile, Radiation
from tsumugin.errors import TopasInputError
from tsumugin.topas.instrument import HISTOGRAM_SPEC_FIELDS, check_histogram_spec_supported


def _hist(**changes) -> HistogramSpec:
    base = HistogramSpec(
        data_path="d.xye", instrument_path="i.instprm",
        radiation=Radiation.XRAY_LAB, geometry=Geometry.BRAGG_BRENTANO, data_format="XYE",
    )
    return replace(base, **changes)


def test_every_histogram_spec_field_is_classified_for_topas():
    """**HistogramSpec にフィールドを足したら、TOPAS がそれをどう扱うかを決めない限り落ちる**。"""
    declared = {f.name for f in fields(HistogramSpec)}
    assert set(HISTOGRAM_SPEC_FIELDS) == declared, (
        f"未分類: {sorted(declared - set(HISTOGRAM_SPEC_FIELDS))} / "
        f"存在しない: {sorted(set(HISTOGRAM_SPEC_FIELDS) - declared)}"
    )
    for name, (kind, _note) in HISTOGRAM_SPEC_FIELDS.items():
        assert kind in {"honored", "refused", "unused"}, name


@pytest.mark.parametrize("name", ["absorption", "instrument_profile", "profile_bounds",
                                  "bank", "absorber_layers"])
def test_fields_topas_does_not_read_are_refused(name):
    """TOPAS が読まない 5 欄は ``refused`` (以前は 4 欄が黙って捨てられていた)。"""
    assert HISTOGRAM_SPEC_FIELDS[name][0] == "refused"


@pytest.mark.parametrize("changes", [
    {"absorption": 0.7},
    {"instrument_profile": InstrumentProfile(values={"U": 1.0, "V": -0.5, "W": 2.0})},
    {"profile_bounds": {"U": (0.0, None)}},
    {"bank": 2},
    {"bank": 0},
    {"absorber_layers": (AbsorberLayer(thickness_cm=0.2, mu_cm=0.4),)},
], ids=lambda c: next(iter(c)))
def test_a_non_default_refused_field_raises_naming_the_field(changes):
    name = next(iter(changes))
    with pytest.raises(TopasInputError, match=name) as info:
        check_histogram_spec_supported(_hist(**changes), index=3)
    # どのヒストグラムかと、どう直すか (GSAS で回すか外す) を名指す。
    assert "3" in str(info.value)
    assert "gsasii" in str(info.value)


@pytest.mark.parametrize("changes", [
    {},
    {"absorption": 0.0},
    {"absorption": 0},
    {"bank": None},
    {"bank": 1},  # TOPAS 経路は先頭のバンクを読む = bank 1 と同じ
    {"profile_bounds": {}},  # 空の拘束は拘束なしと同じ
    {"absorber_layers": ()},
    {"weight": 2.0, "temperature": 300.0, "two_theta_limits": (10.0, 80.0),
     "excluded_regions": ((30.0, 31.0),)},
], ids=lambda c: ",".join(c) or "defaults")
def test_defaults_and_equivalent_values_pass(changes):
    check_histogram_spec_supported(_hist(**changes), index=0)


def test_a_refused_field_reports_every_offending_field_at_once():
    """直して回して次の欄で止まる、を繰り返させない。"""
    with pytest.raises(TopasInputError) as info:
        check_histogram_spec_supported(_hist(absorption=0.5, bank=2), index=0)
    assert "absorption" in str(info.value) and "bank" in str(info.value)


def test_a_refused_classification_drives_the_check(monkeypatch):
    """拒否は分類表が決める (欄ごとの if を書き足す形に戻さない)。"""
    from tsumugin.topas import instrument as topas_instrument

    table = dict(topas_instrument.HISTOGRAM_SPEC_FIELDS)
    table["weight"] = ("refused", "テスト用に拒否へ倒す")
    monkeypatch.setattr(topas_instrument, "HISTOGRAM_SPEC_FIELDS", table)
    with pytest.raises(TopasInputError, match="weight"):
        check_histogram_spec_supported(_hist(weight=2.0), index=0)
    check_histogram_spec_supported(_hist(), index=0)
