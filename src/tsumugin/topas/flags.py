"""段階解放フラグ → TOPAS 解放指示 (M12 T6) — 純関数。

`autorietveld.engine._apply_stage` の TOPAS 版。`autorietveld.recipe.build_recipe` が作る
**中立な宣言的フラグ**を受け取り、`TopasDocument` を「そのパラメータが解放された新しい文書」へ
純粋変換する。

**GSAS との意味論の違い**: GSAS の ``set_refinements`` は**置換**なので engine 側が per-atom の
累積マップを持つ必要があったが、TOPAS は毎回 INP を書き下すため**文書がそのまま状態**である。
`apply_stage` は前段の文書を受けて新しい文書を返す純関数で、累積は自然に表現される
(``freeze_others`` は「解放を落とした文書を作る」だけ)。

**値には触らない** (#218): 前段の精密化値は `topas.carry` が ``.out`` から読み戻して
`TopasDocument.carried_values` に載せ、描画時に宣言へ反映される。ここで新しく作る
パラメータ (``CS_L``/``Strain_L``/``Simple_Axial_Model``) に**名前を付ける**のはそのため —
無名の ``@`` は名前で戻す先が無く、次段で出発値へ黙って戻る。

**未対応フラグは黙って無視しない** (:class:`UnsupportedStageFlagError`)。無視すると
「段を適用したのに何も変わっていない」= CLAUDE.md の無言 no-op と同じ病理を招く。

**フラグの値も同じ** (#222): 名前だけ検めて値を真偽で読むと、``{"coords": 0}`` (GSAS では
最重元素だけ) が no-op 段に、``{"profile": ["W"]}`` が U,V,W 全解放に化ける。値は GSAS
(`autorietveld.engine._apply_stage`) と同じ意味で読むか、読めなければ理由付きで止める
(:func:`_value_problems`)。GSAS と**意図して**違えている点:

- ``hydrostatic_strain: false`` は ε の再凍結 (``cell: false`` と同じ読み)。GSAS は
  ``"hydrostatic_strain" in flags`` で読むので false でも解放する
- ``displacement`` が解放するのは**ゼロ点 ze** (TOPAS では試料変位と 2θ 方向に強く縮退する
  ので v1 はゼロ点のみ)。よって ``freeze_others`` で ze を残す名前は ``displacement`` であり、
  GSAS の ``profile``/``zero_offset`` (GSAS の Zero) ではない
- ``size_strain`` は TOF に張らない (角度分散のモデル)。GSAS は低分解能 CW 中性子を外す
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Mapping, Sequence

from ..autorietveld.model import (
    PREFERRED_ORIENTATION_MAX_ORDER,
    SPHERICAL_HARMONIC_ORIGINS,
    RefinementStage,
    atomic_number,
    element_rank_labels,
)
from ..errors import TsumuginError
from .instrument import toggle_tchz_declarations
from .inp import (
    DEFAULT_SCALE,
    Param,
    PhaseHistogramTerms,
    TopasDocument,
    TopasHistogram,
    TopasPhase,
    _site_slugs,
    _slug,
    beq_pool_name,
)

__all__ = [
    "FREEZE_KEEP_NAMES",
    "NOT_APPLICABLE_FLAGS",
    "HEAVY_COORDS",
    "SHARED_UISO",
    "drop_redundant_heavy_coords",
    "SUPPORTED_FLAGS",
    "UnsupportedStageFlagError",
    "apply_stage",
    "check_stage_flags",
    "po_line_key",
    "seed_fixed_values",
]


class UnsupportedStageFlagError(TsumuginError):
    """TOPAS バックエンドがまだ翻訳できない段階フラグを与えられたとき。

    **黙って無視しない**のが要点。無視すると「段を適用したのに何も解放されていない」段が
    rwp にも reverted にも現れないまま完走する (CLAUDE.md の無言 no-op と同型)。
    """


SUPPORTED_FLAGS: frozenset[str] = frozenset(
    {
        "background",
        "scale",
        "cell",
        "coords",
        "uiso",
        "occupancy",
        "size_strain",
        "displacement",
        "cell_displacement",
        "profile",
        "profile_lorentzian",
        "profile_asymmetry",
        "preferred_orientation",
        "absorption",
        "tof_profile",
        "hydrostatic_strain",
        "freeze_others",
        "restrict_d_min",
    }
)
"""現在翻訳できるフラグ。

``hydrostatic_strain`` は **joint 専用** — ヒストグラム間の温度差を per-xdd の格子オフセットで
吸収する量なので、単一ヒストグラムでは格子そのものと縮退する
(:func:`apply_stage` が明示的に失敗させる)。

``restrict_d_min`` は解放ではなく**その段だけのフィット範囲**で、engine が適用する
(`topas.fitrange`)。書いていない段は全域で回る = 累積しない。

:data:`NOT_APPLICABLE_FLAGS` は「GSAS には要るが TOPAS には**概念が無い**」フラグで、
受理せず理由付きで失敗させる。"""

#: TOPAS には対応物が無いフラグ → 理由。**黙って受理して no-op にしない**。
#:
#: 以前は ``phase_fraction_sum`` を受理して何もしていなかったが、それだと ③ から見て
#: 「相分率の拘束を掛けた」ことになってしまう。実際には TOPAS の相ごと ``scale`` が
#: 相分率そのもので、``MVW`` が重量分率を正規化して返すため拘束する対象が無い。
NOT_APPLICABLE_FLAGS: "dict[str, str]" = {
    "phase_fraction_sum": (
        "TOPAS では相ごとの `scale` が相分率そのもので、`MVW` が重量分率を正規化して返すため "
        "和=1 の拘束は存在しません (GSAS は per-histogram の HAP Scale を別々に持つので要る)。"
        "相分率は `scale` フラグで解放してください。"
    ),
}

#: 格子オフセットを張る軸。**角度には張らない** — 熱膨張の等方成分ではないうえ、
#: 90° 近傍では角度方向の微分がほぼ 0 でヘッシアンが特異になる (structure.py と同じ判断)。
_STRAIN_AXES = ("a", "b", "c")

#: 格子オフセットの箱 (±2%)。実データの温度差 (M7 T3 の 285 K) が生む歪みは 0.3% 程度なので
#: 物理的には十分広い。
#:
#: **±5% は実 tc.exe が異常終了する** (実測): TOPAS はセルが式で書かれていると hkl の d 範囲を
#: 箱の分だけ広げて評価するらしく、**波長の長い CW 中性子**では縮み側が ``d < λ/2`` を跨いで
#: ``Invalid d spacing encountered`` で落ちる (PbSO4 joint: λ=1.909 Å に対し観測の d_min は
#: λ/2 の 3% 上にしかない)。同じ INP でも X 線ヒストグラムに張った場合は完走するので、
#: 「式にすると落ちる」のではなく**箱が波長に対して広すぎる**のが原因である。
#: ±1%/±2% は実測で完走する。
_STRAIN_LIMIT = 0.02

#: TOF のピーク幅パラメータ接頭辞 (`instrument.tof_peak_type` が宣言する名前と対)。
_TOF_WIDTH_NAMES = ("tofw1", "tofw2")

#: 球面調和の既定次数 (GSAS 側 `engine._apply_stage` の `Pref.Ori.` 既定と揃える)。
_PO_DEFAULT_ORDER = 4


_PROFILE_NAMES = {"profile": ("u", "v", "w"), "profile_lorentzian": ("x", "y")}

#: GSAS の CW プロファイルのキー → TOPAS ``TCHZ_Peak_Type`` の名前。**ローレンツ項は名前が
#: 入れ替わる** (GSAS の X は 1/cosθ 項 = TOPAS の y、Y は tanθ 項 = x; `topas.instrument`)。
#: GSAS の Zero は TOPAS では ze (``displacement`` 段の担当)、SH/L は ``profile_asymmetry`` 段の
#: ``Simple_Axial_Model`` で、どちらもキー列からは解放しない (段の対応が崩れる)。
_GSAS_TO_TCHZ = {"U": "u", "V": "v", "W": "w", "X": "y", "Y": "x"}

#: 段フラグで解放しうる TCHZ の項 = `freeze_others` が凍結する項 (``z`` = ガウスの 1/cos²θ 項は
#: GSAS に対応物が無く、どの段も解放しない)。
_TCHZ_RELEASABLE = tuple(key for keys in _PROFILE_NAMES.values() for key in keys)

_AXIAL_MACRO = "Simple_Axial_Model("

#: 元素ランク (int) を読むフラグ (`model.element_rank_labels`)。
_RANK_FLAGS = ("coords", "uiso", "occupancy")

#: ``uiso`` 段で「解放する原子の ADP を 1 個に束ねる」値 (GSAS 経路は未実装で ValueError)。
SHARED_UISO = "shared"

#: ``coords`` の値: 散乱の強い (重い) 原子の座標だけを解放する (TopasAId の規則 R27)。
HEAVY_COORDS = "heavy"

#: 「重い」の下限 — 相の中で最大の原子番号に対する比。
HEAVY_Z_FRACTION = 0.5

#: ``displacement`` の写像で受け付ける GSAS のキー。試料の位置ずれ (反射の ``Shift``・透過の
#: ``DisplaceX``/``DisplaceY``) は v1 では一律にゼロ点 ze で近似する (以前からの扱い)。
#: ``Transparency`` (試料への侵入深さ) は別の物理なので受け付けない。
_DISPLACEMENT_KEYS = frozenset({"Shift", "DisplaceX", "DisplaceY"})

#: `freeze_others` に渡せる「凍結しない名前」— GSAS `engine._freeze_all` と同じ語彙 (#222)。
#:
#: ======================  ==================================================================
#: 名前                    TOPAS で残るもの (GSAS の組)
#: ======================  ==================================================================
#: ``cell``                格子
#: ``displacement``        ゼロ点 ze (TOPAS の ``displacement`` 段が解放するもの)
#: ``cell_displacement``   電池セルの入射面の変位 s₀ (``cl_h<i>_sd``; ``cell_layers`` のみ, GSAS に対応物なし)
#: ``profile``             TCHZ の u,v,w,x,y・``Simple_Axial_Model``・TOF の幅
#:                         (GSAS: U,V,W,X,Y,Zero,SH/L,alpha,beta,sig)
#: ``size_strain``         ``CS_L``/``Strain_L``・**選択配向** (GSAS: Size, Mustrain, Pref.Ori.)
#: ``atoms``               座標・占有率・beq と共有 prm の組
#: ``scale``/``background``  元から凍結しない (② の語彙にあるので受け付けるだけ)
#: ======================  ==================================================================
#:
#: **どの名前でも凍結しないもの** (GSAS と同じ): 背景・スケール・吸収・静水圧歪み ε。
FREEZE_KEEP_NAMES: frozenset[str] = frozenset(
    {"cell", "displacement", "cell_displacement", "profile", "size_strain", "atoms", "scale",
     "background"}
)

#: GSAS の keep 語彙のうち、TOPAS が理由付きで拒否する名前。
_REFUSED_KEEP_NAMES: "dict[str, str]" = {
    "zero_offset": (
        "GSAS の zero_offset (幅の項を凍らせてゼロ点だけ残す) に当たる段が TOPAS にはありません "
        "(zero_offset フラグも未対応)。TOPAS のゼロ点 ze は displacement 段が解放するので、"
        "残すなら displacement を指定してください"
    ),
}


def _set_refine(param: Param, refine: bool) -> Param:
    """参照式のパラメータは解放できない (対称拘束・共有の従属側)。"""
    if param.is_reference:
        return param
    return replace(param, refine=refine)


def free_cell_axes(phase: TopasPhase) -> "frozenset[str]":
    """独立に動かせる格子の軸 (従属軸 ``=Get(a);`` と特殊値に固定した角を除く)。

    ``free_cell_keys`` が空なら ``cell`` の非参照キー全部 (後方互換)。格子の解放と出発値の
    種付け (`engine._seed_cell`) が同じ規則を使う。
    """
    if phase.free_cell_keys:
        return frozenset(phase.free_cell_keys)
    return frozenset(k for k, v in phase.cell.items() if not v.is_reference)


def _release_cell(phase: TopasPhase, enable: bool) -> TopasPhase:
    free = free_cell_axes(phase)
    # 【`refine_cell=False` の相は格子段でも解放しない】 (#47): 相分率が 0 近傍の副相の格子は
    #   無拘束だと発散する。GSAS 経路の `_should_refine_cell` と同じく手動凍結が常に勝つ。
    enable = enable and phase.refine_cell
    cell = {
        key: _set_refine(param, enable and key in free) for key, param in phase.cell.items()
    }
    return phase.with_updates(cell=cell)


def _release_sites(
    phase: TopasPhase, *, coords: bool | None = None, beq: bool | None = None,
    occupancy: bool | None = None, only: "frozenset[str] | None" = None,
) -> TopasPhase:
    """``only`` を与えるとその原子だけを触る (元素ランクの段: 他の原子の解放は**そのまま**残す —
    GSAS の per-atom フラグも足すだけで落とさない)。"""
    sites = []
    for site in phase.sites:
        if only is not None and site.label not in only:
            sites.append(site)
            continue
        updates: dict[str, object] = {}
        if coords is not None:
            # 【サイト対称】: 特殊位置の成分 (鏡面上の y=1/4 など) や他軸と結束する成分を
            #   解放すると対称性が壊れる。`topas.symmetry` が対称操作から求めた自由軸だけを
            #   解放する (GSAS の GetCSxinel 相当)。判定できていない (空) なら触らない。
            #   `frozen_coord_labels` の原子も触らない (GSAS の coords 段と同じく除外)。
            for axis in ("x", "y", "z"):
                allowed = (
                    coords
                    and axis in site.free_coord_axes
                    and site.label not in phase.frozen_coord_labels
                )
                updates[axis] = _set_refine(getattr(site, axis), allowed)
        if beq is not None:
            # 【解放するのは解決済みの対象だけ】 (#189/#211): `beq_release_labels` が None なら
            #   全原子、() なら 0 原子。少数相の Uiso を凍結しないと発散して「幽霊相」に
            #   なる (#209)。
            updates["beq"] = _set_refine(site.beq, beq and phase.beq_released(site.label))
        if occupancy is not None:
            # 【全サイト一斉解放をしない】: 占有率はスケール因子と大域的に縮退するので、
            #   全部解放すると Rwp は下がるのに占有率が 1 を超える非物理解へ行ける
            #   (実 fluoroapatite で occ 0.68-2.24 を実測)。宣言されたサイトのみ。
            allowed = occupancy and site.label in phase.free_occupancy_labels
            updates["occupancy"] = _set_refine(site.occupancy, allowed)
        sites.append(site.with_updates(**updates))
    return phase.with_updates(sites=tuple(sites))


def _terms_for(hist: TopasHistogram, phase_name: str) -> PhaseHistogramTerms:
    return hist.phase_terms.get(phase_name, PhaseHistogramTerms())


def _apply_cell_strain(
    histograms: list[TopasHistogram], phases: Sequence[TopasPhase], enable: bool
) -> list[TopasHistogram]:
    """2 本目以降の各 xdd に格子オフセット ε を張る (先頭は基準として 0 固定)。"""
    out = list(histograms)
    for index, hist in enumerate(out):
        if index == 0:
            continue
        for phase in phases:
            terms = _terms_for(hist, phase.phase_name)
            stem = _slug(phase.phase_name)
            strain = dict(terms.cell_strain or {})
            for axis in _STRAIN_AXES:
                param = phase.cell.get(axis)
                # 従属軸 (``=Get(a);``) は独立軸に追随するので張らない (二重に張ると縮退)。
                if param is None or param.is_reference:
                    continue
                existing = strain.get(axis)
                if existing is not None:
                    strain[axis] = replace(existing, refine=enable)
                elif enable:
                    strain[axis] = Param(
                        0.0,
                        refine=True,
                        name=f"eps_{stem}_{axis}_h{index}",
                        minimum=-_STRAIN_LIMIT,
                        maximum=_STRAIN_LIMIT,
                    )
            hist = _with_terms(hist, phase.phase_name, terms.with_updates(cell_strain=strain))
        out[index] = hist
    return out


def _with_terms(
    hist: TopasHistogram, phase_name: str, terms: PhaseHistogramTerms
) -> TopasHistogram:
    merged = dict(hist.phase_terms)
    merged[phase_name] = terms
    return hist.with_updates(phase_terms=merged)


def _toggle_tof_widths(hist: TopasHistogram, enable: bool) -> TopasHistogram:
    """TOF ピーク幅 (``prm !tofw1…`` / ``!tofw2…``) の ``!`` を付け外しする。

    **宣言行だけを見る** — 同じ名前は ``pv_fwhm = tofw1… D_spacing + …`` の参照側にも
    現れるので、行全体を置換すると式が ``!tofw1…`` に化けて INP が壊れる (ゼロ点と同型)。
    """
    terms = dict(hist.phase_terms)
    for phase_name, term in terms.items():
        if not term.peak_type:
            continue
        lines = []
        for line in term.peak_type.splitlines():
            for name in _TOF_WIDTH_NAMES:
                if enable and line.startswith(f"prm !{name}"):
                    line = line.replace(f"prm !{name}", f"prm {name}", 1)
                elif not enable and line.startswith(f"prm {name}"):
                    line = line.replace(f"prm {name}", f"prm !{name}", 1)
            lines.append(line)
        terms[phase_name] = term.with_updates(peak_type="\n".join(lines))
    return hist.with_updates(phase_terms=terms)


def _toggle_profile_names(hist: TopasHistogram, keys: tuple[str, ...], enable: bool
                          ) -> TopasHistogram:
    """``TCHZ_Peak_Type`` 行の該当パラメータの ``!`` を付け外しして解放/凍結する。

    ピーク形状の行は **``str`` ブロック内** = `PhaseHistogramTerms.peak_type` にある
    (xdd 直下だと TOPAS が解決できないため)。

    **宣言 (マクロ引数の ``名前,``) だけを書き換える** (#291): ``w`` の値には幅² ≥ 0 の下限式
    (`topas.instrument._tchz_gaussian_floor`) が付き、その式は u, v, z を名前で参照する。行の
    全出現を置換すると式中の参照が ``!pku…`` に化けて INP が壊れる。

    **実測の装置分解能で固定したヒストグラムは解放しない** (`TopasHistogram.fixed_profile`)。
    """
    if enable and hist.fixed_profile:
        return hist
    terms = dict(hist.phase_terms)
    for phase_name, term in terms.items():
        if not term.peak_type:
            continue
        terms[phase_name] = term.with_updates(
            peak_type=toggle_tchz_declarations(term.peak_type, keys, enable)
        )
    return hist.with_updates(phase_terms=terms)


def _toggle_named(hist: TopasHistogram, prefix: str, enable: bool) -> TopasHistogram:
    """``prm !ze0 …`` のような**宣言行**の ``!`` を付け外しする。

    【宣言行だけを見る】: 同じ名前は参照側にも現れる (``th2_offset = ze0;``)。行全体を
    対象に置換すると参照式が ``= !ze0;`` に化けて INP が壊れる。TOPAS で ``!`` が意味を
    持つのは宣言のときだけなので、``prm`` で始まる行に限定する。
    """
    preamble = []
    for line in hist.preamble:
        stripped = line.lstrip()
        if stripped.startswith(f"prm !{prefix}") and enable:
            line = line.replace(f"prm !{prefix}", f"prm {prefix}", 1)
        elif stripped.startswith(f"prm {prefix}") and not enable:
            line = line.replace(f"prm {prefix}", f"prm !{prefix}", 1)
        preamble.append(line)
    return hist.with_updates(preamble=tuple(preamble))


def _toggle_axial(hist: TopasHistogram, enable: bool) -> TopasHistogram:
    """``Simple_Axial_Model(axial_h0, …)`` の名前に ``!`` を付け外しする (凍結/解放)。"""
    frozen = f"{_AXIAL_MACRO}!"
    preamble = []
    for line in hist.preamble:
        if enable and line.startswith(frozen):
            line = line.replace(frozen, _AXIAL_MACRO, 1)
        elif not enable and line.startswith(_AXIAL_MACRO) and not line.startswith(frozen):
            line = line.replace(_AXIAL_MACRO, frozen, 1)
        preamble.append(line)
    return hist.with_updates(preamble=tuple(preamble))


def _freeze_size_strain(hist: TopasHistogram) -> TopasHistogram:
    terms = {}
    for phase_name, term in hist.phase_terms.items():
        updates = {
            key: replace(param, refine=False)
            for key in ("size_lorentzian", "strain_lorentzian")
            if (param := getattr(term, key)) is not None
        }
        terms[phase_name] = term.with_updates(**updates) if updates else term
    return hist.with_updates(phase_terms=terms)


def _freeze_others(
    phases: "list[TopasPhase]",
    histograms: "list[TopasHistogram]",
    keep: "frozenset[str]",
    stage_label: str,
) -> "tuple[list[TopasPhase], list[TopasHistogram]]":
    """累積した解放を一旦落とす (``keep`` の組は残す) — GSAS `engine._freeze_all` と同じ範囲。

    組と名前の対応は :data:`FREEZE_KEEP_NAMES`。背景・スケール・吸収・静水圧歪みは GSAS と
    同じく凍結しない (以前の TOPAS は ε を凍結し、ze・プロファイル・サイズ/歪みを漏らしていた)。
    """
    if "cell" not in keep:
        phases = [_release_cell(p, False) for p in phases]
    if "atoms" not in keep:
        phases = [
            _release_sites(p, coords=False, beq=False, occupancy=False).with_updates(
                release_occupancy_groups=False, release_beq_groups=False
            )
            for p in phases
        ]
    if "displacement" not in keep:
        histograms = [_toggle_named(h, "ze", False) for h in histograms]
    if "profile" not in keep:
        histograms = [
            _toggle_axial(
                _toggle_tof_widths(_toggle_profile_names(h, _TCHZ_RELEASABLE, False), False),
                False,
            )
            for h in histograms
        ]
    if "size_strain" not in keep:
        histograms = [
            _toggle_preferred_orientation(_freeze_size_strain(h), False, stage_label)
            for h in histograms
        ]
    return phases, histograms


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _str_list(value: object) -> bool:
    return isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value)


def _value_problems(flags: "Mapping[str, object]", n_histograms: int) -> "list[str]":
    """値を GSAS と同じ意味で読めないフラグの説明 (空なら全部読める)。

    **真偽として読まない**のが要点 (#222)。GSAS は多くのフラグを ``"x" in flags`` で読むので
    ``false`` でも**解放する**。TOPAS でそれを「解放しない」と読むと同じ段が別の手順に
    なるので、``false`` に意味が無いフラグは段から外すよう求める。
    """
    problems: list[str] = []

    def bad(name: str, why: str) -> None:
        problems.append(f"{name}={flags[name]!r}: {why}")

    drop_false = "GSAS は false でも解放と読む (`\"{0}\" in flags`) ため意味が食い違います。解放しないなら段から {0} を外してください"
    for name, value in flags.items():
        if name not in SUPPORTED_FLAGS:
            continue
        if name in _RANK_FLAGS:
            if value is True or _is_int(value) or (name == "uiso" and value == SHARED_UISO) or (
                name == "coords" and value == HEAVY_COORDS
            ):
                continue
            if value is False:
                bad(name, drop_false.format(name) + " (GSAS は全原子を解放します)")
            else:
                bad(
                    name,
                    "bool true (全解放) か int (重い方から N 番目の元素) だけを読めます"
                    f" (uiso は {SHARED_UISO!r} = 全原子で 1 つ、coords は {HEAVY_COORDS!r} = 重い原子だけ、"
                    "も読めます。heavy_first/by_element/"
                    "individual は展開が未実装の宣言値で、GSAS も ValueError で止めます)",
                )
        elif name in ("scale", "cell", "hydrostatic_strain", "cell_displacement"):
            if not isinstance(value, bool):
                bad(name, "bool だけを読めます")
        elif name in ("absorption", "profile_asymmetry", "tof_profile"):
            if value is True:
                continue
            if value is False:
                bad(name, drop_false.format(name))
            else:
                bad(name, "true だけを読めます (GSAS のキー列は TOPAS の項へ写す表がありません)")
        elif name == "profile":
            if value is True:
                continue
            if value is False:
                bad(name, drop_false.format(name) + " (GSAS は U,V,W を解放します)")
                continue
            if isinstance(value, Mapping):
                # ヒストグラム別の指定 (TOPAS だけ): joint では X 線は W だけ・中性子は U,V,W、の
                # ように放射源で始める項が違う (`recipe._simple_profile_flags`)。
                outside = [k for k in value if not _is_int(k) or not 0 <= k < n_histograms]
                if not value or outside:
                    bad(name, f"写像のキーは 0..{n_histograms - 1} のヒストグラム番号です")
                    continue
                key_lists = list(value.values())
            else:
                key_lists = [value]
            if not all(_str_list(keys) and keys for keys in key_lists):
                bad(name, "true か GSAS のキー (U,V,W,X,Y) の非空の列か {番号: 列} だけを読めます")
                continue
            unknown = {key for keys in key_lists for key in keys} - set(_GSAS_TO_TCHZ)
            if unknown:
                bad(
                    name,
                    f"TOPAS の TCHZ へ写せないキー {sorted(unknown)} が"
                    " あります (Zero は displacement 段の ze、SH/L は profile_asymmetry 段が担当)",
                )
        elif name == "profile_lorentzian":
            if isinstance(value, bool):
                continue  # GSAS も ``flags.get`` の真偽で読む (false = 解放しない)
            if not (_str_list(value) and value) or set(value) - {"X", "Y"}:
                bad(
                    name,
                    "bool か ['X','Y'] の非空部分集合だけを読めます (Zero は TOPAS では"
                    " displacement 段の ze が担当し、ローレンツ段からは解放しません)",
                )
        elif name == "size_strain":
            if value is True or value == "isotropic":
                continue
            if value is False:
                bad(name, drop_false.format(name))
            elif value in ("uniaxial", "generalized"):
                bad(name, "異方性の微小歪みは TOPAS 版が未翻訳です (等方の CS_L/Strain_L だけ)")
            else:
                bad(name, "true か 'isotropic' だけを読めます (GSAS は語彙外を黙って等方にします)")
        elif name == "preferred_orientation":
            if _is_int(value) and value > PREFERRED_ORIENTATION_MAX_ORDER and value % 2 == 0:
                bad(
                    name,
                    f"球面調和の次数 {value} は tc.exe が受け付けません (次数は {PREFERRED_ORIENTATION_MAX_ORDER} まで)。"
                    " TOPAS 7 は 10 以上で異常終了します (実測: m-3m・m-3・4/mmm・6/mmm・-1 の"
                    f" いずれも)。{PREFERRED_ORIENTATION_MAX_ORDER} 以下の偶数を指定してください",
                )
                continue
            if value is True or (_is_int(value) and value >= 2 and value % 2 == 0):
                continue
            if value == 1 and _is_int(value):
                bad(
                    name,
                    "1 は GSAS では March-Dollase ですが、TOPAS の PO は hkl 方向を要求し中立フラグは"
                    " それを運ばないため張れません (球面調和の偶数次数を指定してください)",
                )
            elif _is_int(value) and value > 1:
                bad(name, "球面調和の次数は偶数です")
            else:
                bad(name, "true か球面調和の偶数次数 (>= 2) だけを読めます")
        elif name == "displacement":
            if value is True:
                continue
            if not isinstance(value, Mapping):
                bad(name, "true か {ヒストグラム番号: [キー…]} の写像だけを読めます")
                continue
            for index, keys in value.items():
                if not _is_int(index) or not 0 <= index < n_histograms:
                    bad(name, f"ヒストグラム番号 {index!r} がありません (0..{n_histograms - 1})")
                elif not _str_list(keys):
                    bad(name, f"ヒストグラム {index} のキーが文字列の列ではありません: {keys!r}")
                elif set(keys) - _DISPLACEMENT_KEYS:
                    bad(
                        name,
                        f"TOPAS のゼロ点 ze で近似できないキー {sorted(set(keys) - _DISPLACEMENT_KEYS)}"
                        " があります",
                    )
        elif name == "restrict_d_min":
            if not (_is_int(value) or isinstance(value, float)) or not 0.1 <= value <= 100.0:
                bad(name, "0.1 から 100 の d [Å] だけを読めます (この d より長い反射だけで合わせる)")
        elif name == "background":
            if value is True:
                continue
            if not isinstance(value, Mapping):
                bad(name, "true か {'coeffs': int, 'by_index': {番号: int}} だけを読めます")
                continue
            extra = sorted(set(value) - {"coeffs", "by_index"})
            if extra:
                bad(
                    name,
                    f"読めないキー {extra} があります (TOPAS の bkg は Chebyshev 固定で type を"
                    " 選べません)",
                )
            if "coeffs" in value and not (_is_int(value["coeffs"]) and value["coeffs"] >= 1):
                bad(name, "coeffs は 1 以上の int です")
            by_index = value.get("by_index", {})
            if not isinstance(by_index, Mapping):
                bad(name, "by_index は {ヒストグラム番号: int} の写像です")
                continue
            for index, count in by_index.items():
                if not _is_int(index) or not 0 <= index < n_histograms:
                    bad(name, f"by_index のヒストグラム番号 {index!r} がありません")
                elif not (_is_int(count) and count >= 1):
                    bad(name, f"by_index[{index}] は 1 以上の int です")
        elif name == "freeze_others":
            if isinstance(value, bool):
                continue
            if not _str_list(value):
                bad(
                    name,
                    "bool か凍結しない名前 (str) の列だけを読めます (GSAS は裸の文字列を"
                    "「何も残さない」へ縮退します)",
                )
            elif not value:
                bad(
                    name,
                    "空の列です。GSAS はこれを「凍結しない」と読み、「何も残さず全部凍結」の逆に"
                    "なります — その意味なら true を指定してください",
                )
            else:
                for keep in value:
                    if keep in _REFUSED_KEEP_NAMES:
                        bad(name, f"{keep}: {_REFUSED_KEEP_NAMES[keep]}")
                unknown = sorted(set(value) - FREEZE_KEEP_NAMES - set(_REFUSED_KEEP_NAMES))
                if unknown:
                    bad(name, f"未知の名前 {unknown} (残せる名前: {sorted(FREEZE_KEEP_NAMES)})")
    return problems


def _rank_candidates(phase: TopasPhase, flag: str) -> "list[str]":
    """元素ランクを数える解放候補 (GSAS `_update_atom_flags` が `_element_rank_labels` に渡す列)。"""
    if flag == "coords":
        return [
            s.label for s in phase.sites
            if s.free_coord_axes and s.label not in phase.frozen_coord_labels
        ]
    if flag == "uiso":
        return [s.label for s in phase.sites if phase.beq_released(s.label)]
    grouped = {label for group in _shared_groups(phase, flag) for label in group}
    return [
        s.label for s in phase.sites
        if s.label in phase.free_occupancy_labels or s.label in grouped
    ]


def _shared_groups(phase: TopasPhase, flag: str) -> "tuple[tuple[str, ...], ...]":
    """その段で**全員まとめてしか解放できない**原子の組 (共有 prm の組)。"""
    if flag == "coords":
        return phase.position_groups
    if flag == "uiso":
        return tuple(g for g in phase.beq_equiv_groups if g and phase.beq_released(g[0]))
    return (
        *phase.mixed_occupancy_groups,
        *phase.occupancy_equiv_groups,
        *phase.occupancy_parent_sum_groups,
    )


_GROUP_SWITCH = {"uiso": "release_beq_groups", "occupancy": "release_occupancy_groups"}
_SITE_KIND = {"coords": "coords", "uiso": "beq", "occupancy": "occupancy"}


def _pool_beq(phase: TopasPhase) -> TopasPhase:
    """解放対象の原子の beq を 1 個の共有 ``prm`` にして解放する (``uiso: "shared"``)。

    出発値は中央値 — 先頭の原子だけから採ると、その原子の CIF の値がおかしいとき全員が巻き込まれる。
    解放対象が無い相 (全凍結) は触らない。
    """
    labels = tuple(site.label for site in phase.sites if phase.beq_released(site.label))
    if not labels:
        return phase
    values = sorted(site.beq.value for site in phase.sites if site.label in labels)
    start = values[len(values) // 2]
    sites = tuple(
        site.with_updates(beq=replace(site.beq, value=start, refine=False))
        if site.label in labels and not site.beq.is_reference else site
        for site in phase.sites
    )
    return phase.with_updates(sites=sites, beq_pool=labels, release_beq_groups=True)


def _dissolve_beq_pool(
    phase: TopasPhase, carried: "Mapping[str, float]"
) -> "tuple[TopasPhase, frozenset[str]]":
    """共有 beq をサイト (と等値の組) へ配り直す。``(相, 捨てる持ち越し名)``。

    共有値は組の名前で持ち越されている (#218) ので、配らないとサイトは CIF の値から始まり
    共有段の結果が捨てられる。サイト側に古い持ち越し値があればそれも捨てる (共有値に勝たせない)。
    """
    if not phase.beq_pool:
        return phase, frozenset()
    pool = set(phase.beq_pool)
    name = beq_pool_name(phase.phase_name)
    stem, slugs = _slug(phase.phase_name), _site_slugs(phase)
    stale = {name} | {f"{stem}_{slugs[label]}_beq" for label in pool} | {
        f"{stem}_beq_g{gi}" for gi, group in enumerate(phase.beq_equiv_groups) if pool & set(group)
    }
    sites = tuple(
        site.with_updates(beq=replace(site.beq, value=float(carried.get(name, site.beq.value))))
        if site.label in pool and not site.beq.is_reference else site
        for site in phase.sites
    )
    return (
        phase.with_updates(sites=sites, beq_pool=(), release_beq_groups=False), frozenset(stale)
    )


def _heavy_coord_labels(phase: TopasPhase) -> "frozenset[str]":
    """``coords: "heavy"`` が解放する原子 — 原子番号が相の最大の半分以上で、自由軸を持つもの。

    最大は**相の全原子**から採る (対称で固定された重原子を外すと、軽い原子が「重い」に化ける)。
    同じ位置を共有する組は 1 人でも該当すれば全員 (位置は 1 つしか無い)。
    """
    z = {s.label: atomic_number(s.element) for s in phase.sites}
    floor = HEAVY_Z_FRACTION * max(z.values(), default=0)
    chosen = {label for label, number in z.items() if number and number >= floor}
    for group in phase.position_groups:
        if chosen & set(group):
            chosen |= set(group)
    return frozenset(chosen & set(_rank_candidates(phase, "coords")))


def drop_redundant_heavy_coords(
    stages: "Sequence[RefinementStage]", phases: "Sequence[TopasPhase]"
) -> "tuple[RefinementStage, ...]":
    """重い原子と残りに分けられない構造で、``coords: "heavy"`` の段を落とす。

    重い原子に自由な座標が無い (何も動かない) か、自由な原子が全員重い側 (次の ``coords: true`` と
    同じ段) なら、段は何も足さない。後に ``coords: true`` の段が無い・他のフラグも運ぶ段は残す。
    """
    heavy = [_heavy_coord_labels(p) for p in phases]
    everyone = [set(_rank_candidates(p, "coords")) for p in phases]
    if any(heavy) and any(h != e for h, e in zip(heavy, everyone)):
        return tuple(stages)
    return tuple(
        stage for i, stage in enumerate(stages)
        if stage.flags.get("coords") != HEAVY_COORDS
        or set(stage.flags) - {"coords", "restrict_d_min"}
        or not any(later.flags.get("coords") is True for later in stages[i + 1:])
    )


def _release_atoms(
    phase: TopasPhase, flag: str, value: object, stage_label: str
) -> TopasPhase:
    """``coords``/``uiso``/``occupancy`` 段。``value`` は True (全解放) か int (元素ランク)。

    元素ランクは GSAS と同じく**その段の解放候補の中で**重い方から数える
    (`model.element_rank_labels` を両エンジンで共有)。共有 prm の組 (混合占有・等値の beq・
    座標の組) は全員まとめてしか解放できないので、ランクが組を割るなら止める (GSAS も Uiso の組の
    部分解放は `InvalidPhaseSpecError`)。
    """
    if flag == "uiso" and value == SHARED_UISO:
        return _pool_beq(phase)
    if flag == "coords" and value == HEAVY_COORDS:
        return _release_sites(phase, coords=True, only=_heavy_coord_labels(phase))
    kind = _SITE_KIND[flag]
    switch = _GROUP_SWITCH.get(flag)
    if value is True:
        out = _release_sites(phase, **{kind: True})
        return out.with_updates(**{switch: True}) if switch else out
    chosen = frozenset(
        element_rank_labels(
            {s.label: s.element for s in phase.sites}, _rank_candidates(phase, flag), value
        )
    )
    inside, outside = [], []
    for group in _shared_groups(phase, flag):
        hit = chosen & set(group)
        if hit and hit != set(group):
            raise UnsupportedStageFlagError(
                f"(段 '{stage_label}') {flag}={value!r} は共有 prm の組 {list(group)} の一部"
                f" {sorted(hit)} だけを選びます。組は全員まとめてしか解放できないため、黙って"
                "全員/0 人にせず停止します (組の原子が同じ元素になるランクを選んでください)"
            )
        (inside if hit else outside).append(group)
    out = _release_sites(phase, **{kind: True}, only=chosen)
    if switch and inside:
        if outside and not getattr(phase, switch):
            # 組の解放は相ごとに 1 つのスイッチなので、ランクの外の組まで一緒に解放してしまう。
            raise UnsupportedStageFlagError(
                f"(段 '{stage_label}') {flag}={value!r} は共有 prm の組 {inside} を解放し"
                f" {outside} を解放しない段ですが、TOPAS 版は組の解放を相ごとに一括で"
                "切り替えるため表せません"
            )
        out = out.with_updates(**{switch: True})
    return out


def check_stage_flags(stage: RefinementStage, n_histograms: int) -> None:
    """段のフラグの**名前と値**を、文書に触らずに検める (精密化の前に段列全体へ掛ける)。

    名前と値だけで決まる誤り (未知・概念が無い・GSAS と同じ意味で読めない値) は、段のループの
    中で投げると「その段だけ rwp=inf → revert」に吸われ、残りの段は回って完走してしまう。
    engine/backends はこれを精密化の前に段列全体へ掛けて**入力の誤りとして**止める
    (`structure.check_phase_spec_supported` と同じ位置づけ)。文書に依存する誤り (単一
    ヒストグラムの静水圧歪みなど) は `apply_stage` が段の中で投げる。

    :raises UnsupportedStageFlagError: 上記のとき (1 回でまとめて報告する)
    """
    flags = stage.flags
    # 【1 回でまとめて報告する】: 「概念が無い」「未知」「値が読めない」を別々に投げると、
    #   全部入った段で 1 つ直すたびに実データの精密化をやり直す羽目になる (③ から見て往復が増える)。
    inapplicable = sorted(set(flags) & set(NOT_APPLICABLE_FLAGS))
    unknown = sorted(set(flags) - SUPPORTED_FLAGS - set(NOT_APPLICABLE_FLAGS))
    bad_values = _value_problems(flags, n_histograms)
    if not (inapplicable or unknown or bad_values):
        return
    parts: list[str] = []
    if inapplicable:
        reasons = " / ".join(NOT_APPLICABLE_FLAGS[name] for name in inapplicable)
        parts.append(f"TOPAS に対応物が無い段階フラグです: {inapplicable}。{reasons}")
    if unknown:
        parts.append(
            f"TOPAS バックエンドが未対応の段階フラグです: {unknown}。"
            "黙って無視すると「解放されていない段」が完走してしまうため停止します。"
        )
    if bad_values:
        parts.append(
            "GSAS と同じ意味で読めない値です (真偽として読むと別の手順に化けるため停止します): "
            + " / ".join(bad_values)
        )
    raise UnsupportedStageFlagError(f"(段 '{stage.label}') " + " ".join(parts))


def apply_stage(
    doc: TopasDocument,
    stage: RefinementStage,
    *,
    skip_cell_phases: "frozenset[str]" = frozenset(),
) -> TopasDocument:
    """段階フラグを適用した新しい文書を返す (純粋変換)。

    :param skip_cell_phases: この段の ``cell`` フラグを**適用しない**相名 (分率連動の自動凍結,
        `engine._auto_frozen_cells`)。格子を落とすのではなく触らない — 前の段で解放済みなら
        解放のまま (GSAS の格子段は ``Cell: True`` を立てないだけで、落としはしない)
    :raises UnsupportedStageFlagError: 未翻訳のフラグ、または GSAS と同じ意味で読めない値が
        含まれるとき (:func:`check_stage_flags`)
    """
    flags = dict(stage.flags)
    phases = list(doc.phases)
    histograms = list(doc.histograms)
    check_stage_flags(stage, len(histograms))

    keep = flags.get("freeze_others", False)
    if keep:
        # 累積解放を一旦落とす。TOPAS では「解放を落とした文書を作る」だけで表現できる。
        phases, histograms = _freeze_others(
            phases, histograms,
            frozenset(keep) if isinstance(keep, (list, tuple)) else frozenset(),
            stage.label,
        )

    if "background" in flags:
        spec = flags["background"]
        default = int(spec.get("coeffs", 6)) if isinstance(spec, Mapping) else 6
        by_index = spec.get("by_index", {}) if isinstance(spec, Mapping) else {}
        histograms = [
            h.with_updates(
                background=Param(0.0, refine=True),
                background_coeffs=int(by_index.get(i, default)),
            )
            for i, h in enumerate(histograms)
        ]

    if flags.get("scale"):
        for i, hist in enumerate(histograms):
            for phase in phases:
                terms = _terms_for(hist, phase.phase_name)
                current = terms.scale or Param(DEFAULT_SCALE)
                hist = _with_terms(
                    hist, phase.phase_name,
                    terms.with_updates(scale=replace(current, refine=True)),
                )
            histograms[i] = hist

    if "cell" in flags:
        phases = [
            p if p.phase_name in skip_cell_phases else _release_cell(p, bool(flags["cell"]))
            for p in phases
        ]

    if "hydrostatic_strain" in flags:
        enable = bool(flags["hydrostatic_strain"])
        if enable and len(histograms) < 2:
            # 【縮退】: 単一ヒストグラムでは ε と格子が同じ方向を向く。黙って no-op に
            #   すると「段を適用したのに何も解放されていない」段が完走する。
            raise UnsupportedStageFlagError(
                f"hydrostatic_strain は joint (複数ヒストグラム) 専用です (段 '{stage.label}')。"
                "単一ヒストグラムでは格子そのものと縮退するため張れません。"
            )
        histograms = _apply_cell_strain(histograms, phases, enable)

    # 共有 prm (混合占有サイトの等値 beq・占有率の組) も同じ段で解放する。参照式のサイト側は
    # 触れないので、ここを忘れると「uiso 段が何も解放しない」になる。
    carried_values = doc.carried_values
    if "uiso" in flags:
        dissolved = [_dissolve_beq_pool(p, carried_values) for p in phases]
        phases = [phase for phase, _ in dissolved]
        stale = frozenset().union(*(names for _, names in dissolved))
        if stale:
            carried_values = {k: v for k, v in carried_values.items() if k not in stale}
    for flag in _RANK_FLAGS:
        if flag in flags:
            phases = [_release_atoms(p, flag, flags[flag], stage.label) for p in phases]

    if flags.get("size_strain"):
        # 【TOF には張らない — 飛ばすのではなくモデルが違う】: ``CS_L``/``Strain_L`` は
        #   ``lor_fwhm = 0.1 Rad Lam / (Cos(Th) CS)`` と ``lor_fwhm = MS Tan(Th)`` = **波長と
        #   Bragg 角で書かれた角度分散のモデル**で、TOF (x 軸が時間) には対応物が無い。
        #   実 tc.exe は ``Negative FWHM encountered`` で**異常終了する** (TOF を 1 本混ぜる
        #   だけで落ち、X 線だけなら完走することを実測)。TOF で同じ物理を担うのは幅の
        #   d/d² 項 (``tof_profile``) である — 微小歪みは Δd/d 一定 → FWHM ∝ d、
        #   結晶子サイズは Δd ∝ d² → FWHM ∝ d²。
        if all(hist.is_tof for hist in histograms):
            raise UnsupportedStageFlagError(
                f"size_strain を張れるヒストグラムがありません (段 '{stage.label}')。"
                "``CS_L``/``Strain_L`` は角度分散のモデルなので TOF には当てられません "
                "(実 tc.exe は Negative FWHM で異常終了する)。TOF の粒径/微小歪みは "
                "``tof_profile`` (幅の d/d² 項) が担います。"
            )
        # 【TCHZ と同時に解放しない】: ``Strain_L`` は x·tanθ、``CS_L`` は y/cosθ と**同じ式**なので、
        #   両方を解放すると和だけが決まり個々の値は決まらない (実 PbSO4: 相関 ±100%・CS_L
        #   396±436 nm)。サイズ/歪みを載せるヒストグラムの TCHZ は固定する。装置分解能を実測で
        #   与えた (`fixed_profile`) ヒストグラムがあるときは**そこだけ**に張る — 残りは TCHZ が
        #   広がりの全部を担う。無いときは今の値で固定する (値は装置分解能ではないので、サイズは
        #   「その幅を超えた分」でしかない — engine が警告する)。
        resolved = [hist.fixed_profile and not hist.is_tof for hist in histograms]
        for i, hist in enumerate(histograms):
            if hist.is_tof or (any(resolved) and not resolved[i]):
                continue
            hist = _toggle_profile_names(hist, _TCHZ_RELEASABLE, False)
            for phase in phases:
                terms = _terms_for(hist, phase.phase_name)
                stem = _slug(phase.phase_name)
                # 【固定したサイズは解放しない】 (#249): size と microstrain が縮退する系で size を
                #   固定し、microstrain だけを解放する (`seed_fixed_values` が固定値で張った CS_L)。
                fixed_size = phase.fixed_crystallite_size_nm is not None
                # 【名前を付ける】: 無名の ``@`` は次段へ値を持ち越せない (#218)。名前は
                #   相 × ヒストグラムで一意に (TOPAS のパラメータ名は大域)。
                hist = _with_terms(
                    hist, phase.phase_name,
                    terms.with_updates(
                        size_lorentzian=Param(
                            (terms.size_lorentzian or Param(200.0)).value,
                            refine=not fixed_size,
                            name=f"csl_{stem}_h{i}",
                        ),
                        strain_lorentzian=Param(
                            (terms.strain_lorentzian or Param(0.01)).value,
                            refine=True,
                            name=f"strl_{stem}_h{i}",
                        ),
                    ),
                )
            histograms[i] = hist

    if "displacement" in flags:
        # GSAS の "Shift"/"DisplaceX" に相当。TOPAS ではゼロ点 (ZE) と試料変位が別物だが、
        # v1 はゼロ点のみを解放する (両方同時は 2θ 方向で強く縮退するため)。
        # 写像なら GSAS と同じく**番号のヒストグラムだけ** (以前は全部を解放していた)。
        mapping = flags["displacement"]
        targets = (
            set(range(len(histograms))) if mapping is True
            else {index for index, keys in mapping.items() if keys}  # type: ignore[union-attr]
        )
        histograms = [
            _toggle_named(h, "ze", True) if i in targets else h for i, h in enumerate(histograms)
        ]

    for flag, defaults in _PROFILE_NAMES.items():
        value = flags.get(flag)
        if value:
            # キー列なら**その項だけ** (GSAS は列をそのまま Instrument Parameters へ渡す)。
            # 写像なら番号のヒストグラムだけ (書かれていないものには触らない)。
            for i, hist in enumerate(histograms):
                wanted = value.get(i, ()) if isinstance(value, Mapping) else value
                keys = (
                    tuple(_GSAS_TO_TCHZ[k] for k in wanted)
                    if isinstance(wanted, (list, tuple)) else defaults
                )
                histograms[i] = _toggle_profile_names(hist, keys, True)

    if flags.get("profile_asymmetry"):
        # 【名前を付ける】: 無名の ``@`` は次段へ値を持ち越せない (#218)。
        # 【既にあれば解放し直す】: `freeze_others` が ``!`` を付けた行を「既にある」として
        #   据え置くと二度と動かない (選択配向と同じ罠)。
        # 【実測の軸発散は動かさない】: 既にある行は装置の値 (`instrument_profile`)。
        histograms = [
            h
            if h.fixed_axial
            else _toggle_axial(h, True)
            if any(line.startswith(_AXIAL_MACRO) for line in h.preamble)
            else h.with_updates(preamble=(*h.preamble, f"{_AXIAL_MACRO}axial_h{i}, 5.0)"))
            for i, h in enumerate(histograms)
        ]

    if flags.get("tof_profile"):
        # TOF の d 依存幅 (GSAS の sig-1/sig-2 相当)。装置プロファイルは較正済みなので
        # 既定レシピには載せず、近似 instprm を実測へ寄せたいときの opt-in 段にする
        # (GSAS 経路 T4 と同じ教訓)。CW ヒストグラムには当てない (混在 joint がありうる)。
        histograms = [
            _toggle_tof_widths(h, True) if h.is_tof else h for h in histograms
        ]

    if "preferred_orientation" in flags:
        histograms = _apply_preferred_orientation(
            histograms, phases, flags["preferred_orientation"], stage.label
        )

    shared = tuple(doc.shared_params)
    if keep and "cell_displacement" not in (keep if isinstance(keep, (list, tuple)) else ()):
        shared = _toggle_cell_displacement(shared, False)
    if "cell_displacement" in flags:
        if flags["cell_displacement"] and not any(
            p.name and _CELL_DISPLACEMENT.fullmatch(p.name) and p.name not in doc.fixed_cell_displacements
            for p in shared
        ):
            raise UnsupportedStageFlagError(
                f"cell_displacement 段 (段 '{stage.label}') が解放する入射面の変位がありません — "
                "cell_layers を持つヒストグラムが無い、または全スタックが s₀ を固定 (refine_displacement=false) "
                "していると何も解放しない (無言 no-op) ため止めます"
            )
        shared = _toggle_cell_displacement(
            shared, bool(flags["cell_displacement"]), fixed=doc.fixed_cell_displacements
        )
    if flags.get("absorption"):
        histograms, shared = _apply_absorption(histograms, phases, shared, stage.label)


    return doc.with_updates(
        phases=tuple(phases), histograms=tuple(histograms), shared_params=shared,
        carried_values=carried_values,
    )


# ---------------------------------------------------------------- 電池セルの層 / 選択配向 / 吸収

#: 入射面の変位 s₀ の prm 名 (`topas.cell_layers.cell_displacement_name` と同じ形)。
_CELL_DISPLACEMENT = re.compile(r"cl_h\d+_sd")


def _toggle_cell_displacement(
    shared: "tuple[Param, ...]", enable: bool, *, fixed: "frozenset[str]" = frozenset()
) -> "tuple[Param, ...]":
    """s₀ の ``!`` を付け外しする。``fixed`` (``refine_displacement=False``, 系列で固定する量) は解放しない。"""
    return tuple(
        replace(p, refine=enable and p.name not in fixed)
        if p.name and _CELL_DISPLACEMENT.fullmatch(p.name) else p
        for p in shared
    )


def _phase_extras(
    hist: TopasHistogram, phase_name: str, line: str, marker: str
) -> TopasHistogram:
    """``str`` ブロックの追加行を**1 本だけ**保つ (同じ段を 2 度当てても重複しない)。"""
    terms = _terms_for(hist, phase_name)
    kept = tuple(x for x in terms.extras if marker not in x)
    return _with_terms(hist, phase_name, terms.with_updates(extras=(*kept, line)))


_PO_LINE = re.compile(r"PO_Spherical_Harmonics\(\s*(\w+)\s*,\s*(\d+)")

#: 係数展開形 (`topas.parse.spherical_harmonics_blocks_from_out` が書く 1 行の形)。
_PO_EXPANDED = re.compile(
    r"(PO_Spherical_Harmonics\(\s*\w+\s*,\s*\d+\s+load\s+sh_Cij_prm\s*\{)(.*?)\}\s*\)\s*$"
)

# 球面調和の 0 次の項 (`SPHERICAL_HARMONIC_ORIGINS` = ``y00``/``k00``)。係数は**常に固定** —
# 規格化の基準で、解放するとスケールと縮退する (tc.exe も ``y00 !name_c00 1`` と固定で書き戻す)。
# 立方晶では立方調和の ``k00`` (実 tc.exe の ``.out`` は ``k00 !name_c00 1``, 2026-11-04 実測) —
# 系統は相の Laue 群で tc.exe が決める。


def _po_line_with_coefficients(line: str, enable: bool) -> "str | None":
    """選択配向の行の係数を凍結 (``!`` を付ける) / 解放 (外す) した行を返す。

    係数展開形は ``y20 name_c20 -0.066`` の (項, 係数名, 値) の 3 つ組の並び。0 次 (``y00`` /
    立方晶の ``k00``) の係数は常に固定のまま。**値には触らない** (値の持ち越しは `topas.carry`)。

    短い形 ``PO_Spherical_Harmonics(name, 4)`` は凍結すると ``None`` (= 行を落とす)。短い形の
    係数は TOPAS が 0 から自動生成するので ``!`` を付ける先が無いが、短い形のまま凍結段に来るのは
    **係数が一度も持ち越されていない** (精密化値 = 出発値の 0) ときだけで、行を落とすことは値の上で
    「0 で固定」と同じ (``y00`` だけの補正 = 1)。

    :raises UnsupportedStageFlagError: 係数の並びが 3 つ組でない (読めない形を推測で書き換えない)
    """
    match = _PO_EXPANDED.match(line)
    if match is None:
        return line if enable else None
    head, body = match.groups()
    tokens = body.split()
    if len(tokens) % 3:
        raise UnsupportedStageFlagError(
            f"選択配向の係数の並びが (項, 係数名, 値) の 3 つ組になっておらず凍結/解放できません: {line!r}"
        )
    out: list[str] = []
    for start in range(0, len(tokens), 3):
        harmonic, name, value = tokens[start:start + 3]
        bare = name.lstrip("!")
        fixed = not enable or harmonic in SPHERICAL_HARMONIC_ORIGINS
        out += [harmonic, f"!{bare}" if fixed else bare, value]
    return f"{head} {' '.join(out)} }} )"


def _toggle_preferred_orientation(
    hist: TopasHistogram, enable: bool, stage_label: str,
    only: "tuple[str, int] | None" = None,
) -> TopasHistogram:
    """選択配向の行を凍結/解放する (凍結で短い形は落とす — 上の理由)。

    ``only`` = ``(名前, 次数)`` ならその行だけ (再適用の解放)。行の位置は変えない。
    """
    terms = {}
    for phase_name, term in hist.phase_terms.items():
        extras = []
        for line in term.extras:
            key = po_line_key(line)
            if key is None or (only is not None and key != only):
                extras.append(line)
                continue
            try:
                toggled = _po_line_with_coefficients(line, enable)
            except UnsupportedStageFlagError as exc:
                raise UnsupportedStageFlagError(f"(段 '{stage_label}') {exc}") from exc
            if toggled is not None:
                extras.append(toggled)
        terms[phase_name] = term.with_updates(extras=tuple(extras))
    return hist.with_updates(phase_terms=terms)


def po_line_key(line: str) -> "tuple[str, int] | None":
    """str ブロックの選択配向行の ``(名前, 次数)``。該当しなければ ``None``。

    短い形 ``PO_Spherical_Harmonics(name, 4)`` と、精密化後の係数展開形
    ``PO_Spherical_Harmonics(name, 4 load sh_Cij_prm { … } )`` (`topas.carry`) の両方を読む。
    再適用の判定と持ち越しの置換が**同じ読み方**をするための 1 箇所。
    """
    match = _PO_LINE.match(line)
    return (match.group(1), int(match.group(2))) if match else None


def _apply_preferred_orientation(
    histograms: "list[TopasHistogram]", phases: "list[TopasPhase]", value: object,
    stage_label: str,
) -> "list[TopasHistogram]":
    """選択配向を球面調和で入れる。

    GSAS の ``Pref.Ori.`` は次数付きの球面調和で、TOPAS の ``PO_Spherical_Harmonics(sh, order)``
    が対応する。March-Dollase (``PO``) は **hkl 方向を引数に要求する**が中立フラグはその情報を
    運ばないので使わない — 方向を勝手に決めるのは「別のモデルを黙って当てはめた」ことになる。

    短い形は**宣言そのものが解放** (係数は TOPAS が自動生成する)。精密化後の係数展開形では
    係数名の ``!`` で凍結/解放する (:func:`_po_line_with_coefficients`)。
    """
    order = _PO_DEFAULT_ORDER if value is True else int(value)  # type: ignore[arg-type]
    for index, hist in enumerate(histograms):
        for phase in phases:
            if phase.fixed_preferred_orientation is not None:
                # 【固定した相は解放しない】 (#249): 係数は `seed_fixed_values` が ! 付きで張った値のまま。
                continue
            # 【名前は相 × ヒストグラムで一意に】: TOPAS のパラメータ名は大域なので、
            #   同名だと全相が 1 つの配向分布を強制的に共有する。
            name = f"po_{_slug(phase.phase_name)}_h{index}"
            # 【同じ次数なら既存の行を保つ — ただし係数は解放し直す】: 精密化後は係数を展開した
            #   形 (``… load sh_Cij_prm { … }``) に置き換わっている (`topas.carry`, #218)。
            #   短い形で上書きすると係数が 0 から解き直しになる。一方 `freeze_others` が係数に
            #   ``!`` を付けた行をそのまま保つと**係数が二度と動かない** (#222)。
            current = _terms_for(hist, phase.phase_name).extras
            if any(po_line_key(line) == (name, order) for line in current):
                hist = _toggle_preferred_orientation(hist, True, stage_label, only=(name, order))
                continue
            hist = _phase_extras(
                hist,
                phase.phase_name,
                f"PO_Spherical_Harmonics({name}, {order})",
                "PO_Spherical_Harmonics",
            )
        histograms[index] = hist
    return histograms


def seed_fixed_values(
    histograms: "Sequence[TopasHistogram]", phases: "Sequence[TopasPhase]",
) -> "list[TopasHistogram]":
    """系列で固定する相の量 (#249 受け入れ条件 3) を**精密化の前に**固定値で張る。

    - 固定の選択配向: 係数展開形の ``PO_Spherical_Harmonics`` を全係数 ``!`` 付きで書く
      (0 次は係数の系統の ``y00``/``k00`` で常に 1)。**係数が無い** (立方晶の 2 次 = 0 次だけ) なら
      補正は恒等的に 1 なので行を張らない — 0 次の項名は係数の系統からしか決まらず、立方晶に ``y00``
      だけの行を張ると実 tc.exe が異常終了する。名前は ``preferred_orientation`` 段と同じ ``po_<相>_h<索引>`` —
      持ち越し (`topas.carry`) と凍結/解放 (:func:`_toggle_preferred_orientation`) が同じ読み方をする
    - 固定の結晶子サイズ: ``CS_L(!csl_<相>_h<索引>, 値)`` を CW のヒストグラムにだけ張る
      (TOF には対応物が無い — ``size_strain`` 段と同じ理由)

    どの段もこれらを解放しない (`_apply_preferred_orientation` / ``size_strain`` 段が固定した相を飛ばす)。
    """
    out = list(histograms)
    for index, hist in enumerate(out):
        for phase in phases:
            name = f"po_{_slug(phase.phase_name)}_h{index}"
            if phase.fixed_preferred_orientation is not None and phase.fixed_preferred_orientation[1]:
                order, coefficients = phase.fixed_preferred_orientation
                terms = " ".join(
                    f"{harmonic} !{name}_c{harmonic[1:]} {value!r}" for harmonic, value in coefficients
                )
                # 【0 次は係数の系統に合わせる】: 立方晶は ``k00`` (立方調和)。``y00`` と ``k41`` を
                #   混ぜた行は実 tc.exe が異常終了する (2026-11-04 実測)。系統の混在は
                #   `FixedPreferredOrientation` が拒否済み。
                origin = f"{coefficients[0][0][0]}00"
                hist = _phase_extras(
                    hist, phase.phase_name,
                    f"PO_Spherical_Harmonics({name}, {order} load sh_Cij_prm "
                    f"{{ {origin} !{name}_c00 1 {terms} }} )",
                    "PO_Spherical_Harmonics",
                )
            if phase.fixed_crystallite_size_nm is not None and not hist.is_tof:
                terms_now = _terms_for(hist, phase.phase_name)
                hist = _with_terms(
                    hist, phase.phase_name,
                    terms_now.with_updates(size_lorentzian=Param(
                        float(phase.fixed_crystallite_size_nm), refine=False,
                        name=f"csl_{_slug(phase.phase_name)}_h{index}",
                    )),
                )
        out[index] = hist
    return out


def _apply_absorption(
    histograms: "list[TopasHistogram]",
    phases: "list[TopasPhase]",
    shared: "tuple[Param, ...]",
    stage_label: str,
) -> "tuple[list[TopasHistogram], tuple[Param, ...]]":
    """試料吸収 (円筒 µR) を入れる。

    GSAS の Sample Parameters ``Absorption`` に相当。TOPAS の ``Cylindrical_I_Correction(µR)``
    は ``scale_pks`` を書き換えるので**``str`` ブロックにしか置けない**が、吸収は試料の性質
    なので相ごとに別の値を持つのは物理的に誤り。宣言はトップレベルの共有 ``prm`` に 1 つ置き、
    各相からは参照させる。

    **マクロではなくその展開形を書く**: ``Cylindrical_I_Correction(=mur_h0;)`` /
    ``Cylindrical_I_Correction(, =mur_h0;)`` はどちらも ``Error loading sstring_in`` で
    異常終了する (実測)。マクロは名前を受け取って自分で ``prm`` を宣言する形しか通らないため、
    共有したい場合は ``topas.inc`` の中身をそのまま書くしかない。

    :raises UnsupportedStageFlagError: 反射光学系のとき。平板試料に円筒補正を当てるのは
        **黙って別のモデルを適用する**ことになるので拒否する。
    """
    declared = {p.name for p in shared}
    for index, hist in enumerate(histograms):
        if hist.is_bragg_brentano:
            raise UnsupportedStageFlagError(
                f"absorption: 反射光学系 (Bragg-Brentano) のヒストグラム {index} には "
                f"円筒吸収補正を当てられません (段 '{stage_label}')。平板試料に円筒の式を"
                f"当てるのは別のモデルを黙って適用することになるため停止します。"
            )
        name = f"mur_h{index}"
        if name not in declared:
            # µR の箱は TOPAS マクロと同じ (0.0001–12)。初期値は薄めの試料を想定した 0.5。
            shared = (*shared, Param(0.5, refine=True, name=name, minimum=1e-4, maximum=12.0))
            declared.add(name)
        for phase in phases:
            hist = _phase_extras(
                hist,
                phase.phase_name,
                f"scale_pks = AL_Cyl_Corr({name}) Cos(Th)^2 "
                f"+ AB_Cyl_Corr({name}) Sin(Th)^2;",
                "_Cyl_Corr(",
            )
        histograms[index] = hist
    return histograms, shared
