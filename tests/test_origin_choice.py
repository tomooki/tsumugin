"""原点の選択が 2 通りある空間群の設定判定 (#293) — バックエンド非依存の部分。

Fd-3m 等 24 の空間群は原点の選び方が 2 通りあり (ITA の origin choice 1 / 2)、**同じ記号・同じ座標でも
設定が違えば別の構造**になる。実測 (2026-11-21):

- TOPAS は記号だけなら**原点 1** と読む (``Fd-3m`` の ``.sg`` に ``-x,-y,-z`` が無い)。``:2`` で原点 2。
  ``:1`` は tc.exe が異常終了する。24 群すべてで同じ (``Ccce`` は受け付けない → ``Ccca``)。
- GSAS-II は**常に原点 2** で読む。対称操作ループがあれば原点 1 を見抜いて座標をずらすが、無ければ
  ``F d -3 m`` も ``F d -3 m :1`` も原点 2 として読む (Si の原点 1 座標が 16c・多重度 16 になる)。

したがって設定記号も対称操作ループも無い CIF は**どちらのエンジンでも黙って別の構造になりうる**。
判定できないものは止める (#219 の「黙って凍結しない」と同方針)。
"""

from __future__ import annotations

import pytest

from tsumugin.errors import OriginChoiceError, TsumuginError
from tsumugin.origin_choice import resolve_origin_choice

# Fd-3m の対称操作の抜粋 (TOPAS の Sg/fd-3m.sg・fd-3mq2.sg から; 判定に効くのは反転を含む行)。
_ORIGIN1_OPS = ("x, y, z", "-x+1/4, -y+1/4, -z+1/4", "x, y+1/2, z+1/2", "-x+1/4, -y+3/4, -z+3/4")
_ORIGIN2_OPS = ("x, y, z", "-x, -y, -z", "x, y+1/2, z+1/2", "-x, -y+1/2, -z+1/2")


@pytest.mark.parametrize(
    ("hm", "expected"),
    [
        ("F d -3 m :1", 1),
        ("F d -3 m :2", 2),
        ("Fd-3m:2", 2),
        ("F d -3 m:1", 1),
        # ICSD は原点 1 / 2 を末尾の S / Z で書く。
        ("F d -3 m S", 1),
        ("F d -3 m Z", 2),
    ],
)
def test_setting_suffix_decides_the_origin(hm, expected):
    choice = resolve_origin_choice(hm, 227, ())
    assert choice.choice == expected
    assert choice.base == "Fd-3m"
    assert choice.source == "suffix"


@pytest.mark.parametrize(("ops", "expected"), [(_ORIGIN1_OPS, 1), (_ORIGIN2_OPS, 2)])
def test_symop_loop_decides_the_origin_when_the_symbol_has_no_suffix(ops, expected):
    """原点 2 は反転中心が原点にある (``-x,-y,-z`` を含む)。原点 1 は反転が原点から外れている。"""
    choice = resolve_origin_choice("F d -3 m", 227, ops)
    assert (choice.choice, choice.source) == (expected, "symops")


def test_inversion_by_a_centring_translation_counts_as_origin_2():
    """中心並進ぶんずれた反転 (F の ``-x,-y+1/2,-z+1/2``) だけでも反転中心は原点にある。"""
    ops = ("x, y, z", "-x, -y+1/2, -z+1/2")
    assert resolve_origin_choice("F d -3 m", 227, ops).choice == 2


def test_no_suffix_and_no_symops_is_refused():
    """★#293 の (a): 記号だけでは原点を決められない — 推測しない。"""
    with pytest.raises(OriginChoiceError) as info:
        resolve_origin_choice("F d -3 m", 227, ())
    message = str(info.value)
    assert "Fd-3m" in message and ":1" in message and ":2" in message
    assert isinstance(info.value, TsumuginError)  # ② が縮退させるドメインエラー
    assert isinstance(info.value, ValueError)


def test_symops_without_any_inversion_cannot_decide():
    """恒等操作だけ等、反転を含まない (不完全な) ループからは原点を言えない — 原点 1 と決めつけない。"""
    with pytest.raises(OriginChoiceError):
        resolve_origin_choice("F d -3 m", 227, ("x,y,z",))


@pytest.mark.parametrize(("hm", "ops"), [("F d -3 m :1", _ORIGIN2_OPS), ("F d -3 m :2", _ORIGIN1_OPS)])
def test_suffix_contradicting_the_symop_loop_is_refused(hm, ops):
    with pytest.raises(OriginChoiceError):
        resolve_origin_choice(hm, 227, ops)


def test_it_number_symbol_is_recognised():
    assert resolve_origin_choice("227:2", 227, ()).base == "227"
    with pytest.raises(OriginChoiceError):
        resolve_origin_choice("227", 227, ())


@pytest.mark.parametrize(
    ("hm", "base"),
    [
        ("F 41/d -3 2/m :2", "Fd-3m"),  # 完全記号
        ("C c c e :1", "Ccca"),  # 2002 年以降の記号 (TOPAS は Ccce を受け付けない, 実測)
        ("P n c b :2", "Pncb"),  # 斜方晶の非標準軸設定
        ("I 41/a m d :2", "I41/amd"),
        ("P 4/n m m :1", "P4/nmm"),
        ("P n -3 :2", "Pn-3"),
        ("F d 3 m :2", "Fd-3m"),  # 旧記号
    ],
)
def test_symbol_spellings_map_to_the_short_symbol(hm, base):
    assert resolve_origin_choice(hm, None, ()).base == base


@pytest.mark.parametrize("hm", ["P n m a", "F m -3 m", "P 63/m", "R -3 m :H"])
def test_single_origin_groups_pass_through(hm):
    choice = resolve_origin_choice(hm, None, ())
    assert choice.choice is None
    assert choice.source == "single"


def test_unrecognised_symbol_with_a_two_origin_it_number_is_refused():
    """IT 番号は 2 通りの群なのに記号を表で引けない — どちらの設定を書くべきか言えない。"""
    with pytest.raises(OriginChoiceError):
        resolve_origin_choice("P 4/m", 227, ())


def test_missing_symbol_read_as_p1_falls_back_to_the_it_number():
    """CIF の読み手は H-M 名が無いと ``"P 1"`` を既定にする — IT 番号とループで決める (レビュー指摘)。"""
    choice = resolve_origin_choice("P 1", 227, _ORIGIN2_OPS)
    assert (choice.base, choice.choice) == ("227", 2)
    with pytest.raises(OriginChoiceError):
        resolve_origin_choice("P 1", 227, ())  # ループも無ければ決められない


def test_centring_is_also_taken_from_the_loop_itself():
    """IT 番号の記号 (``227``) は標準設定の格子 (F) で中心並進ぶんずれた反転を読む。"""
    ops = ("x,y,z", "x,y+1/2,z+1/2", "-x,-y+1/2,-z+1/2")
    assert resolve_origin_choice("227", 227, ops).choice == 2


def test_unreadable_symop_rows_are_skipped():
    assert resolve_origin_choice("F d -3 m", 227, ("x,y,z", "x,y", "-x,-y,-z")).choice == 2


@pytest.mark.parametrize(("hm", "base"), [("A e a a :1", "Abaa"), ("B b e b :1", "Bbcb")])
def test_e_glide_spellings_of_the_other_settings(hm, base):
    assert resolve_origin_choice(hm, 68, ()).base == base


@pytest.mark.parametrize("hm", ["I 41/a m d", "I4_1/amd", "I 4_1/a m d"])
def test_subscript_underscore_spelling_is_recognised(hm):
    """pymatgen / Materials Project の ``I4_1/amd`` も同じ群 (以前は 141 と並ぶと記号を読めずに止めた)。"""
    ops = ("x,y,z", "-x,-y,-z")
    choice = resolve_origin_choice(hm, 141, ops)
    assert (choice.base, choice.choice) == ("I41/amd", 2)
    assert resolve_origin_choice(hm + " :2", None, ()).base == "I41/amd"


@pytest.mark.parametrize("hm", ["F d -3 m :1", "F d -3 m :2", "F d -3 m"])
def test_loop_without_inversion_is_refused_even_with_a_suffix(hm):
    """24 群はすべて中心対称 — 反転を含まないループは不完全で、多重度も設定も読めない (両エンジン)。"""
    with pytest.raises(OriginChoiceError, match="不完全"):
        resolve_origin_choice(hm, 227, ("x, y, z", "x, y+1/2, z+1/2"))


def test_origin_choice_error_is_an_invalid_phase_spec():
    """multistart / search のファンアウトは InvalidPhaseSpecError を発散に吸わず呼び手へ上げる。"""
    from tsumugin.errors import InvalidPhaseSpecError

    assert issubclass(OriginChoiceError, InvalidPhaseSpecError)


def test_inversion_at_a_nonstandard_origin_is_refused():
    """反転中心が原点 1 (Fd-3m は 1/8) にも原点 2 (0) にも無いループを原点 1 と決めつけない。"""
    with pytest.raises(OriginChoiceError, match="原点 1 にも原点 2 にも"):
        resolve_origin_choice("F d -3 m", 227, ("x,y,z", "-x+0.1,-y,-z"))


def test_uppercase_symops_are_read():
    """SHELX 流の大文字 (``-X,-Y,-Z``) は読み手が零行列にする — 小文字にしてから読む。"""
    assert resolve_origin_choice("F d -3 m", 227, ("X,Y,Z", "-X,-Y,-Z")).choice == 2


def test_a_stray_translation_in_the_loop_is_not_taken_as_centring():
    """P 格子に紛れ込んだ ``x+1/2,y+1/2,z+1/2`` で原点 1 の反転を原点 2 と読まない。"""
    ops = ("x,y,z", "x+1/2,y+1/2,z+1/2", "-x+1/2,-y+1/2,-z+1/2")
    assert resolve_origin_choice("P n n n", 48, ops).choice == 1


@pytest.mark.parametrize(
    ("hm", "ops"),
    [("C c c e :2", ()), ("C c c e", ("x,y,z", "-x,-y,-z")), ("A e a a Z", ())],
)
def test_e_glide_symbol_cannot_name_origin_2(hm, ops):
    """Ccce:2 は Ccca:2 と Cccb:2 のどちらか言えない (原点 2 は操作が違う, TOPAS で実測)。"""
    with pytest.raises(OriginChoiceError, match="e 映進"):
        resolve_origin_choice(hm, 68, ops)


@pytest.mark.parametrize(
    ("hm", "base", "choice"),
    [
        ("P 2/n 2/c 2/b :2", "Pncb", 2),  # 非標準軸設定の完全記号
        ("A 2/e 2/a 2/a :1", "Abaa", 1),  # e 映進の完全記号
        ("P 21/m 21/m 2/n :1", "Pmmn", 1),
        ("I 41/a 2/m 2/d Z", "I41/amd", 2),
        ("F d -3 m (origin choice 2)", "Fd-3m", 2),  # 括弧書きの設定
        ("F d -3 m (Origin 1)", "Fd-3m", 1),
    ],
)
def test_full_symbols_and_origin_notes_are_read(hm, base, choice):
    result = resolve_origin_choice(hm, None, ())
    assert (result.base, result.choice) == (base, choice)


@pytest.mark.parametrize("hm", ["P 1 21/c 1", "P 42/m n m", "P 63/m m c"])
def test_full_symbol_folding_does_not_capture_single_origin_groups(hm):
    assert resolve_origin_choice(hm, None, ()).choice is None


def test_refusal_suggests_the_spaced_suffix_gsas_can_read():
    """GSAS-II は ``Fd-3m:2`` を読めない — 案内は CIF の記号に空白付きの ' :2' を足す形にする。"""
    with pytest.raises(OriginChoiceError) as info:
        resolve_origin_choice("F d -3 m", 227, ())
    assert "'F d -3 m :2'" in str(info.value)


def test_it_number_symbol_tolerates_whitespace():
    """番号の記号の空白も畳む (以前の正規表現の打ち間違いは空白でなく 's' を消していた)。"""
    assert resolve_origin_choice("2 27 :2", None, ()).base == "227"



def test_origin_2_by_it_number_68_alone_is_refused():
    """番号 68 は Ccca:2 と Cccb:2 のどちらか言えない (原点 2 の操作が違う)。原点 1 は同じなので通す。"""
    with pytest.raises(OriginChoiceError, match="e 映進"):
        resolve_origin_choice("68 :2", None, ())
    assert resolve_origin_choice("68 :1", None, ()).choice == 1


@pytest.mark.parametrize("number", [50, 59, 68])
def test_number_only_with_a_loop_cannot_name_the_axis_setting(number):
    """番号だけ + ループ: Pban/Pncb 等のどの軸設定のループかを番号は言わない (原点 2 の反転は
    どの設定でも原点にあるので反転からも区別できない) — 標準設定と決めつけない。"""
    with pytest.raises(OriginChoiceError, match="軸設定"):
        resolve_origin_choice("P 1", number, ("x,y,z", "-x,-y,-z"))


def test_number_only_with_a_loop_is_fine_without_axis_variants():
    assert resolve_origin_choice("P 1", 227, ("x,y,z", "-x,-y,-z")).choice == 2


@pytest.mark.parametrize("hm", ["?", "."])
def test_cif_unknown_symbol_falls_back_to_the_it_number(hm):
    choice = resolve_origin_choice(hm, 227, ("x,y,z", "-x,-y,-z"))
    assert (choice.base, choice.choice) == ("227", 2)


def test_stacked_setting_markers_are_all_removed():
    """'F d -3 m S (origin choice 1)' — 印を 1 つだけ外すと記号を読めず、原点 1 通りの群と取り違えた。"""
    choice = resolve_origin_choice("F d -3 m S (origin choice 1)", None, ())
    assert (choice.base, choice.choice) == ("Fd-3m", 1)


def test_conflicting_setting_markers_are_refused():
    with pytest.raises(OriginChoiceError, match="食い違います"):
        resolve_origin_choice("F d -3 m Z (origin choice 1)", None, ())


def test_non_finite_symbol_is_not_a_number():
    """'inf' は float は通るが int で OverflowError — 記号として扱い原点 1 通りの群とする。"""
    from tsumugin.origin_choice import two_origin_standard

    assert two_origin_standard("inf") is None


def test_loop_with_both_origin_inversions_names_the_mix():
    with pytest.raises(OriginChoiceError, match="混在"):
        resolve_origin_choice("F d -3 m", None, ("x,y,z", "-x,-y,-z", "-x+1/4,-y+1/4,-z+1/4"))
