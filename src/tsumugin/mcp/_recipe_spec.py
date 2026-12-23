"""JSON 段階解放レシピ spec ↔ `RefinementStage` 変換の共有ヘルパ (Issue #101/#114)。

`AnalysisInput.extra_stages` (`refine_loop/action.py`) と `make_gsas_runner(recipe=...)`
(`insitu/engine.py`) は ① に存在するのに、② (`rietveld_tools.auto_rietveld`/
`refine_with_revisions` と `insitu_tools.sequential_rietveld` の instrument spec) から JSON で
届かなかった (③ は callable を送れないため; CLAUDE.md §4.5 到達可能性)。

本モジュールは "stages" JSON (``[{"label": str, "flags": {...}, "note": str}, ...]``) を
`RefinementStage` タプルへ変換する**唯一の実装**とし、`rietveld_tools`/`insitu_tools` が共有する
(二重実装を作らない)。

**不正なキー/型は無視せず `ValueError` に正規化する** — 呼び出し側が ``{"error","error_type"}``
dict へ縮退する契約 (CLAUDE.md ② 不変条件)。黙って無視すると「呼べるが黙って間違う」
(指定した段階が静かに効かない) を再導入するため、構造的な誤りは大声で失敗させる。

``flags`` の**名前**も検証する。`engine._apply_stage` は ``if "cell" in flags`` の明示的
メンバシップ検査で消費するため、**未知のフラグ名は黙って無視される** (GSAS へ届かない)。
つまり ``"profile_lorentzain"`` のような 1 文字のタイポは、段階は走るのに何も解放されず
Rwp も動かない — ③ はこれを「この knob は効かない」と誤って学習する。これは
`repair_frames` の ``two_theta_limits`` 欠落と同じ「**呼べるが黙って間違う**」型の事故なので、
語彙を閉じた集合として持ち、未知名は許容一覧付きで大声で失敗させる (③ が自力で直せる)。
語彙が engine/recipe 側に足されたのに本表が古いままになる drift は
`tests/mcp/test_recipe_spec.py::test_known_flags_covers_engine_vocabulary` が検出する。

さらに、engine が**値を読む**フラグ (``coords``/``occupancy``/``uiso`` の元素ランク、
``freeze_others`` の keep 指定) は**値の形**も検証する (`_check_flag_value`)。名前検証だけでは
素通りするため (``{"coords": "heavy_first"}`` は正当なフラグ名の正当でない値)。失敗の見え方は
フラグごとに違い、必要な理由も違う:

- ``freeze_others`` に裸の文字列/空リストを渡すと engine は**例外を出さずに別の意味へ縮退**する
  (それぞれ「何も残さない」「凍結しない」)。ここは ② で止めないと検出手段が無い。
- 元素ランクの語彙外の値は engine 側 (`_element_rank_labels`) が `ValueError` を出すので
  黙りはしないが、③ から見えるのは revert された段と ledger の ``m7_stage_error`` だけになる。
  ② で弾けば「どの値が駄目でいつ使えるか」を**入力を送った時点で**返せる。
"""

from __future__ import annotations

from typing import Mapping, Sequence

from ..autorietveld import RefinementStage
from ..autorietveld.recipe import check_flag_false_values

__all__ = ["stage_from_dict", "stage_to_dict", "stages_from_dicts"]

#: `freeze_others` に渡せる「凍結しない名前」の閉じた語彙 (engine `_freeze_all` と同じ)。
#: ``scale``/``background`` は `_freeze_all` が元々凍結しない (常時解放) ので、残す名前として
#: 渡しても無害 — 既存の受け入れを壊さないよう語彙に含める。
FREEZE_KEEP_NAMES = frozenset(
    {"cell", "displacement", "cell_displacement", "profile", "size_strain", "atoms", "zero_offset",
     "scale", "background"}
)

#: RefinementStage の JSON 表現が許す最上位キー。それ以外はタイポ/誤用として拒否する。
_ALLOWED_STAGE_KEYS = frozenset({"label", "flags", "note"})

#: `engine._apply_stage` / `recipe.build_recipe` が実際に解釈するフラグ名の閉じた語彙。
#: **ここに無い名前は engine が黙って無視する**ため、② の入口で拒否する (上の docstring 参照)。
#: 新しいフラグを engine/recipe に足したらここにも足すこと (drift はテストが検出)。
KNOWN_STAGE_FLAGS = frozenset(
    {
        "absorption",
        "background",
        "cell",
        # 格子/選択配向を解放する相を絞る (fit-then-judge P1-1B のテンプレートが使う)。値は相名の列。
        "cell_phases",
        # 電池セルの入射面の変位 s₀ (`HistogramSpec.cell_layers`; TOPAS 経路だけ — GSAS は拒否する)。
        "cell_displacement",
        "coords",
        "displacement",
        # 段の適用前に既存の解放を落とす (`engine._apply_stage` の `flags.get("freeze_others")`)。
        # 既定の累積セマンティクスでは不要だが、"本気フィット" の順次解放/凍結手順を ③ が
        # JSON で組めるようにするため露出する (値: True または凍結しない名前の列)。
        "freeze_others",
        "hydrostatic_strain",
        "occupancy",
        "occupancy_phases",
        "phase_fraction_sum",
        "preferred_orientation",
        "preferred_orientation_phases",
        "profile",
        "profile_asymmetry",
        "profile_lorentzian",
        # その段だけ d ≥ 値 [Å] の範囲で合わせる (TOPAS 経路だけ — GSAS は engine 入口が拒否する)。
        "restrict_d_min",
        "scale",
        "size_strain",
        "tof_profile",
        "uiso",
        # ゼロ点だけを解放 (fit-then-judge P1a; `profile_lorentzian` から切り離した位置の項)。
        "zero_offset",
    }
)

#: 元素ランクで解放範囲を絞れるフラグ (`engine._element_rank_labels` が**値を読む**)。
#: 許容値は bool (全解放) か int (重い方から N 番目の元素) だけ。
_ELEMENT_RANK_FLAGS = frozenset({"coords", "occupancy", "uiso"})

#: 名前だけでなく**値の形**まで検証する理由: 上の未知フラグ名と違い、engine が読む値を誤ると
#: 例外にもならず**別の手順に化ける**。実例として `recipe.build_serious_recipe` の
#: ``element_expansion="heavy_first"`` / ``uiso_tiers=[...]`` は「engine が実元素数へ展開する」
#: 宣言だが、その展開 (WS-3 3-3) は未実装で、以前は `_element_rank_labels` の catch-all に
#: 落ちて**1 段で全原子を解放**していた。宣言と実際の手順が食い違う状態を ② の入口で止める。
_UNIMPLEMENTED_DECLARATIONS = ("heavy_first", "shared", "by_element", "individual")


def _check_flag_value(label: str, name: str, value: object) -> None:
    """フラグの**値**が engine の解釈できる形かを検証する (:raises ValueError:)。

    値を読むフラグだけを対象にする。``if "cell" in flags`` 型のフラグの ``false`` と
    ``cell``/``hydrostatic_strain``/``scale`` の非 bool は、engine 入口と共有の
    `recipe.check_flag_false_values` が `stage_from_dict` の末尾で止める (両エンジンで意味を揃える)。
    """
    if name in _ELEMENT_RANK_FLAGS:
        if isinstance(value, bool) or isinstance(value, int):
            return
        if name == "uiso" and value == "shared":
            return  # 全原子で 1 つの ADP (TOPAS 経路。GSAS は engine 入口が拒否する)
        if name == "coords" and value == "heavy":
            return  # 重い原子の座標だけ (TOPAS 経路。同上)
        extra = ""
        if isinstance(value, str) and value in _UNIMPLEMENTED_DECLARATIONS:
            extra = (
                f" — {value!r} は engine 側の展開 (WS-3 3-3) が未実装の宣言値です。"
                "実装が入るまでは bool か int のランク指定を使ってください"
            )
        raise ValueError(
            f"stage.flags[{name!r}] は bool (全解放) か int (重い方から N 番目の元素) "
            f"である必要があります ({label!r}): {value!r}{extra}"
        )
    if name == "profile_lorentzian":
        # True = 従来の X,Y,Zero。キー列 = その部分集合 (fit-then-judge P1a)。engine は列を
        # そのまま GSAS へ渡すので、語彙外のキー・空列は ② で止める (空列は「何も解放しない」
        # 段になり、真偽値として読む既存の呼び手と意味が食い違う)。
        if isinstance(value, bool):
            return
        allowed = {"X", "Y", "Zero"}
        if (
            isinstance(value, (list, tuple))
            and value
            and all(isinstance(v, str) and v in allowed for v in value)
        ):
            return
        raise ValueError(
            f"stage.flags['profile_lorentzian'] は bool か {sorted(allowed)} の非空部分集合の列"
            f" である必要があります ({label!r}): {value!r}"
        )
    if name in ("cell_phases", "preferred_orientation_phases", "occupancy_phases"):
        # 相名の非空の列。相に実在するか・対象の解放がある段かは engine 入口
        # (`recipe.check_phase_scoped_flags`) が相の一覧と照合する (ここでは相を知らない)。
        if (
            isinstance(value, (list, tuple))
            and value
            and all(isinstance(v, str) and v for v in value)
        ):
            return
        raise ValueError(
            f"stage.flags[{name!r}] は相名 (str) の非空の列である必要があります ({label!r}): {value!r}"
        )
    if name == "zero_offset":
        if isinstance(value, bool):
            return
        raise ValueError(
            f"stage.flags['zero_offset'] は bool である必要があります ({label!r}): {value!r}"
        )
    if name == "freeze_others":
        if isinstance(value, bool):
            return
        if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
            # 残す名前は engine `_freeze_all` の閉じた語彙。語彙外の名前は黙って「残さない」と
            # 読まれ、残したつもりのパラメータまで凍る (例: "zero" と綴ると Zero が凍る)。
            unknown = sorted(set(value) - FREEZE_KEEP_NAMES)
            if unknown:
                raise ValueError(
                    f"stage.flags['freeze_others'] に未知の名前 {unknown} があります ({label!r})。"
                    f"残せる名前: {sorted(FREEZE_KEEP_NAMES)}"
                )
            # 空リストは「何も残さず全部凍結」と読めるが、engine は `if keep:` で真偽を見るため
            # **凍結そのものを飛ばす** = 正反対の意味になる (例外にも ledger にも出ない)。
            # PR #129 の ``instrument.recipe: []`` と同型なので、黙って通さず綴りを教える。
            # `recipe.build_serious_recipe` が `k or True` と書いているのはこの回避。
            if not value:
                raise ValueError(
                    f"stage.flags['freeze_others'] が空リストです ({label!r})。engine はこれを"
                    "「凍結しない」と読むため、意図した「何も残さず全部凍結」の逆になります"
                    " — その意味なら true を指定してください"
                )
            return
        raise ValueError(
            f"stage.flags['freeze_others'] は bool か**凍結しない名前の列** (str のリスト) "
            f"である必要があります ({label!r}): {value!r}。engine はそれ以外を「何も残さない」"
            "へ縮退するため、指定したつもりの名前まで凍る"
        )


def _with_histogram_keys(name: str, value: object) -> object:
    """ヒストグラム番号の写像のキーを int へ戻す (JSON のキーは必ず文字列になる)。

    番号に読めないキーはそのまま残す — エンジン入口がその値を名指して拒否する。
    """
    if not isinstance(value, Mapping):
        return value
    if name == "background" and isinstance(value.get("by_index"), Mapping):
        return {**value, "by_index": _with_histogram_keys("profile", value["by_index"])}
    if name not in ("profile", "displacement"):
        return value
    return {
        int(key) if isinstance(key, str) and key.isdecimal() else key: item
        for key, item in value.items()
    }


def stage_from_dict(d: Mapping[str, object]) -> RefinementStage:
    """段階 1 つの JSON dict を `RefinementStage` へ変換する (③ からの spec 入力用)。

    :param d: ``{"label": str, "flags": dict (省略可, 既定 {}), "note": str (省略可, 既定 "")}``
    :raises ValueError: dict でない・不明なキーを含む・``label`` が非空文字列でない・
        ``flags``/``note`` の型が不正
    """
    if not isinstance(d, Mapping):
        raise ValueError(f"stage は dict である必要があります: {type(d).__name__}")
    unknown = set(d) - _ALLOWED_STAGE_KEYS
    if unknown:
        raise ValueError(
            f"stage に不明なキー {sorted(unknown)} があります "
            f"(許容キー: {sorted(_ALLOWED_STAGE_KEYS)})"
        )
    if "label" not in d:
        raise ValueError("stage は 'label' (str) が必須です")
    label = d["label"]
    if not isinstance(label, str) or not label:
        raise ValueError(f"stage.label は非空文字列である必要があります: {label!r}")
    flags = d.get("flags", {})
    if not isinstance(flags, Mapping):
        raise ValueError(
            f"stage.flags は dict である必要があります ({label!r}): {type(flags).__name__}"
        )
    # 【タイポ検出】: 未知フラグ名は engine が黙って無視する = 段階が静かに効かない。許容一覧を
    #   添えて拒否し、③ が自力で修正できるようにする ("呼べるが黙って間違う" の予防)。
    unknown_flags = set(flags) - KNOWN_STAGE_FLAGS
    if unknown_flags:
        raise ValueError(
            f"stage.flags に未知のフラグ {sorted(unknown_flags)} があります ({label!r})。"
            f"engine は未知フラグを黙って無視するため、この段階は何も解放しません "
            f"(許容フラグ: {sorted(KNOWN_STAGE_FLAGS)})"
        )
    # 【値の検証】: 名前が正しくても値が engine の語彙外だと例外にならず**別の手順に化ける**
    #   (上の `_check_flag_value` 参照)。名前順に見て決定論的な順序でエラーを出す。
    flags = {name: _with_histogram_keys(name, value) for name, value in flags.items()}
    for flag_name in sorted(flags):
        _check_flag_value(label, flag_name, flags[flag_name])
    note = d.get("note", "")
    if not isinstance(note, str):
        raise ValueError(f"stage.note は str である必要があります ({label!r}): {type(note).__name__}")
    stage = RefinementStage(label=label, flags=dict(flags), note=note)
    # 【false の意味をエンジン間で揃える】: engine 入口と同じ検査を ② でも掛け、入力を送った
    #   時点で返す (InvalidPhaseSpecError は ValueError の子 = 既存の error dict 縮退に載る)。
    check_flag_false_values([stage])
    return stage


def stages_from_dicts(
    stages: Sequence[Mapping[str, object]] | None,
) -> tuple[RefinementStage, ...]:
    """段階 spec の列を `RefinementStage` タプルへ変換する (None/空は空タプル)。

    :raises ValueError: いずれかの要素が ``stage_from_dict`` の検証に落ちるとき
    """
    if not stages:
        return ()
    return tuple(stage_from_dict(s) for s in stages)


def stage_to_dict(stage: RefinementStage) -> dict[str, object]:
    """`RefinementStage` を JSON dict へ写す (``stage_from_dict`` の逆写像, spec ハンドルの往復用)。"""
    return {"label": stage.label, "flags": dict(stage.flags), "note": stage.note}
