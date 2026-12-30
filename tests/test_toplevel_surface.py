"""トップレベル `tsumugin` の公開面に、サブパッケージの公開シンボルが載っているかの検査 (Issue #105)。

`import tsumugin` から見えない機能は grep しないと見つからず、「作る前に ① を検索する」規則が
効かない。M7 以降の `autorietveld` / `refine_loop` / `insitu` / `interop` は、足したときに
トップレベルへ載せ忘れたまま、どのテストも落ちなかった。

`test_layer_coverage.py` (① → ②③) と同じ設計で、載せないこと自体は禁じず**宣言させる**。
サブパッケージの `__all__` に名前を足すと、トップレベルへ載せるか、ここへ理由付きで書くかの
どちらかをするまで落ちる。
"""

from __future__ import annotations

import importlib
import pkgutil

import tsumugin

#: 理由 → 載せないシンボル。パッケージごとに書く。
#: ここに在るパッケージは `__all__` の**全シンボル**が「トップレベルに在る」か「下に在る」。
NOT_AT_TOP_LEVEL: dict[str, dict[str, tuple[str, ...]]] = {
    "autorietveld": {
        "同名の別クラス search.SearchConfig (多仮説木探索) が既にトップレベルに在る。"
        "レシピ探索側は tsumugin.autorietveld.SearchConfig で参照する": ("SearchConfig",),
        "run_auto_rietveld / run_recipe_search / calibrate_* が内部で使う部品。"
        "入口関数とその入出力型だけをトップレベルへ載せる": (
            "BoundHit",
            "BoxBound",
            "CANDIDATE_NAMES",
            "CorrelatedPair",
            "MultistartStart",
            "NONNEG_PROFILE_BOUNDS",
            "RefineProgressStub",
            "STANDARD_CELL_A",
            "WeakVariable",
            "build_calibration_recipe",
            "build_candidates",
            "build_resolution_recipe",
            "candidate_bic",
            "candidate_profiles",
            "cell_box_bounds",
            "check_bond_validity",
            "check_profile_physicality",
            "convergence_verdict",
            "correlated_pairs",
            "detect_bound_hits",
            "diagnostics_from_cov_data",
            "displacement_box_bounds",
            "generate_cell_scales",
            "outcome_tier",
            "profile_fwhm_min",
            "profile_total_fwhm",
            "rank_outcomes",
            "read_variable_values",
            "size_strain_box_bounds",
            "standard_reference_cif",
            "summarize_multistart",
            "summarize_search",
            "weak_variables",
        ),
        "指数付け済みピークから格子を解く数値部品。入口は refine_structure_cell": (
            "LatticeSolution",
            "cell_from_reciprocal_metric",
            "prealign_cell_from_structure",
            "reciprocal_metric_from_cell",
            "refine_cell_from_indexed_peaks",
            "refine_cell_robust",
            "solve_cell_from_dspacings",
            "two_theta_of_hkls",
        ),
        "吸収体補正の数値部品。HistogramSpec へ AbsorberLayer を渡せばエンジンが適用する": (
            "apply_absorption_correction",
            "mu_from_composition",
            "transmission_correction",
            "wavelength_to_energy_kev",
        ),
    },
    "refine_loop": {
        "規則ポリシーが返すアクションの語彙。一部だけ載せると語彙が割れ、RemovePhase は"
        "トップレベルに破壊的動詞を置かない規約 (test_m5_e2e) に触れるため、まとめて"
        "tsumugin.refine_loop で参照する": (
            "AddPhase",
            "AdjustBackground",
            "ModelAction",
            "ReleaseParams",
            "RemovePhase",
            "RestrictUiso",
            "ReviseStructure",
            "SafeAction",
            "SetAbsorption",
            "SetLimits",
            "SetMixedOccupancy",
            "Stop",
        ),
    },
    "insitu": {
        "同名の別クラス sequential.SequentialConfig (M2 の時系列基盤) が既にトップレベルに在る。"
        "run_sequential_rietveld へ渡すのは tsumugin.insitu.SequentialConfig": ("SequentialConfig",),
        "名前が一般的すぎて、トップレベルでは何の Cell / classify か分からない": (
            "Cell",
            "classify",
        ),
        "make_runner が backend 引数で包含する (こちらは GSAS 専用)": ("make_gsas_runner",),
        "run_sequential_rietveld / analyze_phase / repair_isolated が内部で使う部品": (
            "CONSTRAINT_MODES",
            "is_seed_pinned",
            "lattice_baseline",
            "phasespec_to_reference",
            "pseudo_variable_series",
            "transition_from_fractions",
        ),
    },
    "insitu.anchor": {
        "run_anchored_sequential が内部で使うアンカー抽出・区間分割・経路選定の部品": (
            "Anchor",
            "CrossoverChoice",
            "DetectionLimit",
            "DoseOutcome",
            "Segment",
            "SegmentPass",
            "anchor_confidence",
            "assemble_path",
            "build_segments",
            "extract_anchors",
            "frame_bic",
            "refine_segment_backward",
            "refine_segment_forward",
            "select_crossover",
        ),
    },
    "interop": {},
    "oed": {},
    "reference": {
        "identify_pattern が内部で使う部品と、その注入点の Protocol": (
            "ReferenceBackend",
            "RietveldRefiner",
            "filter_references",
            "refine_polymorphs",
            "subtract_known_phases",
        ),
        "形式別の読み取り・直列化の部品。UserCIFProvider / CachedReferenceProvider / load_* が使う": (
            "cif_to_reference_phases",
            "load_fxye",
            "parse_fxye",
            "parse_gsas_powder",
            "parse_xy",
            "reference_phase_from_dict",
            "reference_phase_to_dict",
        ),
    },
}

_M0_M6 = "M0〜M6 の公開面。#105 は M7 以降の載せ忘れを扱い、ここの部分欠落は個別に見ていない"

#: シンボル単位では見ないパッケージと、その理由。
NOT_CHECKED_PER_SYMBOL: dict[str, str] = {
    "absorption": _M0_M6,
    "backends": _M0_M6,
    "chem": _M0_M6,
    "evidence": _M0_M6,
    "export": _M0_M6,
    "joint": _M0_M6,
    "mem": _M0_M6,
    "model": _M0_M6,
    "mp": _M0_M6,
    "multistart": _M0_M6,
    "nested": _M0_M6,
    "operando": _M0_M6,
    "refinement": _M0_M6,
    "search": _M0_M6,
    "selection": _M0_M6,
    "sequential": _M0_M6,
    "store": _M0_M6,
    "mcp": "② 層。ツール本体は mcp 側の公開に留める (test_m5_e2e が固定)",
    "topas": "TOPAS の導入検査だけを公開する。精密化は make_runner(backend='topas') 等から選ぶ",
    "webui": "fastapi extra が前提の UI 入口。コア利用者のトップレベルには置かない",
    "workbench": "デスクトップ UI のセッション。解析機能ではなく操作系の入口",
}


def _public(package: str) -> list[str]:
    return list(importlib.import_module(f"tsumugin.{package}").__all__)


def _declared(package: str) -> list[str]:
    return [name for names in NOT_AT_TOP_LEVEL[package].values() for name in names]


def _packages_with_public_symbols() -> set[str]:
    """`__all__` に 1 つ以上の名前を持つサブパッケージ (入れ子を含む) を実際に列挙する。"""
    found = set()
    for info in pkgutil.walk_packages(tsumugin.__path__, "tsumugin."):
        if info.ispkg and getattr(importlib.import_module(info.name), "__all__", ()):
            found.add(info.name.removeprefix("tsumugin."))
    return found


def test_every_package_with_public_symbols_is_declared():
    """新しいサブパッケージを、トップレベルの扱いを決めないまま足せないこと。"""
    declared = set(NOT_AT_TOP_LEVEL) | set(NOT_CHECKED_PER_SYMBOL)
    assert not set(NOT_AT_TOP_LEVEL) & set(NOT_CHECKED_PER_SYMBOL)
    assert _packages_with_public_symbols() == declared


def test_every_public_symbol_is_at_top_level_or_declared():
    """公開シンボルが同一実体でトップレベルに在るか、載せない理由が宣言されていること。

    名前だけを見ない: 同名の別クラスがトップレベルに在ると「載っている」ように見える。
    """
    exported = set(tsumugin.__all__)
    missing = []
    for package in NOT_AT_TOP_LEVEL:
        module = importlib.import_module(f"tsumugin.{package}")
        declared = set(_declared(package))
        for name in _public(package):
            same = name in exported and getattr(tsumugin, name, None) is getattr(module, name)
            if not same and name not in declared:
                missing.append(f"{package}.{name}")
    assert not missing, (
        f"トップレベル tsumugin.__all__ に無く、載せない理由も宣言されていない: {missing}"
    )


def test_declared_exclusions_are_not_stale():
    """宣言した名前が実在し、二重に書かれておらず、実際に載っていないこと。"""
    exported = set(tsumugin.__all__)
    for package in NOT_AT_TOP_LEVEL:
        module = importlib.import_module(f"tsumugin.{package}")
        declared = _declared(package)
        assert len(declared) == len(set(declared)), f"{package}: 同じ名前を 2 回宣言している"
        assert set(declared) <= set(_public(package)), f"{package}: 実在しない名前の宣言がある"
        for name in declared:
            assert not (
                name in exported and getattr(tsumugin, name) is getattr(module, name)
            ), f"{package}.{name} はトップレベルに在る。宣言を消すこと"
