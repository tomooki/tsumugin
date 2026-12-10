"""パウチセルの相の出発 CIF (標準の結晶構造; 格子は文献値か Bruker 参照の出発値程度)。"""

from __future__ import annotations

from pathlib import Path

_HEAD = """data_{name}
_cell_length_a {a}
_cell_length_b {b}
_cell_length_c {c}
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma {gamma}
_symmetry_space_group_name_H-M '{sg}'
_symmetry_Int_Tables_number {num}
loop_
 _atom_site_label
 _atom_site_type_symbol
 _atom_site_fract_x
 _atom_site_fract_y
 _atom_site_fract_z
 _atom_site_occupancy
 _atom_site_U_iso_or_equiv
"""


def _cif(name, a, c, sg, num, atoms, gamma=90, b=None):
    body = "".join(f" {lab} {el} {x} {y} {z} {occ} {u}\n" for lab, el, x, y, z, occ, u in atoms)
    return _HEAD.format(name=name, a=a, b=b or a, c=c, sg=sg, num=num, gamma=gamma) + body


def write_cifs(out: Path, al_a: float = 4.0495, cu_a: float = 3.6150, al_pouch_a: float | None = None) -> dict[str, Path]:
    out.mkdir(parents=True, exist_ok=True)
    u = 0.0127  # B = 1 Å² (Bruker 参照と同じ)
    defs = {
        "Cu": _cif("Cu", cu_a, cu_a, "F m -3 m", 225, [("Cu1", "Cu", 0, 0, 0, 1, u)]),
        "Al": _cif("Al", al_a, al_a, "F m -3 m", 225, [("Al1", "Al", 0, 0, 0, 1, u)]),
        "Al_pouch_up": _cif("Al_pouch_up", al_pouch_a or al_a, al_pouch_a or al_a, "F m -3 m", 225, [("Al1", "Al", 0, 0, 0, 1, u)]),
        "Al_pouch": _cif("Al_pouch", al_pouch_a or al_a, al_pouch_a or al_a, "F m -3 m", 225, [("Al1", "Al", 0, 0, 0, 1, u)]),
        # NMC622 (R-3m, 六方設定): 遷移金属 3a・Li 3b・O 6c
        "NMC": _cif(
            "NMC", 2.866, 14.22, "R -3 m", 166,
            [("Li1", "Li", 0, 0, 0.5, 1, u), ("Ni1", "Ni", 0, 0, 0, 0.6, u),
             ("Co1", "Co", 0, 0, 0, 0.2, u), ("Mn1", "Mn", 0, 0, 0, 0.2, u),
             ("O1", "O", 0, 0, 0.2413, 1, u)], gamma=120),
        # 2H 黒鉛 (P63/mmc)
        "Graphite": _cif(
            "Graphite", 2.464, 6.711, "P 63/m m c", 194,
            [("C1", "C", 0, 0, 0.25, 1, u), ("C2", "C", 0.333333, 0.666667, 0.25, 1, u)], gamma=120),
        # LiC6 (P6/mmm, AA 積層): Li 1a, C 6k... ここでは C 6l (1/3,0,1/2) 相当
        "LiC6": _cif(
            "LiC6", 4.305, 3.706, "P 6/m m m", 191,
            [("Li1", "Li", 0, 0, 0, 1, u), ("C1", "C", 0.333333, 0, 0.5, 1, u)], gamma=120),
        # LiC12 / LixC12 (段 2; P6/mmm, c ≈ 2 層): Bruker 参照と同じ取り方 (Li 1a, C 12n)
        "LiC12": _cif(
            "LiC12", 4.29, 7.03, "P 6/m m m", 191,
            [("Li1", "Li", 0, 0, 0, 1, u), ("C1", "C", 0, 0.333, 0.25, 1, u)], gamma=120),
        "LixC12": _cif(
            "LixC12", 4.27, 6.80, "P 6/m m m", 191,
            [("Li1", "Li", 0, 0, 0, 0.5, u), ("C1", "C", 0, 0.333, 0.25, 1, u)], gamma=120),
    }
    paths = {}
    for name, text in defs.items():
        p = out / f"{name}.cif"
        p.write_text(text, encoding="ascii")
        paths[name] = p
    return paths
