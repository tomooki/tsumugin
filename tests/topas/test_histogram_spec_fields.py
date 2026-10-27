"""`HistogramSpec` の各フィールドを TOPAS 経路がどう扱うか (`HISTOGRAM_SPEC_FIELDS`)。

以前の TOPAS 経路は ``absorption`` (吸収の初期値)・``instrument_profile`` (実測の装置分解能)・
``profile_bounds`` (装置パラメータの物理拘束)・``bank`` (TOF のバンク選択) を一度も読まず、
渡しても何もせずに完走していた (= 呼べるが黙って間違う)。`PhaseSpec` と同じく分類そのものを
強制し、TOPAS が実装していない指定は**精密化の前に** `TopasInputError` で止める。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace

import pytest

from tsumugin.autorietveld.absorption import AbsorberLayer
from tsumugin.autorietveld.model import Geometry, HistogramSpec, InstrumentProfile, Radiation
from tsumugin.errors import TopasInputError
from tsumugin.topas.instrument import (
    HISTOGRAM_SPEC_FIELDS,
    check_histogram_specs_supported,
    histogram_to_topas,
)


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
    {"bank": True},  # bool は int の子 — bank 1 と読まない
    {"absorber_layers": (AbsorberLayer(thickness_cm=0.2, mu_cm=0.4),)},
], ids=lambda c: next(iter(c)))
def test_a_non_default_refused_field_raises_naming_the_field(changes):
    name = next(iter(changes))
    with pytest.raises(TopasInputError, match=name) as info:
        check_histogram_specs_supported([_hist(), _hist(), _hist(**changes)])
    # どのヒストグラムかと、どう直すか (GSAS で回すか外す) を名指す。
    assert "ヒストグラム 2" in str(info.value)
    assert "ヒストグラム 0" not in str(info.value)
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
    check_histogram_specs_supported([_hist(**changes)])


def test_a_refused_field_reports_every_offending_field_at_once():
    """直して回して次の欄で止まる、を繰り返させない。"""
    with pytest.raises(TopasInputError) as info:
        check_histogram_specs_supported([_hist(absorption=0.5, bank=2), _hist(),
                                         _hist(profile_bounds={"U": (0.0, None)})])
    message = str(info.value)
    assert "absorption" in message and "bank" in message
    assert "ヒストグラム 0" in message and "ヒストグラム 2" in message, "次のヒストグラムで止まり直す"


def test_a_refused_classification_drives_the_check(monkeypatch):
    """拒否は分類表が決める (欄ごとの if を書き足す形に戻さない)。"""
    from tsumugin.topas import instrument as topas_instrument

    table = dict(topas_instrument.HISTOGRAM_SPEC_FIELDS)
    table["weight"] = ("refused", "テスト用に拒否へ倒す")
    monkeypatch.setattr(topas_instrument, "HISTOGRAM_SPEC_FIELDS", table)
    with pytest.raises(TopasInputError, match="weight"):
        check_histogram_specs_supported([_hist(weight=2.0)])
    check_histogram_specs_supported([_hist()])


@dataclass(frozen=True)
class _WithFactoryField(HistogramSpec):
    extra: tuple = field(default_factory=tuple)


def test_a_refused_field_with_a_default_factory_is_still_checked(monkeypatch):
    """``default_factory`` の欄 (既定が MISSING) を飛ばすと、拒否に分類しても素通りする。"""
    from tsumugin.topas import instrument as topas_instrument

    table = dict(topas_instrument.HISTOGRAM_SPEC_FIELDS)
    table["extra"] = ("refused", "テスト用")
    monkeypatch.setattr(topas_instrument, "HISTOGRAM_SPEC_FIELDS", table)
    base = _hist()
    kwargs = {f.name: getattr(base, f.name) for f in fields(HistogramSpec)}
    with pytest.raises(TopasInputError, match="extra"):
        check_histogram_specs_supported([_WithFactoryField(**kwargs, extra=("x",))])
    check_histogram_specs_supported([_WithFactoryField(**kwargs)])


# ---------------- 複数バンクのファイル (TOPAS はバンクを選べない) ----------------

_INSTPRM = """#GSAS-II instrument parameter file
Type:PNT
difC:5000.0
difA:0.0
Zero:0.0
"""

_FXYE_BANK = """BANK {n} 3 3 SLOG 1000.0 3000.0 0.001 0 FXYE
1000.0 10.0 1.0
2000.0 11.0 1.0
3000.0 12.0 1.0
"""


def _tof_hist(tmp_path, banks, instprm_text=_INSTPRM):
    data = tmp_path / "d.fxye"
    data.write_text("title\n" + "".join(_FXYE_BANK.format(n=n) for n in banks), encoding="utf-8")
    inst = tmp_path / "i.instprm"
    inst.write_text(instprm_text, encoding="utf-8")
    return HistogramSpec(data_path=str(data), instrument_path=str(inst),
                         radiation=Radiation.NEUTRON_TOF, geometry=Geometry.DEBYE_SCHERRER,
                         data_format="FXYE")


def test_a_multi_bank_fxye_is_refused_not_concatenated(tmp_path):
    """FXYE の読み手は全 BANK のデータ行を 1 本に連結する — bank=1 (先頭) と同じにはならない。"""
    with pytest.raises(TopasInputError, match="BANK が 2 本"):
        histogram_to_topas(_tof_hist(tmp_path, (1, 2)), workdir=tmp_path, seed_profile=True)


def test_a_multi_bank_instprm_is_refused_not_overwritten(tmp_path):
    """``.instprm`` の読み手は同じキーを後のバンクで上書きする (= 最後のバンクの校正になる)。"""
    multi = _INSTPRM + "#Bank 2\ndifC:6000.0\nZero:1.0\n"
    with pytest.raises(TopasInputError, match="difC"):
        histogram_to_topas(_tof_hist(tmp_path, (1,), multi), workdir=tmp_path, seed_profile=True)


def test_a_single_bank_file_is_converted(tmp_path):
    hist = histogram_to_topas(_tof_hist(tmp_path, (1,)), workdir=tmp_path, seed_profile=True)
    assert hist.is_tof
