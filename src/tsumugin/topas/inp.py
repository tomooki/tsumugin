"""TOPAS INP 文書のビルダ (M12 T2) — 純関数・TOPAS 非依存。

`autorietveld.recipe` / `autorietveld.validity` と同じ立ち位置で、**tc.exe を起動せずに
テストできる**層。ここで組んだ文書を `topas.driver` が書き出して実行する。

**TOPAS のパラメータ意味論** (Tutorial INP から実証):

===========================  ==============================
書き方                        意味
===========================  ==============================
``9.18``                     固定 (無名)
``@ 9.18``                   精密化 (無名)
``lpa1 9.18``                精密化 (名前付き — 名前は既定で精密化対象)
``!lpa1 9.18``               固定 (名前付き; 参照先にできる)
``=lpa1;``                   他パラメータの参照 (式)
``@ 9.18 min 9 max 9.3``     範囲付き
===========================  ==============================

**joint (複数ヒストグラム) の扱い**: TOPAS には GSAS の「1 相を N 本のヒストグラムが共有する」
ネイティブ機構が無い。公式 Tutorial (``PDF Analysis/Joint Bragg-PDF Refinement/
neutron_Si_corefinement.inp``) の idiom に従い、**構造パラメータ (格子・座標・占有率・beq) を
トップレベル ``prm`` へ持ち上げ、各 ``xdd`` 内の ``str`` から ``=name;`` で参照する**。
scale・背景・プロファイル・size/strain は**ヒストグラム固有**なので持ち上げない
(GSAS の HAP = histogram-and-phase パラメータと同じ切り分け)。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Mapping, Sequence

from ..site_symmetry import CoordTie

__all__ = [
    "Param",
    "PhaseHistogramTerms",
    "TopasDocument",
    "TopasHistogram",
    "TopasPhase",
    "TopasSite",
    "DEFAULT_SCALE",
    "render_param",
    "scale_param_name",
]

_INDENT_HIST = "   "
_INDENT_PHASE = "      "

#: 相の ``scale`` の出発値 (`PhaseHistogramTerms.scale` が未設定のとき)。
DEFAULT_SCALE = 1e-4


#: 証人用の再評価 (`TopasDocument.witness_dump`) が書く点ごとのファイルと、その行の印。
WITNESS_FIT_FILE = "witness_fit_h0.txt"
WITNESS_FIT_TAG = "fit"
WITNESS_REFLECTION_TAG = "refl"


def witness_reflection_file(phase_index: int) -> str:
    """証人用の再評価で ``phase_index`` 番目の相の反射位置を書くファイル名。"""
    return f"witness_refl_{int(phase_index)}.txt"


def scale_param_name(phase_name: str, index: int) -> str:
    """相 ``phase_name`` × ヒストグラム ``index`` の ``scale`` のパラメータ名。

    持ち越し値 (`TopasDocument.carried_values`) はこの名前で引く。描画側と読む側で名前の
    組み立てを別々に持つと、ずれたときに値が黙って出発値へ戻る (#218 と同型)。
    """
    return f"{_slug(phase_name)}_scale_h{index}"


def phase_param_prefix(phase_name: str) -> str:
    """相に属する共有 ``prm`` (拘束の組・joint で持ち上げた構造) の名前の接頭辞。"""
    return f"{_slug(phase_name)}_"


def beq_pool_name(phase_name: str) -> str:
    """`TopasPhase.beq_pool` の共有 ``prm`` の名前 (宣言と、段が値を読み戻す側で共有する)。"""
    return f"{_slug(phase_name)}_beq_all"


def _fmt(value: float) -> str:
    """浮動小数を決定論的に整形する (repr は Python の最短往復表現でプラットフォーム非依存)。"""
    return repr(float(value))


def _slug(text: str) -> str:
    """TOPAS のパラメータ名に使える識別子へ落とす (英数字と _ のみ)。

    **大小を潰さない**: 原子ラベルは大小で別物になり得る (``O1`` と ``o1``) ため、
    小文字化すると別サイトのパラメータが同名に衝突して**黙って共有される**。
    """
    cleaned = re.sub(r"[^0-9A-Za-z_]+", "_", text).strip("_")
    return cleaned or "p"


@dataclass(frozen=True)
class Param:
    """TOPAS のパラメータ 1 個 (値 + 精密化フラグ + 名前 + 範囲)、または他パラメータへの参照。"""

    value: float = 0.0
    refine: bool = False
    name: "str | None" = None
    minimum: "float | None" = None
    maximum: "float | None" = None
    expression: "str | None" = None
    """設定時は値でなく式としてレンダリングする (``=expr;``)。共有参照に使う。"""

    @classmethod
    def reference(cls, name: str) -> "Param":
        """他パラメータ ``name`` を参照するパラメータ。"""
        return cls(expression=name)

    @property
    def is_reference(self) -> bool:
        return self.expression is not None

    def with_updates(self, **kw: object) -> "Param":
        return replace(self, **kw)  # type: ignore[arg-type]


def render_param(param: Param) -> str:
    """:class:`Param` を TOPAS の字面へ落とす。"""
    if param.expression is not None:
        return f"={param.expression};"
    if param.name:
        head = f"{param.name} {_fmt(param.value)}" if param.refine else (
            f"!{param.name} {_fmt(param.value)}"
        )
    else:
        head = f"@ {_fmt(param.value)}" if param.refine else _fmt(param.value)
    if param.minimum is not None:
        head += f" min {_fmt(param.minimum)}"
    if param.maximum is not None:
        head += f" max {_fmt(param.maximum)}"
    return head


def _site_slugs(phase: "TopasPhase") -> dict[str, str]:
    """原子ラベル → パラメータ名に使う識別子 (**相の中で一意**)。

    `_slug` は単射でない (``O1`` と ``O1'`` が同じ ``O1`` になる)。TOPAS のパラメータ名は
    大域なので、衝突すると**別サイトの座標・占有率・beq が 1 つのパラメータとして黙って
    共有される**。固定値にも名前を付けるようになって (#218) 精密化しないサイトでも起きうる
    ので、2 つ目以降には並び順の添字を足して分ける (衝突しなければ従来どおりの名前)。
    """
    taken: set[str] = set()
    slugs: dict[str, str] = {}
    for index, site in enumerate(phase.sites):
        slug = _slug(site.label)
        if slug in taken:
            slug = f"{slug}_{index}"
            while slug in taken:
                slug = f"{slug}_"
        taken.add(slug)
        slugs[site.label] = slug
    return slugs


def _volume_name(phase_name: str, index: int) -> str:
    """MVW の ``cell_volume`` に付ける名前 (相 × ヒストグラムで一意; FR-318 の相間拘束が参照する)。"""
    return f"vol_{_slug(phase_name)}_h{index}"


def _macro_name(param: Param) -> str:
    """``CS_L(c, v)`` 型マクロの第 1 引数 (パラメータ名) を描く。

    名前があれば ``name`` / ``!name`` (解放/固定)。名前が無ければ従来どおり ``@``
    (段階フラグ層 `topas.flags` は名前を付けて渡す — 名前で精密化値を持ち越すため)。
    """
    if param.name:
        return param.name if param.refine else f"!{param.name}"
    return "@"


#: 浮動小数の字面 (``8.48`` / ``-0.5`` / ``1e-05`` / ``.01``)。
_NUMBER = r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?"

#: パラメータの**宣言**: ``name 値`` / ``!name 値`` / マクロ引数の ``name, 値``。
#: 参照 (``=name;``)・``Out(name, "…")``・式中 (``name D_spacing``) は名前の直後が数値で
#: ないので当たらない。キーワード (``lo 1.5405`` 等) も当たるが、置換するのは
#: 持ち越し値を持つ名前だけなので触らない。**行を跨がない** (``\s`` は改行に当たる —
#: 行末の名前と次行頭の数値を宣言と読まない)。
_DECLARATION = re.compile(
    rf"(?<![\w!@.])(!?)([A-Za-z_]\w*)([ \t]*,[ \t]*|[ \t]+)({_NUMBER})(?![\w.`])"
)


def _apply_carried_values(
    text: str, values: Mapping[str, float]
) -> "tuple[str, frozenset[str]]":
    """宣言の値を持ち越し値へ差し替える。``(新テキスト, 差し替えた名前)`` を返す。

    ``!`` の有無 (解放/固定) は保つ — 値とフラグを混ぜない (`TopasDocument.carried_values`)。
    """
    if not values:
        return text, frozenset()
    placed: set[str] = set()

    def substitute(match: "re.Match[str]") -> str:
        bang, name, gap, _ = match.groups()
        if name not in values:
            return match.group(0)
        placed.add(name)
        return f"{bang}{name}{gap}{_fmt(values[name])}"

    return _DECLARATION.sub(substitute, text), frozenset(placed)


@dataclass(frozen=True)
class TopasSite:
    """結晶学的サイト 1 つ (``site`` 行)。"""

    label: str
    element: str
    x: Param
    y: Param
    z: Param
    occupancy: Param = field(default_factory=lambda: Param(1.0))
    beq: Param = field(default_factory=lambda: Param(1.0))
    """等方性温度因子 B。**Uiso とは B = 8π²·Uiso の関係** (換算は topas.structure が担う)。"""
    free_coord_axes: tuple[str, ...] = ()
    """**独立に解放してよい**座標軸 (``"x"``/``"y"``/``"z"``)。結束の**主軸**を含む。

    サイト対称で固定される成分 (鏡面上の ``y = 1/4`` など) や、他軸と結束する成分を
    独立に解放すると**対称性が壊れる**。しかも Rwp は下がることがあるので静かに間違った構造へ
    行き着く。GSAS 経路の ``GSASIIspc.GetCSxinel`` に相当する情報で、`topas.symmetry` が
    対称操作から求める。空なら座標を解放しない (判定できないときは触らない)。

    結束した軸 (``(x,x,x)`` の y/z) はここに入らず :attr:`coord_ties` の従属軸として主軸の式で
    書かれる — 主軸を解放すれば特殊位置の上を動く (#250)。
    """
    fixed_coord_axes: tuple[str, ...] = ()
    """サイト対称で**値が厳密に固定される**座標軸 (``GetCSxinel`` の ``0``)。

    結果の座標 esd で ``0.0`` (「厳密にこの値」= 真の陳述) を名乗ってよい軸
    (`AutoRietveldResult.atom_coord_esd` の 3 状態)。:attr:`free_coord_axes` の補集合では
    ない — 結束した軸は独立に解放しないが固定でもない。空なら固定とは言わない (判定できないとき)。
    """
    coord_ties: tuple[CoordTie, ...] = ()
    """主軸に結束した従属軸 (``dependent = coefficient·lead + offset``, #250)。

    INP では従属軸を ``=主軸 * 係数 + 定数;`` の参照式で書く (主軸の名前は描画時に決まる —
    joint の持ち上げや座標の等値の組で変わるため)。主軸は :attr:`free_coord_axes` に入る。
    定数は特殊位置へ吸着した座標から決めたもの (`structure._site`)。
    """
    unreleased_coord_axes: tuple[str, ...] = ()
    """結束しているが主軸 1 本で書けず、**解放できなかった**軸 (結束が 2 次元以上 — 稀)。

    黙って固定しない: engine が ``ValidityReport.warnings`` と ledger に残す (#250)。
    """

    def with_updates(self, **kw: object) -> "TopasSite":
        return replace(self, **kw)  # type: ignore[arg-type]


@dataclass(frozen=True)
class PhaseHistogramTerms:
    """ヒストグラムと相の**組**に属する項 (GSAS の HAP に相当)。

    scale / 結晶子サイズ / 微小歪みは装置とサンプルの組で決まるため、joint でも共有しない。
    """

    scale: "Param | None" = None
    size_lorentzian: "Param | None" = None
    strain_lorentzian: "Param | None" = None
    preferred_orientation: "str | None" = None
    """選択配向マクロの行 (例 ``PO_Spherical_Harmonics(sh, 4)``)。"""
    peak_type: "str | None" = None
    """ピーク形状マクロの行 (例 ``TCHZ_Peak_Type(...)``)。**複数行でもよい**。

    **``str`` ブロックの中に置く**必要がある (実測: xdd 直下だと
    ``Cannot locate pk_type from gen_fit_obj`` で異常終了する)。ピーク形状は相と
    ヒストグラムの組に属する量なので、モデル上もここが正しい置き場所である。

    TOF は幅パラメータの ``prm`` 宣言を伴うので**複数行**になる
    (`instrument.tof_peak_type`)。レンダリング側が行ごとに字下げする。
    """
    cell_strain: Mapping[str, Param] = field(default_factory=dict)
    """**このヒストグラムだけ**に効く格子オフセット ε (軸 → パラメータ, GSAS の HStrain Dij 相当)。

    joint ではヒストグラム間で測定温度が違うことがある (M7 T3 は X 線 295 K / 中性子 10 K)。
    構造としての格子は 1 つでなければならないので共有 ``prm`` へ持ち上げたまま、各 ``xdd``
    では ``a = <共有> * (1 + ε);`` の**実効セル**を許す。

    ε は**先頭ヒストグラムには張らない** — 共有セルそのものと完全に縮退するため
    (両方を解放すると最小二乗が定まらない)。
    """
    extras: tuple[str, ...] = ()
    """そのまま str ブロックへ差し込む追加行。"""

    def with_updates(self, **kw: object) -> "PhaseHistogramTerms":
        return replace(self, **kw)  # type: ignore[arg-type]


@dataclass(frozen=True)
class TopasPhase:
    """相 1 つの構造 (``str`` ブロック)。ヒストグラム非依存の部分のみを持つ。"""

    phase_name: str
    space_group: str
    cell: Mapping[str, Param]
    sites: tuple[TopasSite, ...] = ()
    mixed_occupancy_groups: tuple[tuple[str, ...], ...] = ()
    """占有率和 = 1 の**2 原子**の組 (混合占有)。1 変数 x と 1-x で表す。

    ⚠ `PhaseSpec.occupancy_sum_groups` (親 = Σ子) とは**別の拘束**で、それは
    :attr:`occupancy_parent_sum_groups` が運ぶ。以前はこのフィールドが ``occupancy_sum_groups``
    という名前で両方を受けており、「親 = 子」を「親 + 子 = 1」として黙って精密化していた。
    名前を分けたのは、古い名前で組み立てるコードを**型エラーで**止めるためである。"""
    beq_equiv_groups: tuple[tuple[str, ...], ...] = ()
    """beq を等値拘束するサイト組。"""
    free_occupancy_labels: tuple[str, ...] = ()
    """占有率を**単独で**解放してよい原子ラベル。

    **全サイトの占有率を一斉に解放してはならない** — 占有率はスケール因子と大域的に縮退する
    ため、Rwp は下がるのに占有率が 1 を超える非物理解へ行ける (実 fluoroapatite で occ 0.68-2.24
    を実測)。GSAS 経路が `PhaseSpec.free_occupancy_labels` / 混合占有サイトに限って解放するのと
    同じ規律で、宣言されたサイトだけを解放する。
    """
    release_occupancy_groups: bool = False
    """占有率の共有 ``prm`` を解放するか。

    **既定 False (=``!`` 付きで固定)** が要点。TOPAS では ``prm name value`` は名前付き =
    **既定で精密化対象**なので、`!` を付けずに宣言すると段階解放を無視して最初の段から
    自由に動いてしまう。すると occupancy 段は「既に自由」なので何も起こらず、
    改善しないまま revert されて**段階解放が効いていないことに気づけない**。
    """
    release_beq_groups: bool = False
    """beq の共有 ``prm`` を解放するか (同上)。"""
    free_cell_keys: tuple[str, ...] = ()
    """**解放してよい**格子キー (対称性から独立なもののみ)。

    TOPAS は空間群から格子を自動拘束しないため、``cell`` には従属軸の参照式
    (``b =Get(a);``) が混ざる。参照式は精密化対象になり得ないので、段階フラグ層は
    格子を解放するときこのキー集合だけを見る。空なら ``cell`` の非参照キー全部を
    解放してよい (後方互換)。
    """
    extras: tuple[str, ...] = ()
    refine_cell: bool = True
    """False なら格子段でも格子を解放しない (`PhaseSpec.refine_cell`, #47 の副相格子凍結)。"""
    frozen_coord_labels: tuple[str, ...] = ()
    """座標段で解放しない原子 (`PhaseSpec.frozen_coord_labels`)。"""
    beq_release_labels: "tuple[str, ...] | None" = None
    """uiso 段で beq を解放する原子。**None = 全原子 / () = 0 原子** (#189 の 3 値を解決済みの形)。

    `PhaseSpec.free_uiso_labels` と `frozen_uiso_labels` を `structure_to_topas_phase` が
    GSAS の `_resolve_uiso_targets` と同じ規約 (凍結が解放指定に勝つ) で畳んだもの。
    ``()`` を「未指定」と読み替えない — 凍結したつもりで全原子が解放される (#189 の本体)。
    """
    beq_pool: tuple[str, ...] = ()
    """**段の間だけ**全員で 1 つの beq を共有する原子 (``uiso: "shared"`` 段)。

    ADP はまず 1 個で合わせ、サイト別にするのはその後 (ADP と scale・占有率の相関が強く、最初から
    サイト別に解くと 1 原子が背景や分率の誤差を吸う)。`beq_equiv_groups` のうちプールに入る組は
    吸収される。次に ``uiso`` を true/元素ランクで解放する段が、共有値をサイトへ配って空に戻す
    (`flags._dissolve_beq_pool`)。"""
    occupancy_equiv_groups: tuple[tuple[str, ...], ...] = ()
    """占有率を等値にする組 (`PhaseSpec.occupancy_equiv_groups`)。組ごとに 1 つの共有 ``prm``。"""
    occupancy_parent_sum_groups: tuple[tuple[str, ...], ...] = ()
    """``(親, 子1, 子2, …)`` で **親の占有率 = Σ子** (`PhaseSpec.occupancy_sum_groups` と同じ意味、
    GSAS の ``Σ子 − 親 = 0``)。子はそれぞれ共有 ``prm``、親はその和の式になる。

    **親は複数の組で共有してよい** (`deuterium.place_hd_mix` の ``(O, D1, H1), (O, D2, H2)``)。
    親の式は最初の組で決め、後の組は最後の子を ``親の式 − 他の子`` にする
    (`_group_prm_plan`)。それ以外の重なり (2 つの組の子になる原子など) は
    `structure._resolve_phase_spec` が拒否する。"""
    position_groups: tuple[tuple[str, ...], ...] = ()
    """座標の**シフト**を等値にする組 (GSAS の dAx/dAy/dAz 等値 `_equiv_positions` と同じ意味)。

    先頭の原子の座標を共有 ``prm`` にし、残りは**初期の相対位置を保って**追随する
    (``=P_pos_g0_x + 0.1;``)。混合占有の組 (GSAS は共位置も張る) と
    `PhaseSpec.position_equiv_groups` を合併したもので、組の全員が同じ自由軸を持つことは
    `structure_to_topas_phase` が検証済み (違うと特殊位置の原子が特殊位置から外れる)。
    """
    fixed_preferred_orientation: "tuple[int, tuple[tuple[str, float], ...]] | None" = None
    """固定する選択配向 ``(次数, ((項, 係数), …))`` (`PhaseSpec.fixed_preferred_orientation`, #249)。
    ``preferred_orientation`` 段はこの相の係数を解放しない。"""
    site_multiplicity: Mapping[str, float] = field(default_factory=dict)
    """原子ラベル → 単位胞内の等価位置の数 (対称操作の軌道から数える; FR-318 の x = Σ occ·mult/Z)。
    TOPAS は原子行に多重度を持たないので `engine._build_document` が埋める。"""
    fixed_crystallite_size_nm: "float | None" = None
    """固定する結晶子サイズ [nm] (`PhaseSpec.fixed_crystallite_size_nm`, #249)。``CS_L`` を固定値で張り、
    ``size_strain`` 段は microstrain だけを解放する。"""

    def with_updates(self, **kw: object) -> "TopasPhase":
        return replace(self, **kw)  # type: ignore[arg-type]

    def shared_beq_groups(self) -> "tuple[tuple[str, tuple[str, ...]], ...]":
        """beq を 1 つの ``prm`` で書く組 ``(prm 名, 原子ラベル…)``。

        `_group_prm_plan` (宣言) と `_grouped_labels` (出版値の判定) が同じ定義を使う。組の番号は
        プールの有無で変えない — 名前がずれると持ち越し値が黙って捨てられる (#218)。
        """
        stem = _slug(self.phase_name)
        pool = set(self.beq_pool)
        groups = [
            (f"{stem}_beq_g{gi}", group)
            for gi, group in enumerate(self.beq_equiv_groups)
            if not pool & set(group)
        ]
        if pool:
            groups.append((beq_pool_name(self.phase_name), self.beq_pool))
        return tuple(groups)

    def beq_released(self, label: str) -> bool:
        """uiso 段でこの原子の beq を解放してよいか。"""
        return self.beq_release_labels is None or label in self.beq_release_labels


@dataclass(frozen=True)
class TopasHistogram:
    """観測ヒストグラム 1 本 (``xdd`` ブロック)。"""

    data_path: str
    preamble: tuple[str, ...] = ()
    """放射・光学系のマクロ行 (``CuKa5(0.001)`` / ``LP_Factor(...)`` 等)。"""
    background: "Param | None" = None
    background_coeffs: int = 6
    background_values: tuple[float, ...] = ()
    """直前に受理した段で精密化された背景係数 (#218)。空なら ``background.value`` で埋める。

    **``bkg`` の係数は名前を付けられない** (実測: ``bkg b0 0 b1 0`` は ``Error loading
    sstring_in`` で異常終了する) ので、名前で戻す :attr:`TopasDocument.carried_values` に
    載らない。係数の**位置**で持ち越す。係数の数が増えたら不足分を ``background.value``
    で埋め、減ったら先頭から使う。
    """
    two_theta_limits: "tuple[float, float] | None" = None
    excluded_regions: tuple[tuple[float, float], ...] = ()
    weight: float = 1.0
    is_neutron: bool = False
    is_tof: bool = False
    is_bragg_brentano: bool = False
    """反射光学系か。円筒吸収補正を当ててよいのは**平板でない**試料だけ。"""
    calculation_step: float = 1.0
    """計算格子 (x 軸の単位: CW は度、TOF は µs)。**必ず明示する**。

    TOPAS の既定は ``x_calculation_step too small or not defined`` で異常終了することがある
    (実測: 11BM 放射光の 0.001° 刻みと実 POWGEN TOF の双方)。``Yobs_dx_at(Xo)`` のような
    適応式も、計算ピークがデータ範囲の外へ出た瞬間に同じエラーになるので使えない。
    データの最小ビン幅を使う (`instrument.histogram_to_topas`)。
    """
    tof_calibration: "Mapping[str, float] | None" = None
    """TOF の ``difc``/``difa``/``difb``/``zero`` (GSAS の difC/difA/difB/Zero と直写像)。"""
    profile_seed: "Mapping[str, float] | None" = None
    """``TCHZ_Peak_Type`` の初期値 (**TOPAS 側のキー** ``u,v,w,z,x,y``)。

    装置ファイルの Caglioti 係数を `instrument.gsas_cw_profile_to_tchz` で換算したもの。
    """
    fixed_profile: bool = False
    """TCHZ が**実測の装置分解能** (`HistogramSpec.instrument_profile`) か。True なら u,v,w,x,y を
    どの段も解放しない — 試料の広がりは ``CS_L``/``Strain_L`` が担う (両方を解放すると
    ``x·tanθ`` と ``Strain_L``、``y/cosθ`` と ``CS_L`` が同じ式になり値が決まらない)。"""
    fixed_axial: bool = False
    """軸発散 (``Simple_Axial_Model``) も実測値か。True ならどの段も解放しない。"""
    seed_notes: tuple[str, ...] = ()
    """種付けで直した値の説明 (#291: 幅² が測定範囲で負の種)。engine が validity の警告へ載せる。"""
    two_theta_span: "tuple[float, float] | None" = None
    """測定範囲 (CW の 2θ 両端, 度; レンジ制限で切ったもの)。TOPAS の ``X1``/``X2`` と同じ範囲
    (``start_X``/``finish_X`` に従うことを実測)。種の修復とガウス幅² の検査 (#291) が使う。"""
    phase_terms: Mapping[str, PhaseHistogramTerms] = field(default_factory=dict)
    """相名 → HAP 項。"""
    extras: tuple[str, ...] = ()
    result_lines: tuple[str, ...] = ()
    """``results.txt`` へ書く追加の ``Out`` 行 (``hist_rwp`` の直後 = ``out`` の宣言より後に置く)。
    ``extras`` は ``out`` の宣言より前に描かれるので、そこに書いた ``Out`` は先頭ヒストグラムでは
    行き先が無い。"""

    def with_updates(self, **kw: object) -> "TopasHistogram":
        return replace(self, **kw)  # type: ignore[arg-type]


# ---------------------------------------------------------------- 共有 prm の計画


def _shared_prm_plan(
    phases: Sequence[TopasPhase], *, share: bool
) -> "tuple[list[str], dict[tuple[str, str], str]]":
    """joint 用に構造パラメータをトップレベル ``prm`` へ持ち上げる計画を立てる。

    :returns: (prm 宣言行, (相名, キー) → prm 名)
    ``share=False`` (単一ヒストグラム) なら何も持ち上げない — INP が読みやすくなるうえ、
    参照の層が 1 枚減って TOPAS 側の式評価も減る。
    """
    lines: list[str] = []
    mapping: dict[tuple[str, str], str] = {}
    if not share:
        return lines, mapping

    def declare(name: str, param: Param, suffix: str = "") -> None:
        # 【`!` の有無が段階解放】: 名前付き prm は TOPAS では**既定で精密化対象**。`!` を
        #   付けずに宣言すると joint では段階解放を無視して最初の段から全構造が動く
        #   (単一ヒストグラム経路では起きないので実データで気づきにくい)。
        prefix = "" if param.refine else "!"
        lines.append(f"prm {prefix}{name} {_fmt(param.value)}{suffix}")

    for phase in phases:
        stem = _slug(phase.phase_name)
        site_slugs = _site_slugs(phase)
        grouped = _grouped_labels(phase)
        grouped_occ = {label for label, kind in grouped if kind == "occ"}
        grouped_beq = {label for label, kind in grouped if kind == "beq"}
        for axis, param in phase.cell.items():
            if param.is_reference:
                continue
            name = f"{stem}_{axis}"
            mapping[(phase.phase_name, f"cell.{axis}")] = name
            declare(name, param)
        for site in phase.sites:
            label = site_slugs[site.label]
            dependents = _dependent_axes(site)
            for axis, param in (("x", site.x), ("y", site.y), ("z", site.z)):
                # 【結束した座標は持ち上げない】: `_group_prm_plan` が組の共有 prm にしている。
                #   個別にも宣言すると、どこからも参照されない座標 prm が残る (解放されれば
                #   結果に効かない精密化対象になり、結束が二重に書かれた INP になる)。
                #   サイト対称の従属軸 (#250) も同じ — 主軸の式で書くので変数を持たない。
                if param.is_reference or (site.label, axis) in grouped or axis in dependents:
                    continue
                name = f"{stem}_{label}_{axis}"
                mapping[(phase.phase_name, f"site.{site.label}.{axis}")] = name
                declare(name, param)
            # 【占有率と beq も持ち上げる】: どちらも**構造**の量なので、どの検出器で測っても
            #   同じでなければならない。持ち上げないと `_site_line` が各 xdd の str ブロック内で
            #   同名を宣言し、TOPAS の大域名前空間で衝突する (scale/TCHZ と同じ罠)。
            #   グループ拘束がある場合は `_group_prm_plan` が既に大域で 1 本にしているので除く。
            if site.label not in grouped_occ and not site.occupancy.is_reference:
                name = f"{stem}_{label}_occ"
                mapping[(phase.phase_name, f"occ.{site.label}")] = name
                # 拘束は解放時のみ (固定値に範囲を書いても意味が無く INP が汚れる)。
                declare(
                    name,
                    site.occupancy,
                    suffix=" min 0 max 1" if site.occupancy.refine else "",
                )
            if site.label not in grouped_beq and not site.beq.is_reference:
                name = f"{stem}_{label}_beq"
                mapping[(phase.phase_name, f"beq.{site.label}")] = name
                declare(name, site.beq)
    return lines, mapping


def _grouped_labels(phase: TopasPhase) -> "set[tuple[str, str]]":
    """グループ拘束に属する (原子ラベル, 種別) の集合。種別は ``occ`` / ``beq`` / 座標軸。

    グループサイトの占有率・beq の ``Param.refine`` は常に False で、解放は共有 prm 側
    (`release_occupancy_groups` / `release_beq_groups`) が持つ。出版値を出すかの判定に使う。
    結束した座標 (``x``/``y``/``z``) は組の先頭の**自由軸だけ**が対象で、joint で個別に
    持ち上げないための判定に使う。
    """
    labels: set[tuple[str, str]] = set()
    for group in (
        *phase.mixed_occupancy_groups,
        *phase.occupancy_equiv_groups,
        *phase.occupancy_parent_sum_groups,
    ):
        labels.update((label, "occ") for label in group)
    for _, group in phase.shared_beq_groups():
        labels.update((label, "beq") for label in group)
    sites = {site.label: site for site in phase.sites}
    for group in phase.position_groups:
        for axis in sites[group[0]].free_coord_axes:
            labels.update((label, axis) for label in group)
    return labels


def _offset_expression(name: str, offset: float) -> str:
    """``name`` から初期の相対位置 ``offset`` だけずれた座標の式。

    【符号を数値に付けない】: ``name -0.1`` と書くと持ち越しの置換 (`_DECLARATION` =
    「名前 + 空白 + 数値」) が**宣言と誤認して値を書き換える**。演算子と数値の間に空白を置く。
    【丸める】: CIF の座標は 5-8 桁なので、浮動小数の差の末尾 (``0.10000000000000009``) は
    情報ではない。
    """
    rounded = round(offset, 10)
    if rounded == 0.0:
        return name
    sign = "+" if rounded > 0 else "-"
    return f"{name} {sign} {_plain_number(rounded)}"


def _plain_number(value: float) -> str:
    """式に埋める ``|value|`` (10 桁で丸めた固定小数・末尾の 0 を落とす)。

    【固定小数で書く】: ``repr`` は小さな値を ``5e-05`` と指数表記にする。TOPAS の式で指数表記が
    通るかは実測していないので、検証済みの形 (``0.1``) と同じ固定小数に揃える。
    """
    return f"{abs(round(value, 10)):.10f}".rstrip("0").rstrip(".")


def _tie_expression(lead: str, tie: CoordTie) -> str:
    """結束した従属軸の式 ``係数·lead + 定数`` (``lead`` は主軸の名前または式)。

    【単項マイナスを書かない】: 負の係数は ``定数 - 項`` の形にする (``1 - x`` / ``0 - x``)。
    TOPAS の式で単項マイナスが通るかに依存しない。
    【符号を数値にくっつけない】: `_offset_expression` と同じ — 持ち越しの置換 (「名前 + 空白
    + 数値」= 宣言) と誤認されないよう、演算子と数値の間に空白を置く。
    """
    wrapped = f"({lead})" if " " in lead else lead
    magnitude = abs(tie.coefficient)
    if abs(magnitude - 1.0) < 1e-12:
        term = lead if tie.coefficient > 0 else wrapped
    else:
        term = f"{_plain_number(magnitude)} * {wrapped}"
    if tie.coefficient > 0:
        return _offset_expression(term, tie.offset)
    offset = round(tie.offset, 10)
    if offset > 0:
        return f"{_plain_number(offset)} - {term}"
    tail = f" - {_plain_number(offset)}" if offset < 0 else ""
    return f"0 - {term}{tail}"


def _dependent_axes(site: "TopasSite") -> "dict[str, CoordTie]":
    """従属軸 → 結束 (主軸は含まない)。"""
    return {tie.dependent: tie for tie in site.coord_ties}


def _difference(total: str, others: Sequence[str]) -> str:
    """``total − Σothers`` の式 (``total`` は ``a + b`` のような和でもよい)。

    ``+``/``-`` は左結合なので ``a + b - c`` は ``(a + b) - c``。引く側が 2 つ以上なら括弧で
    包む (``a + b - c - d`` と同じ値だが、「親 − 他の子の和」という意味を字面に残す)。
    """
    if not others:
        return total
    subtrahend = others[0] if len(others) == 1 else f"({' + '.join(others)})"
    return f"{total} - {subtrahend}"


def _occupancy_seed(sites: "Mapping[str, TopasSite]", label: str, fallback: float) -> float:
    site = sites.get(label)
    return site.occupancy.value if site is not None else fallback


def _group_prm_plan(phases: Sequence[TopasPhase]) -> "tuple[list[str], dict[tuple[str, str], str]]":
    """占有率・beq・座標の拘束の共有 ``prm`` を計画する (単一ヒストグラムでも必要)。

    【`!` の有無が段階解放】: 名前付き prm は TOPAS では**既定で精密化対象**なので、解放前は `!`。
    【[0,1] 拘束】: 混合占有は物理的に区間内なので境界外への逸走を TOPAS 側で止める (GSAS も
    `_bound_occupancy` で張る)。等値・和の組は GSAS が張らないので張らない。
    【1 つの量は 1 つの式】: INP は原子の占有率・beq・座標をそれぞれ 1 つの式で書くので、2 つの
    拘束が同じ量を書くと**後に書いた方だけが効き、先の拘束が黙って外れる**。張れない重なりは
    `structure._resolve_phase_spec` が `InvalidPhaseSpecError` で止めるが、そこを経ずに
    `TopasPhase` を組む呼び手のためにここでも 2 度目の書き込みを ``ValueError`` で止める。
    """
    lines: list[str] = []
    mapping: dict[tuple[str, str], str] = {}

    def assign(phase: TopasPhase, key: str, expr: str) -> None:
        if (phase.phase_name, key) in mapping:
            raise ValueError(
                f"相 {phase.phase_name!r} の {key} を 2 つの拘束で書こうとしました "
                f"({mapping[(phase.phase_name, key)]!r} と {expr!r})。INP では後に書いた方だけが"
                "効くため書きません"
            )
        mapping[(phase.phase_name, key)] = expr

    for phase in phases:
        stem = _slug(phase.phase_name)
        sites = {site.label: site for site in phase.sites}
        occ_prefix = "" if phase.release_occupancy_groups else "!"
        for gi, group in enumerate(phase.mixed_occupancy_groups):
            name = f"{stem}_occ_g{gi}"
            seed = _occupancy_seed(sites, group[0], 1.0 / max(len(group), 1))
            lines.append(f"prm {occ_prefix}{name} {_fmt(seed)} min 0 max 1")
            for position, label in enumerate(group):
                expr = name if position == 0 else f"1-{name}"
                assign(phase, f"occ.{label}", expr)
        for gi, group in enumerate(phase.occupancy_equiv_groups):
            # GSAS の add_EquivConstr: 組の全員が 1 変数。初期値は先頭の原子から。
            # 【[0,1] を張らない】: GSAS は等値・和の組に範囲拘束を張らない (`_update_atom_flags`
            #   「[0,1] 拘束は張らない」)。TOPAS だけ張ると、最適が 1 を超える (= モデルの誤りの
            #   信号) ときに TOPAS だけが 1 に張り付き、エンジン間の照合が食い違う。範囲外は
            #   validity が拾う。
            name = f"{stem}_occeq_g{gi}"
            seed = _occupancy_seed(sites, group[0], 1.0)
            lines.append(f"prm {occ_prefix}{name} {_fmt(seed)}")
            for label in group:
                assign(phase, f"occ.{label}", name)
        # 親 → 最初の組で決めた親の式 (= Σ子)。親を共有する後の組はこれを使う。
        parent_expr: dict[str, str] = {}
        for gi, group in enumerate(phase.occupancy_parent_sum_groups):
            # GSAS の Σ子 − 親 = 0: 子を独立変数にし、親をその和の式にする (自由度は同じ)。
            # 子にも親にも [0,1] を張らない (GSAS も張らない; 上の等値の組と同じ理由)。
            # 【親を共有する後の組】: 親をもう一度「Σ子」と書くと先の組の和が外れる。親は
            #   書き直さず、最後の子を「親の式 − 他の子」にする。組ごとに拘束 1 本 = 自由度 1 つ
            #   減るので、変数 − 拘束 (GSAS の自由度) と一致する。最後の子の初期値は拘束から
            #   決まる (CIF の値が和を満たさないとき — 親の初期値と同じ扱い)。
            parent, children = group[0], group[1:]
            if not children:
                # 子の無い組は親を空の式 (``=;``) にする — tc.exe が拒否する INP を書かない。
                raise ValueError(
                    f"相 {phase.phase_name!r} の和の組 {list(group)} に子がありません"
                )
            shared = parent_expr.get(parent)
            free = children if shared is None else children[:-1]
            names = []
            for k, child in enumerate(free, start=1):
                name = f"{stem}_occsum_g{gi}_{k}"
                seed = _occupancy_seed(sites, child, 0.0)
                lines.append(f"prm {occ_prefix}{name} {_fmt(seed)}")
                assign(phase, f"occ.{child}", name)
                names.append(name)
            if shared is None:
                parent_expr[parent] = " + ".join(names)
                assign(phase, f"occ.{parent}", parent_expr[parent])
            else:
                assign(phase, f"occ.{children[-1]}", _difference(shared, names))
        for name, group in phase.shared_beq_groups():
            seed = sites[group[0]].beq.value if group[0] in sites else 1.0
            # 組の解放は uiso 段 + その組が解放対象であること (`beq_release_labels`)。
            # 組の一部だけ解放対象という指定は `structure_to_topas_phase` が拒否済み。
            released = phase.release_beq_groups and phase.beq_released(group[0])
            lines.append(f"prm {'' if released else '!'}{name} {_fmt(seed)}")
            for label in group:
                assign(phase, f"beq.{label}", name)
        for gi, group in enumerate(phase.position_groups):
            lead = sites[group[0]]
            for axis in lead.free_coord_axes:
                param = getattr(lead, axis)
                # 解放フラグは先頭の原子の座標が持つ (`flags._release_sites` が組の全員に
                # 同じ判定を下す — 自由軸と凍結が組で揃っていることは検証済み)。
                name = f"{stem}_pos_g{gi}_{axis}"
                lines.append(f"prm {'' if param.refine else '!'}{name} {_fmt(param.value)}")
                for label in group:
                    offset = getattr(sites[label], axis).value - param.value
                    assign(phase, f"site.{label}.{axis}", _offset_expression(name, offset))
    return lines, mapping


def _coord_symbol(
    phase: TopasPhase,
    site: TopasSite,
    axis: str,
    shared: Mapping[tuple[str, str], str],
    stem: str,
) -> str:
    """座標 ``axis`` を式から参照するときの字面 (共有 ``prm`` の名前/式、なければサイトの名前)。

    `TopasDocument._site_line` が主軸を描く名前と同じ規則 (``param.name`` か ``{stem}_{axis}``)。
    """
    hoisted = shared.get((phase.phase_name, f"site.{site.label}.{axis}"))
    if hoisted:
        return hoisted
    return getattr(site, axis).name or f"{stem}_{axis}"


# ---------------------------------------------------------------- 文書


_SIGMA_WEIGHTING = "If(SigmaYobs > 0, 1/SigmaYobs^2, 0)"
"""点の重み 1/σ² (σ ≤ 0 の点は重み 0 — GSAS-II が w=0 で捨てるのと同じ)。"""


def _weighting_line(hist: "TopasHistogram") -> str:
    """``weighting`` 行 — **全ヒストグラムで 1/σ²** (σ は ``.xye`` の第 3 列)。

    ``.xye`` に σ 列があれば TOPAS の既定はすでに 1/σ² である (実 tc.exe で確認; Technical
    Reference の既定 ``1/Max(Yobs,1)`` は σ を持たないファイルの話)。σ はファイルの値、無ければ
    √max(y,1) を書く (`instrument.write_xye`) ので、CW では既定と同値の式を明示するだけになる。
    明示するのは次の 2 つのため:

    - ``weight`` (GSAS-II の wtFactor) は**この重みに掛ける**係数。以前は
      ``weighting = 2.5;`` と書き、点ごとの重みを定数で**置き換えていた** (計数統計が消える)。
    - TOF は以前 ``TOF_XYE`` マクロの ``If(SigmaYobs < 1, 1, 1/SigmaYobs^2)`` を写していた。
      計数データでは同値だが、ビン幅で割った GSAS 形式の TOF (#179) は σ < 1 になり、
      重みが 1 で頭打ちになる。
    """
    if hist.weight == 1.0:
        return f"weighting = {_SIGMA_WEIGHTING};"
    return f"weighting = {_fmt(hist.weight)} * {_SIGMA_WEIGHTING};"


@dataclass(frozen=True)
class TopasDocument:
    """INP 文書全体。:meth:`render` が決定論的なテキストを返す。"""

    histograms: tuple[TopasHistogram, ...]
    phases: tuple[TopasPhase, ...]
    max_iterations: int = 1000
    do_errors: bool = True
    results_path: "str | None" = None
    """設定時、``out`` ブロックで r_wp/gof/r_exp と相分率を書き出す (決定論的パース対象)。"""
    preamble: tuple[str, ...] = ()
    """``iters`` の後に差し込む追加の制御行。"""
    shared_params: tuple[Param, ...] = ()
    """トップレベルの共有 ``prm`` (名前必須)。

    **複数の ``str`` ブロックから 1 つの値を参照させる**ための口。試料吸収の µR のように
    「相ごとに別の値を持つのは物理的に誤り」だが ``scale_pks`` が ``str`` にしか書けない量が
    これに当たる。名前が重複すると TOPAS は黙って共有するため、宣言はここに 1 度だけ置く。
    """
    content_constraint: tuple[tuple[str, float], ...] = ()
    """相間拘束 ``Σ cᵢ·scaleᵢ·Vᵢ = 0`` の (相名, cᵢ) (FR-318 lock_fractions; `engine.run_topas_rietveld`)。

    TOPAS の単位胞の数は ``scale × 胞体積`` に比例する (GSAS の HAP Scale は単位胞の数そのもの)。
    Vᵢ は MVW の名前付き ``cell_volume`` (``vol_<相>_h<索引>``) で参照するので格子が動いても追従する。
    **最後の相の scale を式にする** (``scale 名前 =式;`` — 解放されず、``Out`` は名前で値を出す)。
    空なら張らない。"""
    fixed_cell_displacements: frozenset[str] = frozenset()
    """``cell_displacement`` 段でも解放しない入射面の変位 s₀ の名前 (``refine_displacement=False`` =
    系列で固定する量, `topas.cell_layers.apply_cell_layers`)。"""
    witness_dump: bool = False
    #: 相を構造でなく**反射ごとの自由な強度** (``hkl_Is`` = Pawley) で書く。格子・ピーク形状は同じ
    #: ものを使うので、Rwp の差が強度モデル (= 構造) の足りない分になる (`topas.finalize`)。
    pawley: bool = False
    """設定時、**先頭ヒストグラム**の点ごとの (x, Yobs, Ycalc, σ) を :data:`WITNESS_FIT_FILE` へ、
    各相の計算反射の位置 ``Xo`` を :func:`witness_reflection_file` へ書き出す
    (`engine._witness_evaluation`: 相集合の完全性の証人の入力)。**段の INP には付けない** —
    ``phase_out`` は以降の ``Out`` の書き先を奪うので、採用状態を ``iters 0`` で評価し直す
    別の INP にだけ付ける。"""
    carried_values: Mapping[str, float] = field(default_factory=dict)
    """**直前に受理した段までの精密化値** (TOPAS のパラメータ名 → 値, #218)。

    :meth:`render` が、この名前の**宣言** (``name 値`` / ``!name 値`` / マクロ引数の
    ``name, 値``) の値を差し替える。段階解放は「少ないパラメータで最小値の近くまで寄せてから
    自由度を足す」ためのものなので、次段は前段の精密化値から始まらなければならない
    (以前は毎段 CIF の出発値から描き直しており、累積フラグで解き直していた)。

    **値はここ、解放フラグは各 `Param`** という分担にしてある。フラグ層 (`topas.flags`) は
    値に触らず、持ち越し (`topas.carry`) はフラグに触らない。名前で戻すので、参照
    (``=name;``)・``Out(name, …)``・式中の出現は書き換わらない (どれも名前の直後が数値でない)。
    名前を持たない値 (``bkg`` の係数) は :attr:`TopasHistogram.background_values` が運ぶ。
    """

    # ------------------------------------------------------------ 部品

    def _header(self) -> list[str]:
        # 【r_wp 等を裸で置く】: TOPAS は精密化後に **INP を .out へ書き戻す** 際、これらの
        #   キーワードへ実測値を埋める (T0 実測)。コメントアウトすると値が得られない。
        lines = [
            "' generated by tsumugin (do not edit by hand)",
            "r_p 0 r_wp 0 r_exp 0 gof 0",
            "r_wp_dash 0 r_exp_dash 0",
        ]
        if self.do_errors:
            lines.append("do_errors")
        lines.append(f"iters {int(self.max_iterations)}")
        lines.extend(self.preamble)
        return lines

    def _results_block(self, index: int) -> list[str]:
        """結果レコードの出力行。

        ``out "file"`` は先頭ヒストグラムだけ (下記)。``Out(Get(r_wp))`` は**書かれた ``xdd``
        の値**を返すので、各 xdd に ``hist_rwp`` として内訳を出す。総合指標は ``.out`` の
        先頭行から採るのでここには依存しない (`engine._metrics`)。
        """
        if not self.results_path:
            return []
        out: list[str] = []
        if index == 0:
            # 【``out`` は先頭だけ】: ``append`` を付けない限りファイルを**切り詰めて**開く。
            #   xdd ごとに出すと joint で 2 本目が 1 本目のレコードを消す (r_wp すら残らない)。
            out.append(f'{_INDENT_HIST}out "{self.results_path}"')
            for key in ("r_wp", "gof", "r_exp", "r_wp_dash"):
                out.append(f'{_INDENT_HIST}Out(Get({key}), "{key}\\t%.8f\\n")')
        # 【キーに裸の数字を使わない】: `parse_records` は末尾の数値列を (値, esd) とみなす
        #   ので、索引 ``0`` はキーでなく値として吸われてレコードごと落ちる。
        out.append(
            f'{_INDENT_HIST}Out(Get(r_wp), "hist_rwp\\th{index}\\t%.8f\\n")'
        )
        out.extend(f"{_INDENT_HIST}{line}" for line in self.histograms[index].result_lines)
        return out

    def _site_line(
        self,
        phase: TopasPhase,
        site: TopasSite,
        shared: Mapping[tuple[str, str], str],
        site_slug: str,
    ) -> str:
        stem = f"{_slug(phase.phase_name)}_{site_slug}"

        def named(param: Param, suffix: str) -> Param:
            """結果出力を要求しているときは名前を付ける (`Out()` から参照するため)。

            無名の ``@`` は ``Out()`` で指せず、精密化した値と esd を回収できない。

            **固定値にも付ける** (``!name 値``, #218): 段 1 で精密化した座標を後段の
            ``freeze_others`` で凍結すると、無名の固定値として描かれて**名前で戻す先が
            無くなり** CIF の値へ黙って巻き戻る。名前があれば精密化値のまま凍結できる。
            """
            if not self.results_path or param.is_reference or param.name:
                return param
            return replace(param, name=f"{stem}_{suffix}")

        dependents = _dependent_axes(site)
        leads = {tie.lead for tie in site.coord_ties}

        def coord(axis: str, param: Param) -> str:
            tie = dependents.get(axis)
            if tie is not None:
                lead = _coord_symbol(phase, site, tie.lead, shared, stem)
                return render_param(Param.reference(_tie_expression(lead, tie)))
            name = shared.get((phase.phase_name, f"site.{site.label}.{axis}"))
            if name:
                return render_param(Param.reference(name))
            if axis in leads and not param.name:
                # 【主軸には常に名前】: 従属軸が名前で参照する (#250)。結果出力が無くても要る。
                return render_param(replace(param, name=f"{stem}_{axis}"))
            return render_param(named(param, axis))

        occ_expr = shared.get((phase.phase_name, f"occ.{site.label}"))
        # 【[0,1] 拘束は経路によらず掛ける】: 占有率は物理的に区間内。joint (持ち上げ経路) だけに
        #   拘束を付けると、**実データで検証済みの単一ヒストグラム経路が無拘束のまま**になる。
        #   実 fluoroapatite で occ 0.68-2.24 という非物理解へ落ちた実績がある。
        bounded = site.occupancy
        if (
            bounded.refine
            and not bounded.is_reference
            and bounded.minimum is None
            and bounded.maximum is None
        ):
            bounded = replace(bounded, minimum=0.0, maximum=1.0)
        occ = (
            render_param(Param.reference(occ_expr))
            if occ_expr
            else render_param(named(bounded, "occ"))
        )
        beq_name = shared.get((phase.phase_name, f"beq.{site.label}"))
        beq = (
            render_param(Param.reference(beq_name))
            if beq_name
            else render_param(named(site.beq, "beq"))
        )
        return (
            f"{_INDENT_PHASE}site {site.label}"
            f" x {coord('x', site.x)} y {coord('y', site.y)} z {coord('z', site.z)}"
            f" occ {site.element} {occ} beq {beq}"
        )

    @staticmethod
    def _size_strain_lines(terms: PhaseHistogramTerms) -> list[str]:
        """結晶子サイズ・微小歪みの行 (構造でも Pawley でも同じ)。"""
        return [
            f"{_INDENT_PHASE}{macro}({_macro_name(param)}, {_fmt(param.value)})"
            for macro, param in (
                ("CS_L", terms.size_lorentzian), ("Strain_L", terms.strain_lorentzian)
            )
            if param is not None
        ]

    def _str_block(
        self,
        phase: TopasPhase,
        terms: PhaseHistogramTerms,
        shared: Mapping[tuple[str, str], str],
        index: int = 0,
    ) -> list[str]:
        lines = [f"{_INDENT_HIST}{'hkl_Is' if self.pawley else 'str'}"]
        name = phase.phase_name
        # 常に引用する (Tutorial INP の作法。空白や記号を含む相名でも壊れない)。
        lines.append(f'{_INDENT_PHASE}phase_name "{name}"')
        lines.append(f"{_INDENT_PHASE}space_group {phase.space_group}")
        strain = dict(terms.cell_strain or {})
        for axis, eps in sorted(strain.items()):
            # 【共有セルが前提】: ε は「共有した格子からのこの xdd 分のずれ」なので、
            #   持ち上げていない (単一ヒストグラムの) 格子に張ると格子そのものと縮退する。
            #   黙って落とすと「段を適用したのに何も変わっていない」= 無言 no-op になる。
            if not shared.get((name, f"cell.{axis}")) or not eps.name:
                raise ValueError(
                    f"格子オフセット {eps.name or axis} は共有セル (joint) にしか張れません: "
                    f"相 {name} の {axis} 軸は持ち上げられていません"
                )
            # 宣言は**使う str ブロックの中**に置く (TOF の幅パラメータと同じ作法)。
            lines.append(f"{_INDENT_PHASE}prm {render_param(eps)}")
            if self.results_path and eps.refine and not self.pawley:
                # 【解放しているときだけ出す】: 固定値まで出すと、revert された段や
                #   `freeze_others` の後で「精密化した ε が 0 だった」と読めてしまう
                #   (原子の出版値と同じ規律)。
                # 【ε は出版値】: 温度差をどれだけ吸収したかはこの値でしか読めない。
                #   キーに ``h{index}`` を混ぜる — ε は**ヒストグラムごと**の量なので、
                #   相名+軸だけだと joint で後勝ちになりどの xdd の値か分からなくなる。
                lines.append(
                    f'{_INDENT_PHASE}Out({eps.name}, '
                    f'"cell_strain\t{name}\t{axis}\th{index}\t%.8f", "\t%.8f\n")'
                )
        for axis, param in phase.cell.items():
            prm = shared.get((name, f"cell.{axis}"))
            if prm:
                eps = strain.get(axis)
                value = render_param(
                    Param.reference(f"{prm} * (1 + {eps.name})" if eps else prm)
                )
            else:
                # 【名前を付ける】: 名前付きなら `Out(<name>, …)` で**値と esd**を回収できる。
                #   無名の `@` は Out から参照できず、精密化後セルが取り出せない。
                #   結果出力を要求していないときは付けない (INP を無駄に汚さない)。
                named = (
                    replace(param, name=f"{_slug(name)}_{axis}")
                    if (self.results_path and not param.name)
                    else param
                )
                value = render_param(named)
            lines.append(f"{_INDENT_PHASE}{axis} {value}")
        site_slugs = _site_slugs(phase)
        for site in () if self.pawley else phase.sites:
            lines.append(self._site_line(phase, site, shared, site_slugs[site.label]))
        if terms.peak_type:
            # ピーク形状は str ブロック内でなければ TOPAS が解決できない (実測)。
            # TOF は幅パラメータの宣言を伴う複数行になるので改行を許す。
            lines.extend(
                f"{_INDENT_PHASE}{part}" for part in terms.peak_type.splitlines() if part
            )
        if self.pawley:
            # 反射の一覧は TOPAS が空間群と格子から作る (強度は全て独立な変数)。
            return lines + self._size_strain_lines(terms)
        scale = terms.scale or Param(DEFAULT_SCALE)
        scale_name = scale_param_name(name, index)
        if self.results_path and not scale.name:
            # 【名前を付ける】: 無名の `@` は `Out()` から指せない。名前を付けずに Out だけ
            #   書くと TOPAS が ``Uninitialized_Variable`` で異常終了する (実測)。
            # 【ヒストグラム索引を混ぜる】: scale は**相とヒストグラムの組**に属する量
            #   (`PhaseHistogramTerms`)。TOPAS のパラメータ名は大域なので、相名だけで命名すると
            #   joint (X 線+中性子) で 2 本の xdd が同名を宣言し、**別々であるべき scale が
            #   強制的に連結される**。TCHZ (`tchz_line` の tag) と同じ対処。
            scale = replace(scale, name=scale_name)
        locked = dict(self.content_constraint)
        dependent = self.content_constraint[-1][0] if self.content_constraint else None
        if name == dependent:
            # 【相間拘束の従属側】: scale を式にする (段で解放されない)。名前は Out が値を出すのに要る。
            terms_expr = " + ".join(
                f"{c!r} * {scale_param_name(other, index)} * {_volume_name(other, index)}"
                for other, c in self.content_constraint[:-1]
            )
            lines.append(
                f"{_INDENT_PHASE}scale {scale.name or scale_name} "
                f"=-({terms_expr}) / ({locked[name]!r} * {_volume_name(name, index)});"
            )
        else:
            lines.append(f"{_INDENT_PHASE}scale {render_param(scale)}")
        lines.extend(self._size_strain_lines(terms))
        if terms.preferred_orientation:
            lines.append(f"{_INDENT_PHASE}{terms.preferred_orientation}")
        # 【相分率】: MVW は質量/体積/**重量分率**を返す。Scale ではなく wt% であることが重要
        #   (KMnFe operando の教訓: 相分率は Scale であって wt% でない — 取り違えると描像が変わる)。
        # 【ヒストグラム索引を混ぜる】: MVW の重量分率は xdd ごとに計算される per-histogram の
        #   出力。相名だけで命名すると joint で 2 本の xdd が同名を宣言して衝突する。
        wt_name = f"mvw_wt_{_slug(name)}_h{index}"
        # 相間拘束の相は胞体積に名前を付ける (従属側の scale の式が参照する)。
        volume = f"{_volume_name(name, index)} 0" if name in locked else "0"
        lines.append(f"{_INDENT_PHASE}MVW(0, {volume}, {wt_name} 0)")
        # 【出版値は先頭ヒストグラム由来】: 相分率は GSAS 経路も「先頭ヒストグラム」の
        #   契約なので揃える。joint で xdd ごとに同じレコードキーを書くと、パーサ側で
        #   後勝ちになりどちらの値か分からなくなる。
        if self.results_path and index == 0:
            # 【値と esd を 1 行に】: 値側の書式に改行を入れると esd が次行へ落ちる (実測)。
            #   1 レコード 1 行にしておくとパーサが行単位で完結する。
            lines.append(
                f'{_INDENT_PHASE}Out({wt_name}, "wt_frac\\t{name}\\t%.8f", "\\t%.8f\\n")'
            )
            # 【Scale そのものも出す】: `phase_fractions` は **Scale を和=1 に正規化した値**で、
            #   `phase_weight_fractions` (wt%) とは**相互変換できない別量** (model.py の注記:
            #   単位胞質量が相間で違うと乖離し、換算係数は存在しない)。wt% で代用できないので
            #   Scale を独立に回収する。空のままだと相分率の不一致検査が静かに空振りする。
            lines.append(
                f'{_INDENT_PHASE}Out({scale.name or f"{_slug(name)}_scale"}, '
                f'"scale_val\\t{name}\\t%.8f", "\\t%.8f\\n")'
            )
            # 【構造の出版値は先頭ヒストグラムで 1 回だけ】: 構造は全ヒストグラムで共有される
            #   1 つの量なので、xdd ごとに Out すると同じレコードが重複して書かれる。
            if index == 0:
                lines.extend(self._structure_out_lines(phase, shared))
        lines.extend(f"{_INDENT_PHASE}{extra}" for extra in terms.extras)
        lines.extend(f"{_INDENT_PHASE}{extra}" for extra in phase.extras)
        if self.witness_dump and index == 0:
            # 【str の最後に置く】: ``phase_out`` は以降の ``Out(...)`` の書き先も切り替える
            #   (実測: 後続の wt_frac 等が反射ファイルへ流れた)。この相の Out を先に済ませ、
            #   後続の相の Out が混ざっても拾わないよう、レコードに ``refl`` の印を付ける。
            k = self.phases.index(phase)
            lines.append(
                f'{_INDENT_PHASE}phase_out "{witness_reflection_file(k)}" load out_record '
                f'out_fmt out_eqn {{ "{WITNESS_REFLECTION_TAG}\\t%.6f\\n" = Xo; }}'
            )
        return lines

    def _structure_out_lines(
        self, phase: TopasPhase, shared: Mapping[tuple[str, str], str]
    ) -> list[str]:
        """構造 (セル・座標・占有率・beq) の出版値を ``Out()`` で回収する行。

        **持ち上げた名前も必ず出す**: joint では構造が共有 ``prm`` になるが、出力は同じだけ
        必要である。「持ち上げたから」と skip すると **joint でセルが 1 度も出力されず**
        ``refined_cells``/``cell_esd``/``atom_*`` が静かに空になる (実測)。
        参照式 (従属軸) だけは独立変数から復元できるので出さない。
        """
        lines: list[str] = []
        name = phase.phase_name

        def prm_for(key: str, param: Param, fallback: str) -> "str | None":
            hoisted = shared.get((name, key))
            if hoisted:
                # 【式でもよい】: ``macro Out(eqn, fmt, fmt_err)`` は**変数名でなく式**を取る。
                #   混合占有の相補サイト (``1-x``) もそのまま出せ、esd も伝播する (実測)。
                #   識別子に限ると相補サイトの出版値が**静かに欠落**する。
                return hoisted
            return None if param.is_reference else (param.name or fallback)

        for axis, param in phase.cell.items():
            if param.is_reference and not shared.get((name, f"cell.{axis}")):
                continue
            prm = prm_for(f"cell.{axis}", param, f"{_slug(name)}_{axis}")
            if prm:
                lines.append(
                    f'{_INDENT_PHASE}Out({prm}, '
                    f'"cell\\t{name}\\t{axis}\\t%.8f", "\\t%.8f\\n")'
                )
        # 【原子の出版値】: 座標・占有率・beq を esd 付きで回収する。**esd の無い精密化値は
        #   出版できない**うえ、「Rwp は下がったが占有率が非物理」を検出する唯一の手段でもある。
        #   解放していないものは ``coord``/``occ``/``beq`` に出さない (固定値を「精密化した」と
        #   読ませない)。
        site_slugs = _site_slugs(phase)
        grouped = _grouped_labels(phase)  # 相ごとに 1 回 (サイトごとに組み直さない)
        for site in phase.sites:
            stem = f"{_slug(name)}_{site_slugs[site.label]}"
            dependents = _dependent_axes(site)
            for axis, param in (("x", site.x), ("y", site.y), ("z", site.z)):
                tie = dependents.get(axis)
                if tie is not None:
                    # 【従属軸は主軸の式で出す】 (#250): ``Out`` は式を取り esd も伝播する。
                    #   精密化したかは主軸の解放で決まる (従属軸の `Param` は解放されない)。
                    lead = _coord_symbol(phase, site, tie.lead, shared, stem)
                    param = replace(param, refine=getattr(site, tie.lead).refine)
                    prm: "str | None" = _tie_expression(lead, tie)
                else:
                    prm = prm_for(f"site.{site.label}.{axis}", param, f"{stem}_{axis}")
                if not prm and param.is_reference:
                    # 【参照式の座標も値は出す】: ``x =式;`` の式を ``Out`` にそのまま渡す
                    #   (``Out`` は式を取る — 混合占有の ``1-x`` と同じ)。格子の従属軸と違い
                    #   結果側に独立変数から復元する手段が無いので、出さないと原子ごと消える。
                    #   段階フラグは参照を解放しない (`flags._set_refine`) ので、通常は
                    #   ``coord_unrefined`` (su 無し) になる — 依存先が精密化されていても su は
                    #   名乗らない (決まっていない側に倒す)。
                    prm = param.expression
                if not prm:
                    continue
                if param.refine:
                    lines.append(
                        f'{_INDENT_PHASE}Out({prm}, '
                        f'"coord\\t{name}\\t{site.label}\\t{axis}\\t%.8f", "\\t%.8f\\n")'
                    )
                else:
                    # 【解放していない軸も値は要る】: 座標は三つ組でしか使えない (CIF・BVS・
                    #   一致判定)。出さないと結果側に欠けた軸ができ、0.0 で埋められていた
                    #   (実 PbSO4 の S が (0.0633, 0.0, 0.6843))。値は **TOPAS 自身に評価させる**
                    #   — 持ち越し値・共有 prm・式で結んだ座標を Python 側で解き直さずに済む。
                    #   別キーにして esd 書式を付けないのは、精密化値と読ませないため。
                    lines.append(
                        f'{_INDENT_PHASE}Out({prm}, '
                        f'"coord_unrefined\\t{name}\\t{site.label}\\t{axis}\\t%.8f\\n")'
                    )
            # 【グループサイトの解放フラグは相側にある】: 混合占有/等値サイトの `Param.refine`
            #   は常に False で、解放は共有 prm 側 (`release_*_groups`) が持つ。site 側だけを
            #   見ると**グループ化した占有率の出版値が静かに欠落する** (実 garnet で実測)。
            in_occ_group = (site.label, "occ") in grouped
            prm = prm_for(f"occ.{site.label}", site.occupancy, f"{stem}_occ")
            if site.occupancy.refine or (in_occ_group and phase.release_occupancy_groups):
                if prm:
                    lines.append(
                        f'{_INDENT_PHASE}Out({prm}, '
                        f'"occ\\t{name}\\t{site.label}\\t%.8f", "\\t%.8f\\n")'
                    )
            elif prm or site.occupancy.is_reference:
                # 【解放していない占有率も値は要る】 (FR-318): x = Σ occ·mult/Z は可動イオンの占有率を
                #   固定したままでも計算する (fix モード・診断)。GSAS は全原子の占有率を返す (esd は
                #   None)。座標の ``coord_unrefined`` と同じく別キーにし、esd 書式を付けない
                #   (精密化値と読ませない)。値は TOPAS 自身に評価させる (持ち越し値・組の式を解き直さない)。
                lines.append(
                    f'{_INDENT_PHASE}Out({prm or site.occupancy.expression}, '
                    f'"occ_unrefined\\t{name}\\t{site.label}\\t%.8f\\n")'
                )
            in_beq_group = (site.label, "beq") in grouped
            beq_group_released = (
                in_beq_group and phase.release_beq_groups and phase.beq_released(site.label)
            )
            prm = prm_for(f"beq.{site.label}", site.beq, f"{stem}_beq")
            if site.beq.refine or beq_group_released:
                if prm:
                    lines.append(
                        f'{_INDENT_PHASE}Out({prm}, '
                        f'"beq\\t{name}\\t{site.label}\\t%.8f", "\\t%.8f\\n")'
                    )
            elif prm or site.beq.is_reference:
                # 【解放していない beq も値は要る】: GSAS は全原子の Uiso を返す (esd は None)。
                #   以前の TOPAS は uiso 段を受理しない run (実 PbSO4) で ``atom_uiso == {}`` になり、
                #   エンジン間の一致判定・CIF・BVS が「Uiso が無い」で縮退していた。占有率の
                #   ``occ_unrefined`` と同じく別キー・esd 書式なし・値は TOPAS 自身に評価させる。
                lines.append(
                    f'{_INDENT_PHASE}Out({prm or site.beq.expression}, '
                    f'"beq_unrefined\\t{name}\\t{site.label}\\t%.8f\\n")'
                )
        return lines

    def _histogram_block(
        self, index: int, hist: TopasHistogram, shared: Mapping[tuple[str, str], str]
    ) -> list[str]:
        lines: list[str] = []
        if hist.is_tof:
            # 【``TOF_XYE`` マクロを使わず展開形を書く】: マクロは計算格子
            #   (``x_calculation_step``) を引数で受け取るが、こちらはデータから算出した値を
            #   後段で自前に置きたい (マクロへ 0 を渡すと
            #   ``x_calculation_step too small or not defined`` で異常終了する)。
            #   ``neutron_data`` はマクロの中身をそのまま写す (重みは下の `_weighting_line`)。
            #   格子の値そのものについては `TopasHistogram.calculation_step` を参照
            #   (**適応式は使えない** — 計算ピークがデータ範囲の外へ出ると同じエラーになる)。
            lines.append(f'xdd "{hist.data_path}" xye_format')
            if hist.is_neutron:
                lines.append(f"{_INDENT_HIST}neutron_data")
            lines.append(
                f"{_INDENT_HIST}x_calculation_step {_fmt(hist.calculation_step)}"
            )
        else:
            lines.append(f'xdd "{hist.data_path}"')
            lines.append(
                f"{_INDENT_HIST}x_calculation_step {_fmt(hist.calculation_step)}"
            )
            if hist.is_neutron:
                lines.append(f"{_INDENT_HIST}neutron_data")
        if hist.is_tof and hist.tof_calibration:
            cal = hist.tof_calibration
            # 【係数の対応は Zero → 定数・difC → d・difA → d²】: 取り違えると (#174 で
            #   TOF_x_axis_calibration の引数順を誤った) **ピーク位置がまったく別の d 依存になる**。
            #   ピークは「どこかに立つ」ので tc.exe は正常終了し、Rwp だけが悪い状態で完走する。
            # 【difB/d も書く】: GSAS の位置式は ``Zero + difC·d + difA·d² + difB/d``
            #   (G2lattice.Dsp2pos) だが ``TOF_x_axis_calibration`` マクロは 3 項まで。落とすと
            #   長 d ほど位置がずれる (実 POWGEN 2.665 Å バンクの difB = 43.7 µs は d=1 Å で
            #   分解能を超える; #179)。マクロの中身 (``pk_xo``) を自前で書く。``difc_h{i}`` は
            #   ``TOF_Exponential`` が名前で参照するので同じ名前で宣言する。
            for name, key in (("t0", "zero"), ("difc", "difc"), ("difa", "difa"), ("difb", "difb")):
                lines.append(f"{_INDENT_HIST}prm !{name}_h{index} {_fmt(cal.get(key, 0.0))}")
            lines.append(
                f"{_INDENT_HIST}pk_xo = t0_h{index} + difc_h{index} D_spacing"
                f" + difa_h{index} D_spacing^2 + difb_h{index} / D_spacing;"
            )
        lines.extend(f"{_INDENT_HIST}{line}" for line in hist.preamble)
        lines.append(f"{_INDENT_HIST}{_weighting_line(hist)}")
        if hist.two_theta_limits is not None:
            low, high = hist.two_theta_limits
            lines.append(f"{_INDENT_HIST}start_X {_fmt(low)}")
            lines.append(f"{_INDENT_HIST}finish_X {_fmt(high)}")
        for low, high in hist.excluded_regions:
            lines.append(f"{_INDENT_HIST}exclude {_fmt(low)} {_fmt(high)}")
        if hist.background is not None:
            count = hist.background_coeffs
            carried = list(hist.background_values[:count])
            values = carried + [hist.background.value] * (count - len(carried))
            coeffs = " ".join(_fmt(value) for value in values)
            prefix = "@ " if hist.background.refine else ""
            lines.append(f"{_INDENT_HIST}bkg {prefix}{coeffs}")
        lines.extend(f"{_INDENT_HIST}{extra}" for extra in hist.extras)
        lines.extend(self._results_block(index))
        if self.witness_dump and index == 0:
            # 点ごとの (x, Yobs, Ycalc, σ, 重み)。印 ``fit`` の行だけを読む (後続の Out が混ざりうる)。
            # 重みは TOPAS 自身の ``Get(weighting)``: ``exclude`` の点も Ycalc = 0 で書かれ、
            # 除外は指定より半ステップ広い (実測) ので、Python 側で境界を再現せずこれで切る。
            lines.append(
                f'{_INDENT_HIST}xdd_out "{WITNESS_FIT_FILE}" load out_record out_fmt out_eqn '
                f'{{ "{WITNESS_FIT_TAG}\\t%.6f" = X; "\\t%.8g" = Yobs; "\\t%.8g" = Ycalc; '
                f'"\\t%.8g" = SigmaYobs; "\\t%.10g\\n" = Get(weighting); }}'
            )
        for phase in self.phases:
            lines.append("")
            terms = hist.phase_terms.get(phase.phase_name, PhaseHistogramTerms())
            lines.extend(self._str_block(phase, terms, shared, index))
        return lines

    # ------------------------------------------------------------ 公開 API

    def render(self) -> str:
        """INP テキストを決定論的に生成する (持ち越した精密化値を宣言へ反映する)。"""
        return self.render_with_report()[0]

    def render_with_report(self) -> "tuple[str, tuple[str, ...]]":
        """``(INP テキスト, 反映されなかった持ち越し値の名前 [昇順])`` を返す。

        2 つ目は持ち越した値のうち**この文書に宣言が無く反映されなかった**名前で、正常なら
        空。例外は ``freeze_others`` が球面調和の行を落としたときの係数名で、それ以外が
        並ぶなら**名前の付け方が段の間でずれて値が黙って捨てられている** (#218 が直した
        「出発値から解き直す」の再発) ので、engine はこれを ledger に残す。
        """
        text, placed = _apply_carried_values(self._render_unvalued(), self.carried_values)
        return text, tuple(sorted(set(self.carried_values) - placed))

    def _render_unvalued(self) -> str:
        """持ち越し値を反映する前の INP テキスト。"""
        share = len(self.histograms) > 1
        shared_lines, shared = _shared_prm_plan(self.phases, share=share)
        group_lines, group_map = _group_prm_plan(self.phases)
        shared = {**shared, **group_map}
        # 名前付きの式 (従属 prm ``prm name = expr;``) は名前も書く (`render_param` は参照の式だけを返す)。
        own_lines = [
            f"prm {p.name} {render_param(p)}" if p.is_reference and p.name else f"prm {render_param(p)}"
            for p in self.shared_params
        ]
        lines = self._header()
        if shared_lines or group_lines or own_lines:
            lines.append("")
            lines.extend(shared_lines)
            lines.extend(group_lines)
            lines.extend(own_lines)
        for index, hist in enumerate(self.histograms):
            lines.append("")
            lines.extend(self._histogram_block(index, hist, shared))
        return "\n".join(lines) + "\n"

    def with_updates(self, **kw: object) -> "TopasDocument":
        return replace(self, **kw)  # type: ignore[arg-type]
