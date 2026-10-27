"""M12 T11: ③ 手順書の恒久ガード。

**skill は「③ への実行可能な指示」であり、誤った指示は実装バグと同等に有害** (CLAUDE.md)。
② に無い機能を書かない / 安全上重要な規律が消えないことを機械的に守る。

本ファイルのガードは**変異させて fail することを実証済**である (落ちないガードは無いより悪い)。
"""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path

import pytest

from tsumugin.mcp.tools import MCP_TOOLS

_ANALYZE = Path("plugins/tsumugin/skills/analyze/SKILL.md")


@pytest.fixture(scope="module")
def analyze_text() -> str:
    return _ANALYZE.read_text(encoding="utf-8")


def test_skill_file_exists():
    assert _ANALYZE.is_file()


def test_backend_selection_tool_is_documented(analyze_text: str):
    """可用性確認ツールが手順書に載っていること。載っていなければ ③ は使わない。"""
    assert "list_refinement_backends" in analyze_text


def test_documented_backend_tool_actually_exists():
    """**② に無い機能を手順書に書かない**。逆方向のガード。"""
    assert "list_refinement_backends" in MCP_TOOLS


def test_availability_is_checked_before_selecting(analyze_text: str):
    """`backend` を渡す前に可用性を確認する指示があること。"""
    assert "前に" in analyze_text
    assert "available" in analyze_text


def test_backend_must_not_be_switched_across_hypotheses(analyze_text: str):
    """**この規律が消えると Rwp/BIC の比較が黙って壊れる**。

    バックエンドが違えば同じ構造でも Rwp は一致しない。仮説間・フレーム間で混ぜると
    「どちらが良いモデルか」の判定が「どちらのエンジンか」の判定にすり替わる。
    """
    assert "跨いで" in analyze_text and "切り替え" in analyze_text


def test_gpx_dependent_tools_are_flagged_as_unavailable_for_topas(analyze_text: str):
    """TOPAS には .gpx が無く MEM 系が使えないことを書いておく (知らないと詰まる)。"""
    assert "gpx" in analyze_text.lower()
    assert "MEM" in analyze_text


def test_unsupported_flags_are_documented_as_failing_loudly(analyze_text: str):
    """未対応フラグが「黙って無視される」と誤解させない。"""
    assert "UnsupportedStageFlagError" in analyze_text


def test_every_backend_named_in_the_skill_is_resolvable(analyze_text: str):
    """手順書が挙げるエンジン名が実際に解決できること (綴りのドリフト防止)。"""
    from tsumugin.autorietveld.backends import BACKEND_NAMES, resolve_backend

    for name in BACKEND_NAMES:
        assert f'"{name}"' in analyze_text, f"{name} が手順書に無い"
        resolve_backend(name)  # 例外が出ないこと


def test_backend_argument_is_shown_on_a_real_tool(analyze_text: str):
    """`backend` を受け取れると書いたツールが実際に受け取れること。"""
    import inspect

    for tool in ("auto_rietveld", "refine_with_revisions"):
        assert tool in analyze_text
        assert "backend" in inspect.signature(MCP_TOOLS[tool]).parameters


def test_every_tool_named_as_backend_aware_actually_takes_backend():
    """**② に無い引数を ③ に案内しない**。

    `list_refinement_backends` の docstring が「このツールに backend を渡せ」と挙げた名前は、
    実際にその引数を持っていなければならない。初版は `sequential_rietveld` を挙げていたが
    同ツールに `backend` は無く、③ が渡すと TypeError になる状態だった (誤った指示は
    実装バグと同等に有害)。
    """
    import inspect
    import re

    doc = inspect.getdoc(MCP_TOOLS["list_refinement_backends"]) or ""
    # 「``tool`` / ``tool`` に ``backend`` を渡す」の並びを取り出す
    head = doc.split("を渡す")[0]
    named = {n for n in re.findall(r"``([a-z_]+)``", head) if n in MCP_TOOLS}
    assert named, "backend を渡せるツールが docstring から読み取れない"
    for tool in named:
        params = inspect.signature(MCP_TOOLS[tool]).parameters
        assert "backend" in params, f"{tool} は backend を受け取らないのに案内されている"


def test_operando_tools_are_declared_to_take_the_engine_through_instrument():
    """逆方向: operando 経路は引数 ``backend`` を持たず ``instrument.backend`` で選ぶ (#249)。

    その事実が案内に書かれていること。黙って省くと ③ は「書いていないだけで ``backend=`` を
    渡せるのだろう」と推測する (渡すと TypeError)。
    """
    import inspect

    doc = inspect.getdoc(MCP_TOOLS["list_refinement_backends"]) or ""
    assert '``instrument`` spec の ``"backend"`` キー' in doc
    for tool in ("sequential_rietveld", "anchored_sequential", "repair_frames"):
        params = inspect.signature(MCP_TOOLS[tool]).parameters
        assert "backend" not in params
        assert "instrument" in params, f"{tool} に instrument spec が無い"
        assert tool in doc, f"{tool} のエンジンの選び方が書かれていない"


# ---------------- joint の内訳 (#174) ----------------


def test_joint_breakdown_field_is_documented(analyze_text: str):
    """**joint では総合 Rwp だけを見てはいけない**という指示が載っていること。

    総合値が下がっていても片方のヒストグラムが悪化していることがある。次に何を触るかは
    内訳を見ないと決められないので、③ が `histogram_rwp` の存在を知らないと詰まる。
    """
    assert "histogram_rwp" in analyze_text
    assert "総合値だけを見ない" in analyze_text


def test_documented_breakdown_field_actually_exists_in_the_tool_output():
    """**② に無い機能を手順書に書かない**。逆方向のガード。"""
    from tsumugin.autorietveld.model import AutoRietveldResult

    assert "histogram_rwp" in {f.name for f in fields(AutoRietveldResult)}


def test_empty_breakdown_is_not_silently_treated_as_fine(analyze_text: str):
    """内訳が取れないときに「総合値だけで判断した」と明示させる指示があること。

    空を「問題なし」と読むのは ② 不変条件「空/不正入力を『正常』と答えない」の ③ 版。
    """
    assert "`histogram_rwp` が**空**なら" in analyze_text


# ---------------- 未対応フラグの記述が実装と一致すること ----------------


def test_unsupported_flag_list_matches_the_implementation(analyze_text: str):
    """手順書が「未対応」と書くフラグが、実装でも本当に未対応であること。

    実装が対応したのに手順書が「未対応」のままだと ③ はその knob を使わない
    (**呼べるのに使われない** = 露出していないのと同じ)。逆に対応していないものを
    「使える」と書けば、段が黙って revert される。
    """
    from tsumugin.mcp._recipe_spec import KNOWN_STAGE_FLAGS
    from tsumugin.topas.flags import SUPPORTED_FLAGS

    unsupported = KNOWN_STAGE_FLAGS - SUPPORTED_FLAGS
    for flag in unsupported:
        assert f"`{flag}` は未対応" in analyze_text, (
            f"{flag} は TOPAS 未対応なのに手順書がそう書いていない"
        )
    for flag in SUPPORTED_FLAGS & KNOWN_STAGE_FLAGS:
        assert f"`{flag}` は未対応" not in analyze_text, (
            f"{flag} は対応済みなのに手順書が未対応と書いている"
        )


# ---------------- 判別の backend 露出 (#180) ----------------


def test_discriminate_is_documented_as_backend_aware(analyze_text: str):
    """① に入った機能が ③ の手順書にあること (★不変条件: 手順書に無ければ ③ は使わない)。"""
    import inspect

    assert "`discriminate`" in analyze_text, "判別で backend を選べることが書かれていない"
    assert "backend" in inspect.signature(MCP_TOOLS["discriminate"]).parameters


def test_skill_warns_against_mixing_engines_within_an_interval(analyze_text: str):
    """判別は Δevidence (BIC 差) の比較なので、区間内でエンジンを混ぜると比較が壊れる。"""
    section = analyze_text.split("`discriminate`")[-1]
    assert "混ぜてはならない" in section or "混ぜない" in section


def test_seed_profile_is_documented_with_its_radiation_dependence(analyze_text: str):
    """**効く/効かないが放射源で逆転する**引数なので、片方だけ書くと誤誘導になる。"""
    import inspect

    assert "seed_profile" in inspect.signature(MCP_TOOLS["auto_rietveld"]).parameters
    assert "seed_profile" in analyze_text
    section = analyze_text.split("seed_profile")[1]
    assert "放射光" in section and "中性子" in section, "どちらで効くかが書かれていない"


def test_seed_profile_round_trip_caveat_is_documented(analyze_text: str):
    """`specs` に載らない引数は**渡し忘れが結果の解釈を壊す** — 手順書に警告があること。"""
    import inspect

    assert "seed_profile" in inspect.signature(MCP_TOOLS["refine_with_revisions"]).parameters
    # 最初の言及以降**すべて**を見る (注意書きは 2 度目の言及の後ろにある)。
    section = analyze_text.split("seed_profile", 1)[1]
    assert "refine_with_revisions" in section and "specs" in section


def test_thread_default_is_visible_from_layer_two(analyze_text: str):
    """再現性のための 1 スレッド既定は ③ から見えること (速度の理由が分からなくなる)。"""
    from tsumugin.autorietveld.backends import describe_backends

    assert "threads" in describe_backends()["topas"]
    assert "TSUMUGIN_TOPAS_THREADS" in analyze_text


def test_cell_strain_output_is_documented(analyze_text: str):
    """段が効いた理由を読む先 (`cell_strain`) が手順書にあること。

    ② に出ていても手順書に無ければ ③ は見ない (★不変条件)。
    """
    assert "cell_strain" in analyze_text
    section = analyze_text.split("cell_strain", 1)[1]
    assert "refined_cells" in section, "共有セルとの違いが書かれていない"


# ---------------- 相の指定 (PhaseSpec) の TOPAS 対応 ----------------


def _topas_constraints_section(analyze_text: str) -> str:
    """「TOPAS 経路の制約」節 (次の ## 見出しまで)。"""
    return analyze_text.split("**TOPAS 経路の制約**", 1)[1].split("\n## ", 1)[0]


def test_topas_phase_options_match_the_implementation(analyze_text: str):
    """手順書の TOPAS 節が、実装の分類 (`PHASE_SPEC_FIELDS`) と一致すること。

    以前の TOPAS 経路は `refine_cell` や Uiso の凍結を黙って無視していたのに、手順 1 は
    バックエンドを問わず「少数相の ADP を凍結する」と指示していた (= ③ は効かない凍結を
    頼んで、効いたと読む)。実装で効くもの・拒否するもの・どちらのエンジンも読まないものを
    ③ が TOPAS 節から読めること。分類はフィールド名を**実装から**引く (手書きの一覧と
    照合すると、フィールドを足したときにガードごと古くなる)。
    """
    from tsumugin.topas.structure import PHASE_SPEC_FIELDS

    section = _topas_constraints_section(analyze_text)
    basic = {"structure_path", "phase_name"}  # 相を名指すだけの必須項目 (書くまでもない)
    for name, (kind, _note) in PHASE_SPEC_FIELDS.items():
        if name in basic:
            continue
        assert f"`{name}`" in section, f"{name} ({kind}) が TOPAS 節に書かれていない"


def test_topas_phase_spec_refusal_is_documented(analyze_text: str):
    """精密化の前の拒否は ② が error dict で返す — ③ がそれを読めるように error_type を書く。"""
    section = _topas_constraints_section(analyze_text)
    assert "InvalidPhaseSpecError" in section
    assert "TopasInputError" in section, "INP を組めない入力の error_type が書かれていない"
    # TOPAS で張れない形は GSAS では正しい入力でありうる — 「直せ」ではなく「GSAS で回せ」。
    # (D/H 混合の親の共有は TOPAS でも張れる —
    #  `test_shared_parent_sum_groups_are_documented_as_topas_capable`)
    assert "GSAS で回す" in section
    assert "uiso_frozen_all" in section, "凍結できたかの確かめ方が書かれていない"
    assert "回し直す" in section, "以前の TOPAS 結果が凍結を無視していたことの扱いが無い"


def test_topas_histogram_refusals_match_the_implementation(analyze_text: str):
    """TOPAS が読まないヒストグラムの欄 (`HISTOGRAM_SPEC_FIELDS` の ``refused``) が TOPAS 節に並ぶ。

    以前の TOPAS 経路は ``instrument_profile`` 等を黙って捨てていた — ③ が「装置分解能を固定した」と
    読んで TOPAS に回すと、U,V,W は解放されたまま。拒否する欄は**実装から**引く。
    """
    from tsumugin.topas.instrument import HISTOGRAM_SPEC_FIELDS

    section = _topas_constraints_section(analyze_text)
    refused = [name for name, (kind, _note) in HISTOGRAM_SPEC_FIELDS.items() if kind == "refused"]
    assert refused, "拒否する欄が無い (分類表が空になった)"
    for name in refused:
        assert f"`{name}`" in section, f"histograms[].{name} の拒否が TOPAS 節に書かれていない"
    assert "`histograms[]`" in section
    assert "回し直す" in section.split("`histograms[]`", 1)[1], "古い TOPAS 結果の扱いが無い"
    # bank を省いても 1 にしても、複数バンクのファイルは GSAS と同じデータにならない (連結/上書き)。
    assert "複数バンクのファイル" in section, "複数バンクのファイルが止まることが書かれていない"


def test_label_refusal_is_documented_for_both_engines(analyze_text: str):
    """相の指定のラベル検査は**両エンジン共通** (`autorietveld.model.check_phase_spec_labels`)。

    以前の手順書は「綴り違いのラベルは GSAS でも黙って飛ばされるだけ」と書いていた (当時は事実)。
    GSAS も精密化の前に止めるようになったので、③ が JSON を組む手順 1 に「ラベルは CIF と完全一致・
    誤りは InvalidPhaseSpecError で返る」が書かれ、古い記述が残っていないこと。
    """
    assert "GSAS でも黙って飛ばされる" not in analyze_text
    step1 = analyze_text.split("1. **入力を組み立てる**", 1)[1].split("\n2. ", 1)[0]
    assert "InvalidPhaseSpecError" in step1, "手順 1 にラベルの誤りの返り方が無い"
    assert "_atom_site_label" in step1, "何と一致させるかが書かれていない"


def test_shared_parent_sum_groups_are_documented_as_topas_capable(analyze_text: str):
    """**和の組の親を複数の組で共有する形** (H/D ミキシング。① の `deuterium.place_hd_mix` が返す形)
    は TOPAS でも GSAS と同じ自由度で張れる。

    以前の手順書は「1 原子を 2 つの占有率拘束に入れる形」を**無条件に** GSAS で回す形として
    書いていた (当時は事実)。③ はそれを読んで H/D ミキシングを GSAS へ回す。TOPAS 節に書いた例が
    **実装でそのまま受理される**こと (手書きの一覧と照合しない — 実装を戻すとガードも落ちる) と、
    まだ止まる重なり (2 つの組の子になる原子など) が書かれていることを見る。
    `place_hd_mix` は ② に無いので手順書には名前を書かない (② に無い機能を手順書に書かない)。
    """
    import json
    import re

    from tsumugin.autorietveld.cif_normalize import Atom, Structure
    from tsumugin.autorietveld.model import PhaseSpec
    from tsumugin.mcp.tools import MCP_TOOLS
    from tsumugin.topas.structure import structure_to_topas_phase

    section = _topas_constraints_section(analyze_text)
    assert "H/D ミキシング" in section, "H/D ミキシングの形が TOPAS で張れることが書かれていない"
    assert "place_hd_mix" not in section, "② に無い ① の関数を ③ の手順書に書いている"
    assert "edit_cif" in MCP_TOOLS, "D/H を CIF に足す手段として書いた ② ツールが無い"
    match = re.search(r'`"occupancy_sum_groups": (\[\[.*?\]\])`', section)
    assert match, "親を共有する和の組の JSON 例が TOPAS 節に無い"
    groups = tuple(tuple(group) for group in json.loads(match.group(1)))
    parents = [group[0] for group in groups]
    assert len(set(parents)) < len(parents), f"例 {groups} が親を共有していない"
    # 共位置の D/H 対の結束 (`place_hd_mix` が和の組と対で返す) も例に書かれ、同じく受理される。
    tie = re.search(r'`"position_equiv_groups": (\[\[.*?\]\])`', section)
    assert tie, "D/H 対を共位置に結束する例が TOPAS 節に無い"
    ties = tuple(tuple(group) for group in json.loads(tie.group(1)))
    assert {label for pair in ties for label in pair} <= {
        label for group in groups for label in group[1:]
    }, f"結束の例 {ties} が和の組の子と対応していない"
    labels = sorted({label for group in groups for label in group})
    structure = Structure(
        a=8.48, b=5.40, c=6.96, alpha=90.0, beta=90.0, gamma=90.0,
        spacegroup_hm="P n m a", it_number=62,
        atoms=tuple(
            Atom(label, label[0], 0.30 + 0.01 * i, 0.10, 0.20, 0.5, 0.01)
            for i, label in enumerate(labels)
        ),
        symops=("x,y,z", "x,1/2-y,z", "-x,-y,-z", "-x,1/2+y,-z"),
    )
    # 手順書の例は TOPAS 経路で精密化の前に止まらない (InvalidPhaseSpecError を送出しない)。
    structure_to_topas_phase(
        structure, "P",
        spec=PhaseSpec("x.cif", "P", occupancy_sum_groups=groups, position_equiv_groups=ties),
    )
    refusal = section.split("**TOPAS では張れない形は GSAS で回す**", 1)[1]
    assert "2 つの組の子" in refusal, "TOPAS がまだ止める重なり (子の重なり) が書かれていない"
