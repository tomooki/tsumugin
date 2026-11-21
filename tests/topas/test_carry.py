"""#218: 段の間の精密化値の持ち越し (純関数)。

TOPAS は精密化値を埋め込んだ INP を ``.out`` に書き戻す。次段はその値から始めなければ
ならない — 以前は毎段 CIF の出発値から描き直しており、段階解放が「累積フラグで出発値から
解き直す」になっていた。
"""

from __future__ import annotations

import pytest

from tsumugin.topas.carry import carry_refined_values
from tsumugin.topas.inp import (
    Param,
    PhaseHistogramTerms,
    TopasDocument,
    TopasHistogram,
    TopasPhase,
    TopasSite,
)


def _doc(*, histograms=None, extras=()) -> TopasDocument:
    phase = TopasPhase(
        phase_name="P",
        space_group="Pnma",
        cell={"a": Param(8.48, refine=True)},
        sites=(TopasSite("Pb", "Pb", Param(0.1882, refine=True), Param(0.25), Param(0.167)),),
    )
    hist = TopasHistogram(
        data_path="d.xye",
        background=Param(0.0, refine=True),
        background_coeffs=3,
        phase_terms={"P": PhaseHistogramTerms(extras=tuple(extras))},
    )
    return TopasDocument(
        histograms=tuple(histograms or (hist,)), phases=(phase,), results_path="r.txt"
    )


_OUT = (
    "r_wp 9.0\n"
    "   bkg @  111.4`_1.0  13.5`_1.6 -5.9`_1.1\n"
    "      a P_a  8.482776`_0.000101\n"
    "      site Pb x P_Pb_x  0.18779`_0.00009 y 0.25 z 0.167 occ Pb 1.0 beq 1.0\n"
)


def test_named_and_background_values_are_carried_into_the_next_render():
    doc, warnings = carry_refined_values(_doc(), _OUT)
    assert warnings == ()
    text = doc.render()
    assert "      a P_a 8.482776\n" in text
    assert " x P_Pb_x 0.18779 " in text
    assert "   bkg @ 111.4 13.5 -5.9\n" in text


def test_values_not_refined_in_this_stage_keep_the_earlier_carried_value():
    """前段で持ち越した値は、この段で精密化されなかったなら**そのまま残る**。"""
    doc, _ = carry_refined_values(_doc(), _OUT)
    doc, _ = carry_refined_values(doc, "r_wp 8.0\n   bkg @ 1.0` 2.0` 3.0`\n      a P_a 8.4801`\n")
    assert doc.carried_values["P_a"] == pytest.approx(8.4801)
    assert doc.carried_values["P_Pb_x"] == pytest.approx(0.18779)


def test_refine_flags_are_untouched():
    """**値はここ、フラグは各 Param** — 持ち越しが解放状態を変えてはならない。"""
    before = _doc()
    after, _ = carry_refined_values(before, _OUT)
    assert after.phases == before.phases
    assert after.histograms[0].background == before.histograms[0].background


def test_background_rows_that_do_not_match_the_histograms_are_reported_not_guessed():
    """bkg 行の数が合わないと位置で写せない。**黙って出発値へ戻さず**警告を返す。"""
    doc, warnings = carry_refined_values(_doc(), "r_wp 9.0\n      a P_a 8.4801`\n")
    assert doc.histograms[0].background_values == ()
    assert warnings and "背景係数を持ち越せません" in warnings[0]
    assert doc.carried_values["P_a"] == pytest.approx(8.4801), "名前付きの値まで捨てている"


def test_short_preferred_orientation_line_is_replaced_by_the_expanded_block():
    """短い形のまま次段に描くと球面調和の係数が 0 から解き直しになる。"""
    doc = _doc(extras=("PO_Spherical_Harmonics(po_P_h0, 4)",))
    out = _OUT + (
        "      PO_Spherical_Harmonics(po_P_h0, 4 load sh_Cij_prm {\n"
        "\t\t\ty00   !po_P_h0_c00  1.00000\n"
        "\t\t\ty20   po_P_h0_c20  -0.06592`_0.00475\n"
        "\t\t\t} ) \n"
    )
    doc, _ = carry_refined_values(doc, out)
    (line,) = doc.histograms[0].phase_terms["P"].extras
    assert line == (
        "PO_Spherical_Harmonics(po_P_h0, 4 load sh_Cij_prm { "
        "y00 !po_P_h0_c00 1.00000 y20 po_P_h0_c20 -0.06592 } )"
    )


def test_a_cubic_block_is_carried_and_its_origin_stays_fixed_on_release():
    """立方晶の .out (実 tc.exe の書き方: ``k00 !…_c00`` + ``k41``/``k61``/``k62``/``k81``) を持ち越せる。"""
    from tsumugin.topas.flags import _po_line_with_coefficients

    doc = _doc(extras=("PO_Spherical_Harmonics(po_P_h0, 8)",))
    out = _OUT + (
        "      PO_Spherical_Harmonics(po_P_h0, 8 load sh_Cij_prm {\n"
        "\t\t\tk00   !po_P_h0_c00  1.00000\n"
        "\t\t\tk41   po_P_h0_c41   0.16809`_0.01129\n"
        "\t\t\tk61   po_P_h0_c61   0.18924`_0.00820\n"
        "\t\t\tk62   po_P_h0_c62   1.12897`_774173706175.36707_LIMIT_MIN_-4.81588745\n"
        "\t\t\tk81   po_P_h0_c81  -1.22979`_0.00909\n"
        "\t\t\t} ) \n"
    )
    doc, _ = carry_refined_values(doc, out)
    (line,) = doc.histograms[0].phase_terms["P"].extras
    assert line == (
        "PO_Spherical_Harmonics(po_P_h0, 8 load sh_Cij_prm { k00 !po_P_h0_c00 1.00000 "
        "k41 po_P_h0_c41 0.16809 k61 po_P_h0_c61 0.18924 k62 po_P_h0_c62 1.12897 "
        "k81 po_P_h0_c81 -1.22979 } )"
    )
    assert "k00 !po_P_h0_c00" in _po_line_with_coefficients(line, True)


def test_a_diverged_orientation_block_is_not_carried_and_reports_nan_not_the_previous_value():
    """#294: 発散した係数 (``-nan(ind)``) を含むブロックは次段の INP に持ち越さない (tc.exe が読めず
    以降の全段が revert される)。前段の行のまま進めるが、結果は前段の値を「精密化値」と名乗らず NaN、
    固定値へ渡さないよう警告される。"""
    import math

    from tsumugin.topas import engine as eng
    from tsumugin.topas.parse import named_refined_esds_from_out
    from tsumugin.topas.result_export import ProfileMaps

    doc = _doc(extras=(
        "PO_Spherical_Harmonics(po_P_h0, 6 load sh_Cij_prm { k00 !po_P_h0_c00 1.00000 "
        "k41 po_P_h0_c41 0.16809 k61 po_P_h0_c61 0.18924 } )",
    ))
    out = _OUT + (
        "      PO_Spherical_Harmonics(po_P_h0, 6 load sh_Cij_prm {\n"
        "\t\t\tk00   !po_P_h0_c00  1.00000\n"
        "\t\t\tk41   po_P_h0_c41   -nan(ind)`\n"  # tc.exe (MSVC) の綴り — float() は読めない
        "\t\t\tk61   po_P_h0_c61   0.2`_0.01\n"
        "\t\t\t} ) \n"
    )
    doc, carry_warnings = carry_refined_values(doc, out)
    (line,) = doc.histograms[0].phase_terms["P"].extras
    assert "nan" not in line.lower(), "発散した係数を次段の INP に持ち越した"
    assert "k41 po_P_h0_c41 0.16809" in line, "発散した係数を前段の値に戻していない"
    assert "k61 po_P_h0_c61 0.2" in line, "同じブロックの有限の係数まで捨てた"
    assert any("po_P_h0" in w for w in carry_warnings)
    orientation, _ = eng._series_fixed_values(doc, named_refined_esds_from_out(out))
    coefficients = orientation["P"]["h0"]["coefficients"]
    assert math.isnan(coefficients["k41"]), "発散した係数が前段の値 (0.16809) で報告された"
    # 1 つでも発散した組は固定値に使えない — 組ごと NaN (持ち越せなかった組の有限の係数は前段の値の
    #   ままなので、精密化値と名乗らせない; 持ち越した組でも報告の規則は同じ)
    assert math.isnan(coefficients["k61"])
    warnings = eng._diverged_value_warnings(ProfileMaps((), (), (), {}, {}, {}), {}, orientation)
    assert warnings and "P.h0.preferred_orientation.k41" in warnings[0]


def test_a_diverged_block_without_a_previous_expansion_is_not_carried():
    """前段が短い形 (係数が一度も持ち越されていない) なら戻す値が無い — そのブロックは持ち越さない。"""
    doc = _doc(extras=("PO_Spherical_Harmonics(po_P_h0, 4)",))
    out = _OUT + (
        "      PO_Spherical_Harmonics(po_P_h0, 4 load sh_Cij_prm {\n"
        "\t\t\ty00   !po_P_h0_c00  1.00000\n"
        "\t\t\ty20   po_P_h0_c20   1.#QNAN0`\n"
        "\t\t\ty40   po_P_h0_c40   0.12`_0.01\n"
        "\t\t\t} ) \n"
    )
    doc, carry_warnings = carry_refined_values(doc, out)
    assert doc.histograms[0].phase_terms["P"].extras == ("PO_Spherical_Harmonics(po_P_h0, 4)",)
    assert any("持ち越しません" in w for w in carry_warnings)
    # 同じブロックの有限の係数も持ち越し値に残さない (短い形の行に宣言が無く毎段「行き先無し」になる)
    assert "po_P_h0_c40" not in doc.carried_values
    _, unplaced = doc.render_with_report()
    assert not [name for name in unplaced if name.startswith("po_")]


def test_series_fixed_orientation_of_a_cubic_phase_drops_the_origin():
    """結果の ``preferred_orientation`` は ``k00`` を載せない — `FixedPreferredOrientation` へそのまま渡せる形。"""
    from tsumugin.autorietveld.model import FixedPreferredOrientation
    from tsumugin.topas.engine import _series_fixed_values

    doc = _doc(extras=(
        "PO_Spherical_Harmonics(po_P_h0, 6 load sh_Cij_prm { k00 !po_P_h0_c00 1.00000 "
        "k41 po_P_h0_c41 -0.10307 k61 po_P_h0_c61 -0.98243 } )",
    ))
    orientation, _ = _series_fixed_values(doc)
    po = orientation["P"]["h0"]
    assert po == {"order": 6, "coefficients": {"k41": -0.10307, "k61": -0.98243}}
    assert FixedPreferredOrientation.from_dict(po).coefficients == po["coefficients"]


def test_a_fixed_orientation_without_coefficients_is_still_reported_as_fixed():
    """係数が空の固定 (立方晶の 2 次) は行を張らないが、結果には固定値として載る (系列へ渡せる)。"""
    from dataclasses import replace

    from tsumugin.topas.engine import _series_fixed_values

    doc = _doc()
    doc = doc.with_updates(phases=(replace(doc.phases[0], fixed_preferred_orientation=(2, ())),))
    orientation, _ = _series_fixed_values(doc)
    assert orientation["P"]["h0"] == {"order": 2, "coefficients": {}}


def test_a_dropped_block_keeps_the_earlier_carried_values_of_the_retained_line():
    """持ち越せなかったブロックの有限の係数のうち、残す (前段の) 行が宣言している名前は前段までの
    持ち越し値を残す — この段の値を消して行の古い字句へ戻さない。行に無い名前は持ち越し値から外す。"""
    from dataclasses import replace

    doc = _doc(extras=(
        "PO_Spherical_Harmonics(po_P_h0, 2 load sh_Cij_prm { y00 !po_P_h0_c00 1.00000 "
        "y20 po_P_h0_c20 0.01000 } )",
    ))
    doc = replace(doc, carried_values={**doc.carried_values, "po_P_h0_c20": 0.05})
    out = _OUT + (
        "      PO_Spherical_Harmonics(po_P_h0, 4 load sh_Cij_prm {\n"
        "\t\t\ty00   !po_P_h0_c00  1.00000\n"
        "\t\t\ty20   po_P_h0_c20   0.12`_0.01\n"
        "\t\t\ty40   po_P_h0_c40   -nan(ind)`\n"
        "\t\t\t} ) \n"
    )
    doc, warnings = carry_refined_values(doc, out)
    assert any("持ち越しません" in w for w in warnings)
    assert doc.carried_values["po_P_h0_c20"] == 0.05, "前段までの持ち越し値を消した/この段の値にした"
    assert "po_P_h0_c40" not in doc.carried_values
