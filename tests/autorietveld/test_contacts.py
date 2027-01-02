"""原子が近すぎる解を妥当性の警告に出すこと (#198) — 純 numpy。"""

from __future__ import annotations

import math

import numpy as np
import pytest

from tsumugin.autorietveld.contacts import COVALENT_RADII, SiteAtom, short_contact_warnings

_P1 = [(np.eye(3), np.zeros(3))]
_PM1 = [*_P1, (-np.eye(3), np.zeros(3))]
_CUBE = (10.0, 10.0, 10.0, 90.0, 90.0, 90.0)


def _at(label, element, x, y=0.0, z=0.0, occ=1.0):
    return SiteAtom(label, element, (x, y, z), occ)


def _warn(atoms, ops=_P1, cell=_CUBE):
    return short_contact_warnings("p", atoms, ops, cell)


def test_the_collapsed_si_o_bond_of_the_issue_is_reported_with_both_labels():
    """Issue の実測 (Si–O 0.607 Å)。正常な 1.61 Å は黙る。"""
    (text,) = _warn([_at("Si1", "Si", 0.1), _at("O1", "O", 0.1607)])
    assert "Si1" in text and "O1" in text and "0.607" in text and "'p'" in text
    assert _warn([_at("Si1", "Si", 0.1), _at("O1", "O", 0.261)]) == ()


@pytest.mark.parametrize(
    ("a", "b", "distance"),
    [
        ("C", "N", 1.15), ("N", "N", 1.10), ("O", "H", 0.82), ("H", "H", 0.74), ("U", "O", 1.76),
        ("V", "O", 1.58), ("Mo", "O", 1.68), ("Cs", "Cs", 4.12), ("B", "O", 1.28), ("P", "O", 1.43),
    ],
)
def test_the_shortest_real_bonds_are_not_reported(a, b, distance):
    assert _warn([_at("A", a, 0.0), _at("B", b, distance / 10.0)]) == ()


def test_contacts_across_the_cell_edge_and_through_symmetry_are_found():
    assert _warn([_at("Si1", "Si", 0.02), _at("O1", "O", 0.97)])
    # 反転で生じた自分自身の像 (0.03 と -0.03 → 0.6 Å)
    (text,) = _warn([_at("O1", "O", 0.03)], ops=_PM1)
    assert "O1" in text


def test_an_atom_on_a_special_position_does_not_touch_its_own_copy():
    assert _warn([_at("O1", "O", 0.0), _at("Si1", "Si", 0.5)], ops=_PM1) == ()
    assert _warn([_at("O1", "O", 1e-4), _at("Si1", "Si", 0.5)], ops=_PM1) == ()


def test_sites_that_cannot_be_occupied_together_are_not_a_contact():
    shared = [_at("Fe1", "Fe", 0.0, occ=0.6), _at("Al1", "Al", 0.0, occ=0.4)]
    assert _warn(shared) == ()
    assert _warn([_at("O1", "O", 0.03, occ=0.5)], ops=_PM1) == ()
    # 両方が居るはずの占有率なら、同じ位置でも黙らない
    assert _warn([_at("Fe1", "Fe", 0.0), _at("Al1", "Al", 0.0)])


def test_an_empty_site_is_ignored():
    assert _warn([_at("Si1", "Si", 0.1), _at("O1", "O", 0.11, occ=0.0)]) == ()


def test_a_oblique_cell_uses_the_metric():
    hexa = (5.0, 5.0, 10.0, 90.0, 90.0, 120.0)
    # (1/3, 2/3) 方向: |r|² = a²(x² + y² − xy)
    far = 5.0 * math.sqrt(0.3**2 + 0.3**2 - 0.3 * 0.3)
    assert far == pytest.approx(1.5)
    assert _warn([_at("O1", "O", 0.0), _at("Si1", "Si", 0.3, 0.3)], cell=hexa) == ()
    assert _warn([_at("O1", "O", 0.0), _at("Si1", "Si", 0.15, 0.15)], cell=hexa)


def test_what_could_not_be_checked_is_said():
    """検査できなかった相を「問題なし」と答えない。"""
    for atoms, cell in (
        ([_at("O1", "O", math.nan)], _CUBE),
        ([_at("O1", "O", 0.1)], (math.inf, 10.0, 10.0, 90.0, 90.0, 90.0)),
        ([_at("O1", "O", 0.1)], (10.0, 10.0, 10.0, 90.0, 90.0, 200.0)),
    ):
        (text,) = _warn(atoms, cell=cell)
        assert "検査できません" in text
    (text,) = _warn([_at("Q1", "Q", 0.0), _at("O1", "O", 0.5)])
    assert "Q1" in text and "検査していません" in text


def test_element_symbols_with_charges_and_deuterium_are_understood():
    assert _warn([_at("Si1", "Si+4", 0.1), _at("O1", "O-2", 0.16)])
    assert _warn([_at("D1", "D", 0.0), _at("O1", "O", 0.096)]) == ()
    assert _warn([_at("Fe1", "FE3+", 0.1), _at("O1", "O2-", 0.16)])


def test_many_contacts_are_summarised_not_listed_in_full():
    atoms = [_at(f"O{i}", "O", 0.01 * i) for i in range(12)]
    (text,) = _warn(atoms)
    assert len(text) < 600 and "ほか" in text


def test_radii_cover_the_elements_up_to_curium():
    assert len(COVALENT_RADII) == 96 and all(0.2 < r < 2.7 for r in COVALENT_RADII.values())
