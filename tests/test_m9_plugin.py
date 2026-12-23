"""M9: ③ Claude Code プラグイン (insitu skill/command) の契約テスト (乾式レビュー)。

insitu skill/command が存在し、参照する M9 MCP 3 ツールが実際に MCP_TOOLS へ登録されていること、
権限境界が明記されていることを検証する (doc とコードの整合)。実 LLM は手動検証。

**skill は「実行者 (③) への指示」であり、誤った指示は実装バグと同等に有害である**。そのため
以下を機械的に守る (`docs/design/operando-diagnosis/architecture.md` §3.5 の R1-R5 の恒久ガード):

- 手順表が挙げる MCP ツールは**実在すること** (存在しないツマミを指示しない)。
- **R1 回帰ガード**: 「Rwp が目標帯に収まるか」式の受理基準を復活させないこと。Rwp は相集合の
  誤りに盲目であり、実データで Rwp 8% のまま非物理な描像が生成された。
- **R5 回帰ガード**: MP キーの取得方法など陳腐化しやすい前提が実装と一致すること。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tsumugin.mcp.tools import MCP_TOOLS

_PLUGIN = Path("plugins/tsumugin")
_INSITU_TOOLS = ("sequential_rietveld", "identify_and_add_phase", "parametric_fit")
_SKILL = _PLUGIN / "skills" / "insitu" / "SKILL.md"


def test_insitu_skill_and_command_exist():
    assert (_PLUGIN / "skills" / "insitu" / "SKILL.md").exists()
    assert (_PLUGIN / "commands" / "insitu-analyze.md").exists()


def test_insitu_skill_references_only_registered_mcp_tools():
    text = (_PLUGIN / "skills" / "insitu" / "SKILL.md").read_text(encoding="utf-8")
    for tool in _INSITU_TOOLS:
        assert tool in text, f"insitu SKILL が {tool} に言及していない"
        assert tool in MCP_TOOLS, f"{tool} が MCP_TOOLS 未登録"


def test_insitu_skill_documents_authority_boundary():
    text = (_PLUGIN / "skills" / "insitu" / "SKILL.md").read_text(encoding="utf-8")
    # 権限境界 (新相の採否・受理基準・ユーザー承認) が明記されていること
    assert "受理基準" in text
    assert "承認" in text
    # 初期相のみ与え新相を自動同定する要点
    assert "自動同定" in text


def test_insitu_command_references_skill():
    text = (_PLUGIN / "commands" / "insitu-analyze.md").read_text(encoding="utf-8")
    assert "insitu" in text
    assert "sequential_rietveld" in text


def test_insitu_command_does_not_drop_the_skills_mandatory_steps():
    """command の圧縮箇条書きが skill の必須手順を欠落させないこと。

    insitu SKILL.md は手順0 (`assess_data_quality`) と手順5 (`check_phase_set`, 「飛ばしてよい
    手順ではない」) を明示的に必須と言う。圧縮版の command がこれを落とすと、③ が command 経由で
    動くときだけ必須手順を踏まずに回してしまう (operando-diagnose.md には同種の警告がある一方
    insitu-analyze.md には無かった非対称の解消)。転移を含む operando の既定経路
    `anchored_sequential` への言及も同様に欠落していた。
    """
    text = (_PLUGIN / "commands" / "insitu-analyze.md").read_text(encoding="utf-8")
    assert "assess_data_quality" in text, "command が手順0 (assess_data_quality) に言及していない"
    assert "check_phase_set" in text, "command が手順5 (check_phase_set) に言及していない"
    assert "anchored_sequential" in text, "command が転移を含む operando の既定 anchored_sequential に言及していない"


def _skill_tool_table_names() -> list[str]:
    """skill の「使う MCP ツール (②)」表の第1列 (バッククォート付き) を抜き出す。"""
    text = _SKILL.read_text(encoding="utf-8")
    body = text.split("## 使う MCP ツール", 1)[1].split("## ", 1)[0]
    return [m for m in re.findall(r"^\|\s*`([a-z_][a-z0-9_]*)`\s*\|", body, flags=re.MULTILINE)]


def test_insitu_skill_tool_table_lists_only_existing_tools():
    """手順表が挙げる ② ツールはすべて実在すること (存在しないツマミを ③ に指示しない)。

    §4.5 到達可能性: ① に実装済でも ② に配線されていない機能を skill に書くと、③ は呼べない
    ツマミを指示され続ける。実際に `auto_freeze_minor_cells`/`warm_start_fractions` が
    ② 未露出のまま設計 §3.5 R4 に「手順へ配線」と書かれていた (Issue #93 で配線)。
    """
    names = _skill_tool_table_names()
    assert len(names) >= len(_INSITU_TOOLS), f"ツール表を抽出できていない: {names}"
    unknown = [n for n in names if n not in MCP_TOOLS]
    assert not unknown, f"skill が実在しない MCP ツールを指示している: {unknown}"


def test_insitu_skill_does_not_teach_rwp_only_convergence():
    """R1 回帰ガード: Rwp 単独での収束/受理判定を復活させない。

    「Rwp がフレーム全域で目標帯 (チュートリアル値 ± マージン) に収まるか」という旧受理基準は、
    実データ (K2Mn[Fe(CN)6] operando) の失敗そのものだった: **Rwp 8% = 目標帯内のまま**、計量の
    近い tetragonal が monoclinic の強度を肩代わりし非物理な描像を生成した。Rwp は相集合の誤りに
    盲目であり、相集合の完全性確認 (check_phase_set) が代替不能な必須手順である。

    **本テストの限界**: テキストの禁止語ではなく「**指示形**の復活」を検出する。「目標帯」の語自体は
    *失敗の説明*として skill 本文に必要であり (禁止すると次の書き手が説明ごと消す誘因になる)、
    語の有無では指示と警告を区別できない。よって旧受理基準の**指示形**のみを禁じ、併せて代替手順が
    存在することを積極条件で確認する。表現を変えた再導入までは防げない — 最終防波堤は人間のレビュー。
    """
    text = _SKILL.read_text(encoding="utf-8")
    # 旧受理基準の指示形 (手順4「Rwp がフレーム全域で目標帯 … に収まるか」) が復活していないこと
    assert not re.search(r"Rwp が.{0,12}目標帯", text), "Rwp 目標帯による受理基準が復活している (R1)"
    # 代替となる必須手順が存在すること (積極条件)
    assert "check_phase_set" in text, "相集合の完全性確認が手順から欠落している"
    assert "相集合" in text and "盲目" in text, "Rwp が相集合の誤りに盲目である旨の警告が無い"
    assert re.search(r"Rwp だけで|Rwp が良くても|Rwp が良いことを根拠", text), (
        "Rwp 単独で判定しない旨の明示が無い"
    )


def test_insitu_skill_mp_key_precondition_matches_implementation():
    """R5 回帰ガード: MP キーの前提が実装 (.env 自動読込, Issue #51) と一致すること。"""
    text = _SKILL.read_text(encoding="utf-8")
    assert ".env" in text, "MP キーの .env 自動読込 (#51) が skill に反映されていない"
    # 実装が実際に .env を読むことを確認する (doc だけ直して実装が違う事故を防ぐ)
    from tsumugin.mp.client import _API_KEY_ENV, _read_dotenv_key  # noqa: PLC0415

    assert _API_KEY_ENV in text, f"skill が実際の環境変数名 {_API_KEY_ENV} を書いていない"
    assert callable(_read_dotenv_key)


def test_insitu_skill_documents_auto_freeze_as_threshold_not_bool():
    """`auto_freeze_minor_cells` は bool でなく相分率閾値 (float) — 型を取り違えると逆効果。

    bool `True` は `float(True)==1.0` = 「分率 1.0 未満の相をすべて凍結」となり、多相精密化で
    **全相のセルが黙って凍結**される (例外は出ない)。skill が閾値であることを明示していること。
    """
    import inspect  # noqa: PLC0415

    from tsumugin.autorietveld.engine import run_auto_rietveld  # noqa: PLC0415

    ann = inspect.signature(run_auto_rietveld).parameters["auto_freeze_minor_cells"].annotation
    assert "float" in str(ann), f"実装の型が変わった: {ann}"
    text = _SKILL.read_text(encoding="utf-8")
    if "auto_freeze_minor_cells" in text:
        assert "閾値" in text, "auto_freeze_minor_cells を閾値と説明していない"
        assert "bool ではない" in text, "bool と取り違える誤用への注意が無い"


# --------------------------------------------------------------------------------------
# D 案 (名称と実態のズレ解消): insitu は電気化学 operando も「進める」側であることの恒久ガード
# --------------------------------------------------------------------------------------


def _frontmatter(text: str) -> str:
    """先頭の YAML frontmatter (最初の `---` ペアの中身) を抜き出す。"""
    parts = text.split("---", 2)
    assert len(parts) >= 3, "SKILL.md の frontmatter を抽出できていない"
    return parts[1]


def test_insitu_skill_description_covers_electrochemical_operando_scope():
    """D1: frontmatter description が電気化学 operando のスコープを明示すること。

    ③ (LLM) は description でスキルを選ぶ。「高温/時間 in situ」としか言わないと、電気化学
    operando (充放電) の解析で insitu が選ばれないリスクがある — 実際には手順 3′
    (anchored_sequential) と 3″ (charge_constraint/alkali_budget/align_echem) で電気化学
    operando も本 skill が「進める」対象である。
    """
    text = _SKILL.read_text(encoding="utf-8")
    fm = _frontmatter(text)
    assert re.search(r"operando|電気化学", fm), (
        "insitu SKILL の frontmatter description が電気化学 operando のスコープに触れていない"
        " — ③ が電気化学 operando で本 skill を選ばないリスクがある"
    )
    # H1 表題・冒頭段落にも同じスコープが反映されていること
    body = text.split("---", 2)[2]
    intro = body.split("## ", 1)[0]
    assert re.search(r"operando|電気化学", intro), (
        "insitu SKILL の H1/冒頭段落が電気化学 operando のスコープに触れていない"
    )


def test_insitu_skill_has_measurement_branch_table():
    """D2: 「## 手順」直下に測定系の分岐表があり、電気化学固有手順 (3′/3″) が必須と読めること。

    高温ユーザーと電気化学ユーザーのどちらが何を踏むべきかが手順の頭から一目で判るように、
    分岐表を置く。表現の変異に頑健であるよう、「電気化学」と手順ラベル 3′/3″ が近傍に
    現れることだけを固定する (厳密な表構造までは強制しない)。
    """
    text = _SKILL.read_text(encoding="utf-8")
    body = text.split("## 手順", 1)[1].split("### 0.", 1)[0]
    assert "電気化学" in body, "「## 手順」直下に電気化学 operando の分岐が無い"
    assert "3′" in body and "3″" in body, "「## 手順」直下に手順 3′/3″ への参照が無い"
    assert re.search(r"電気化学[\s\S]{0,120}(3′[\s\S]{0,40}3″|3″[\s\S]{0,40}3′)", body), (
        "電気化学 operando の分岐説明の近傍に 3′ と 3″ の両方が現れていない"
        " (③ が『電気化学なら何を追加で踏むか』を一目で読めない)"
    )


# --------------------------------------------------------------------------------------
# FR-318 電気化学制約 (charge_constraint) の恒久ガード
# --------------------------------------------------------------------------------------

_M9_PLAYBOOK = Path("docs/tasks/m9-insitu-sequential/AGENT_PLAYBOOK.md")


def test_insitu_skill_documents_charge_constraint():
    """FR-318: skill が alkali_budget → charge_constraint の導線と安全指示を持つこと。

    ツールがあっても手順書に無ければ ③ は使わない (カバレッジ規則④-2)。
    """
    text = _SKILL.read_text(encoding="utf-8")
    assert "alkali_budget" in text, "insitu SKILL が alkali_budget に言及していない"
    assert "alkali_budget" in MCP_TOOLS
    assert "charge_constraint" in text
    # §4.5 到達可能性: offset_s/interval_s は align_echem の出力から来る。insitu SKILL がこの
    # 供給元に触れないと、③ は alkali_budget のこの2引数を「どこから来るか言えない」まま渡す
    # ことになる (operando-diagnose J8 には既にあるので insitu 側だけ欠落していた非対称の解消)。
    assert "align_echem" in text, "insitu SKILL が align_echem に言及していない (offset_s/interval_s の出所)"
    assert "align_echem" in MCP_TOOLS
    # 安全指示: diagnose 既定 / lock は明示 opt-in / soft は headless で無効
    assert "diagnose" in text
    assert "lock_fractions" in text
    assert "完全決定" in text, "2相 lock の自由度ゼロ警告が無い (採用判断を誤らせる)"
    assert re.search(r"soft.{0,80}(使わない|無効)", text, flags=re.DOTALL), (
        "soft (ChemComp) が headless で無効である旨の指示が無い — 呼べるが黙って効かない"
    )
    # x₀ 校正は提案のみ (提案≠適用)
    assert "提案≠適用" in text


def test_insitu_playbook_mirrors_charge_constraint_safety():
    """skill と PLAYBOOK は安全上重要な指示を同内容で持つ (ガード規約と同じ規律)。"""
    text = _M9_PLAYBOOK.read_text(encoding="utf-8")
    assert "alkali_budget" in text
    assert "lock_fractions" in text
    assert re.search(r"soft.{0,80}(使わない|無効)", text, flags=re.DOTALL)
    assert "提案≠適用" in text
    # echem 範囲外フレームに拘束しない (捏造禁止)
    assert "拘束されない" in text or "拘束しない" in text


def test_charge_constraint_spec_keys_exist_in_real_signature():
    """skill の JSON 例が実署名に無いキーを教えない (呼べない指示の検出)。"""
    import inspect

    from tsumugin.mcp.insitu_tools import sequential_rietveld

    sig = inspect.signature(sequential_rietveld)
    assert "charge_constraint" in sig.parameters, (
        "skill は charge_constraint を教えるが sequential_rietveld に実在しない"
    )
    from tsumugin.mcp.anchor_tools import anchored_sequential

    sig2 = inspect.signature(anchored_sequential)
    assert "charge_constraint" in sig2.parameters


def test_bond_gate_spec_keys_exist_in_real_fields():
    """skill/PLAYBOOK が教える anchor_config の JSON キーが実フィールドに実在すること (FR-335)。

    先例 `test_charge_constraint_spec_keys_exist_in_real_signature` と同じ規律:
    **③ に新しい JSON ツマミを教えたら、同じ PR で実署名/実フィールドとの突合ガードを置く**。
    `AnchorConfig.from_dict` は未知キーを ValueError にするので「黙って間違う」形にはならないが、
    ③ が手順書どおり送って実行時に落ちる前に CI で気づけるようにする。
    """
    import dataclasses
    import inspect

    from tsumugin.insitu.anchor.model import AnchorConfig
    from tsumugin.mcp.anchor_tools import anchored_sequential

    # ② の入口に anchor_config があること
    assert "anchor_config" in inspect.signature(anchored_sequential).parameters, (
        "skill は anchor_config を教えるが anchored_sequential に実在しない"
    )

    fields = {f.name for f in dataclasses.fields(AnchorConfig)}
    for key in ("require_bond_validity", "bond_tol_lo", "bond_tol_hi"):
        assert key in fields, f"skill/PLAYBOOK が教える {key} が AnchorConfig に実在しない"

    # 手順書に実際に現れること (書いていない = ③ は使わない)
    skill = _SKILL.read_text(encoding="utf-8")
    assert "require_bond_validity" in skill, "insitu skill に FR-335 の使い方が無い"
    assert "bond_gate" in skill, "insitu skill に bond_gate の読み方が無い"

    playbook = Path(
        "docs/tasks/operando-diagnosis/AGENT_PLAYBOOK.md"
    ).read_text(encoding="utf-8")
    assert "require_bond_validity" in playbook, (
        "operando-diagnosis PLAYBOOK (非 Claude ハーネス向け) に FR-335 の使い方が無い — "
        "偽相が全域に湧く病理を扱う J6 節が対象"
    )


def test_insitu_skill_documents_min_identify_score_and_forbids_lowering_it():
    """`min_identify_score` が ② から到達可能で、③ に「下げるな」と伝わっていること。

    **なぜ恒久ガードが要るか**: 本ゲートは「候補を Rietveld 試行に回すか」を決める。受理後の
    選択が「受理基準を満たす中で最小 Rwp」であるため、ゲートが無い/緩いと **Rwp は母数増で
    必ず下がる**ぶんだけ、残差を説明していない偽相が正解相に勝つ (実測 Ca-Te-O 系で Dara スコア
    負の Ca3TeO6/CaTe3O8 が正解の delta CaTeO3 に勝った)。③ が「相が見つからないから閾値を
    下げよう」と judgement してしまうと病理が戻るため、手順書側で明示的に禁じる。

    併せて ② 到達可能性 (Issue #97 の「① にあるが ② に無い機能は ③ にとって存在しない」) を
    実シグネチャ照合で固定する — 手順書が語るツマミは JSON から届かねばならない。
    """
    import inspect  # noqa: PLC0415

    from tsumugin.insitu.model import PhaseIdConfig  # noqa: PLC0415
    from tsumugin.mcp.insitu_tools import sequential_rietveld  # noqa: PLC0415

    # ① 実装側にフィールドが実在し、既定が「正スコアを要求」であること
    assert "min_identify_score" in {f for f in PhaseIdConfig.__dataclass_fields__}
    assert PhaseIdConfig().min_identify_score == 0.0

    # ② JSON 経路で届くこと (phase_id dict のキーとして読まれている = 到達可能)
    src = inspect.getsource(sequential_rietveld)
    assert "min_identify_score" in src, (
        "sequential_rietveld が phase_id.min_identify_score を読んでいない "
        "— ③ は JSON しか送れないため到達不能 (dead on arrival)"
    )

    # ③ 手順書が「いつ使うか」と「下げるな」を伝えていること
    text = _SKILL.read_text(encoding="utf-8")
    assert "min_identify_score" in text, "skill が min_identify_score に言及していない"
    assert "下げるな" in text, "「閾値を下げるな」の警告が skill から消えている"
    assert "m9_phaseid_skipped" in text, (
        "足切りされた候補の確認先 (ledger m9_phaseid_skipped) が skill に無い "
        "— ③ が「相が追加されない」原因を辿れない"
    )


def test_insitu_skill_teaches_known_phases_for_manual_phase_identification():
    """★手順6 の恒久ガード (Issue #20 続き): 手動投入で `known_phases` を教えていること。

    `identify_and_add_phase` は `known_phases` を渡して初めて (1) 既知相を引いた残差から少数相を
    探し、(2) 返る CIF に異方セル補正を入れる。渡さない呼び方だけを教えると、③ は「支配相の陰の
    少数相を探す」というこの手順の目的そのものを果たせず、拾えた相も DFT 格子 (実測 CaTeO3 delta:
    c +3.42%) のまま Rietveld の収束半径 (~2%) 外から始めてしまう。

    **旧記述 (「このツールが返す CIF には異方セル補正が入らない」) の復活も禁じる** — ② を直した
    後もこの警告が残ると、③ は使える補正を使わずに実測 CIF 探しへ迂回する。
    """
    import inspect

    from tsumugin.mcp.insitu_tools import identify_and_add_phase

    params = inspect.signature(identify_and_add_phase).parameters
    for key in ("known_phases", "wavelength"):
        assert key in params, f"skill が教える {key} が identify_and_add_phase に実在しない"

    text = _SKILL.read_text(encoding="utf-8")
    step6 = text.split("### 6. ", 1)[1].split("### 7. ", 1)[0]
    assert "known_phases" in step6, "手順6 が known_phases を教えていない"
    assert "refined_cell" in step6, "手順6 が refined_cell の作り方 (到達可能性) を教えていない"
    assert "prealign_basis" in step6 and "skipped" in step6, (
        "手順6 が prealign_basis の読み方 (補正が入ったか) を教えていない"
    )
    assert "wavelength" in step6, "手順6 が実波長を渡す注意を書いていない"
    # 旧記述の主語は「このツールが返す CIF には (常に) 補正が入らない」。新記述は
    # 「known_phases を渡さなければ入らない」という条件形なので、無条件形だけを禁じる。
    assert "このツールが返す CIF には異方セル補正" not in step6, (
        "② 改修前の無条件警告 (補正が入らない) が残っている — ③ に使える補正を使わせない指示になる"
    )


def test_identify_and_add_phase_does_not_prealign_against_raw_pattern():
    """★実測ガード: 既知相を渡さない呼び出しで**生パターン整合**へ落ちないこと。

    生パターンへの整合は少数相のセルを出発点の DFT 格子より悪化させる (実測 CaTeO3 frame180:
    最大軸誤差 3.42%→4.21%、二相 Rwp 32.24→27.58 に対し残差整合は 0.51%/10.65)。手順書はこの
    表を根拠に「known_phases を渡せ」と指示しているので、② 側が黙って生パターン整合を始めると
    手順書の根拠ごと崩れる。`require_subtraction=True` 固定であることをソースで確認する。
    """
    import inspect

    from tsumugin.mcp import insitu_tools

    src = inspect.getsource(insitu_tools.identify_and_add_phase)
    assert "require_subtraction=True" in src, (
        "手動投入経路が生パターン整合を許している (実測で有害)"
    )


def test_insitu_skill_teaches_none_wavelength_for_unknown_or_tof():
    """★③ に「波長不明/TOF は `wavelength=None` を明示的に渡す」と教えていること。

    **なぜ恒久ガードが要るか (code-review PR #155)**: ② の既定は `None` ではなく Cu Kα1
    (1.5406) なので、**引数を省略すると推測値で計算が走る**。波長は hkl→2θ に直接効き、
    λ=0.7996 の放射光を 1.5406 と扱うと 2θ が数度ずれて照合許容 0.15° を大きく超え、
    異方 re-score の順位付けが壊れる (`rerank_top_k` は既定 5 = ON)。

    手順書が「実波長を渡せ」しか言っていないと、③ は TOF 中性子 (単一波長なし) や instprm が
    読めない場合に (a) 引数を省略する = 既定 Cu Kα1 が漏れる、(b) 代表波長をでっち上げる、の
    どちらかをやる。どちらもこの修正が防いだはずの病理を手順書側から再導入する
    (**誤った指示は実装バグと同等に有害**)。
    """
    import inspect  # noqa: PLC0415

    from tsumugin.mcp.insitu_tools import identify_and_add_phase  # noqa: PLC0415

    # ① 実装が None を受け付ける (Optional) こと。既定は Cu Kα1 のまま (非回帰)。
    sig = inspect.signature(identify_and_add_phase).parameters["wavelength"]
    assert "None" in str(sig.annotation), f"wavelength が Optional でない: {sig.annotation}"
    assert sig.default == pytest.approx(1.5406), "既定 Cu Kα1 が変わっている"

    # ③ 手順書が None の渡し方と理由を教えていること。
    text = _SKILL.read_text(encoding="utf-8")
    step6 = text.split("### 6. ", 1)[1].split("### 7. ", 1)[0]
    assert "wavelength=None" in step6, (
        "手順6 が「波長不明なら wavelength=None」を教えていない — ③ は省略して既定 Cu Kα1 を漏らす"
    )
    assert "TOF" in step6, "TOF (単一波長なし) が None の対象だと書かれていない"
    assert "省略" in step6, "「省略してはならない」旨が書かれていない"


_OPERANDO_PLAYBOOK = Path("docs/tasks/operando-diagnosis/AGENT_PLAYBOOK.md")

#: ③ の手順書が**名指しで教えるべき** `phase_id` のツマミ。既定のままでは事故る/手応えが無い
#: ときに動かす対象であり、書いていなければ ③ は存在を知らない (カバレッジ規則④-2)。
_PHASE_ID_KNOBS_TAUGHT = (
    "wavelength",
    "refine_new_phase_cell",
    "require_full_element_system",
    "require_validity",
    "min_rwp_gain",
    "significance_acceptance",
    "snr_trigger",
    "max_new_phases",
    "warm_start_known_phases",
    "bic_acceptance",
    "rerank_top_k",
)


def test_phase_id_knobs_taught_by_layer3_exist_as_real_fields():
    """★手順書が教える `phase_id` キーが `PhaseIdConfig` に実在すること (呼べない指示の検出)。

    先例 `test_bond_gate_spec_keys_exist_in_real_fields` と同じ規律: **③ に新しい JSON ツマミを
    教えたら、同じ PR で実フィールドとの突合ガードを置く**。② は未知キーを ValueError にするので
    「黙って間違う」形にはならないが、③ が手順書どおり送って実行時に落ちる前に CI で気づく。
    """
    import dataclasses  # noqa: PLC0415

    from tsumugin.insitu.model import PhaseIdConfig  # noqa: PLC0415

    fields = {f.name for f in dataclasses.fields(PhaseIdConfig)}
    missing = [k for k in _PHASE_ID_KNOBS_TAUGHT if k not in fields]
    assert not missing, f"手順書が教える phase_id キーが PhaseIdConfig に実在しない: {missing}"


def test_layer3_docs_teach_the_phase_id_knobs():
    """★③ の 2 文書が `phase_id` の主要ツマミを名指しすること。

    **これが Issue #97 型の defect の ③ 側の半分**: ② に配線しても手順書が名指ししなければ
    ③ は使わない。旧状態では ② が 7 キーしか受けず、手順書も `elements`/`frac_min`/`top_k`
    しか教えていなかった (両側が揃って「無い機能」になっていた)。
    """
    for doc in (_SKILL, _OPERANDO_PLAYBOOK):
        text = doc.read_text(encoding="utf-8")
        missing = [k for k in _PHASE_ID_KNOBS_TAUGHT if k not in text]
        assert not missing, f"{doc}: phase_id のツマミを教えていない: {missing}"


def test_layer3_docs_warn_that_phase_id_wavelength_defaults_to_cu():
    """★★`wavelength` の既定が **Cu Kα1** である警告が ③ の 2 文書にあること。

    名指し (上のテスト) だけでは足りない: このツマミの危険は「既定が Cu なので**放射光系列で
    黙って誤る**」ことにあり、症状は例外ではなく「候補が当たらない」だけである。実装の既定値を
    直に読んで、その数値が文書に書かれていることを確かめる (実装が変わったら文書も直させる)。
    """
    from tsumugin.insitu.model import PhaseIdConfig  # noqa: PLC0415

    default = PhaseIdConfig().wavelength
    assert default == 1.5406, f"実装の既定波長が変わった: {default} — 文書の警告を更新すること"
    for doc in (_SKILL, _OPERANDO_PLAYBOOK):
        text = doc.read_text(encoding="utf-8")
        hits = [ln for ln in text.splitlines() if "wavelength" in ln and str(default) in ln]
        assert hits, (
            f"{doc}: phase_id.wavelength の既定 ({default} = Cu Kα1) を明示した行が無い — "
            "③ は放射光/中性子系列でも既定のまま回し、プリアライン/再スコアが系統的に誤る"
        )
        assert re.search(r"(放射光|中性子).{0,40}(必ず|常に)|Cu 以外", text), (
            f"{doc}: 非 Cu 線源で波長指定が必須である旨の指示が無い"
        )




def test_insitu_skills_say_when_and_how_to_run_the_series_on_topas():
    """`instrument.backend` (#249) を ③ が使えるだけの案内があること (②に足したら③にも)。

    ツールが受け取れても手順書に無ければ ③ は使わない (CLAUDE.md 露出規則)。特に**エンジンを
    混ぜない**指示が無いと、修復だけ別エンジンで回して Rwp を比べる事故が起きる。
    """
    insitu = _SKILL.read_text(encoding="utf-8")
    diag = (_PLUGIN / "skills" / "operando-diagnose" / "SKILL.md").read_text(encoding="utf-8")
    assert "| `backend` |" in insitu, "insitu の instrument キー表に backend が無い"
    assert "どのエンジンで系列を回すか" in insitu
    assert "frames[].backend" in insitu, "実際に回ったエンジンの検算方法が無い"
    assert "frames[].project_path" in insitu, "TOPAS の成果物の在処が無い"
    assert "エンジンを混ぜない" in insitu
    assert "charge_constraint" in insitu and "absorber_layers" in insitu, "GSAS 専用の機能が書かれていない"
    assert "| `backend` |" in diag, "operando-diagnose の instrument キー表に backend が無い"
    assert "同じ `backend`" in diag, "修復を系列と同じエンジンで回す指示が無い"


def test_insitu_skill_says_how_to_fix_series_shared_values_on_topas():
    """系列で固定する量 (#249 受け入れ条件 3) を ③ が組めるだけの案内があること。

    ② が受け取れても、どこから値を取るか (代表フレームの結果のキー) が無ければ ③ は手で組む
    (選択配向の項の組は空間群で決まるので手では組めない)。GSAS で止まることも書く。
    """
    insitu = _SKILL.read_text(encoding="utf-8")
    assert "| `background_peaks` |" in insitu and "| `fixed_zero_deg` |" in insitu, (
        "instrument キー表に系列で固定する量が無い"
    )
    section = insitu.split("系列で固定する量 (TOPAS 専用", 1)[1].split("\n### ", 1)[0]
    for name in ("fixed_preferred_orientation", "fixed_crystallite_size_nm"):
        assert name in section, f"{name} の与え方が無い"
    for key in ("hist_profile[0].Zero", "preferred_orientation[相]", "crystallite_size_nm[相]"):
        assert key in section, f"代表フレームの結果のどこから値を取るか ({key}) が無い"
    assert "手で組まない" in section, "選択配向の係数を手で組まない指示が無い"
    assert "報告に書く" in section, "固定した値を報告する指示が無い"
    diag = (_PLUGIN / "skills" / "operando-diagnose" / "SKILL.md").read_text(encoding="utf-8")
    assert "| `background_peaks` / `fixed_zero_deg` |" in diag, "operando-diagnose に固定値の行が無い"
    assert "系列と同じ固定値" in diag, "修復を系列と同じ固定値で回す指示が無い"


def test_insitu_skill_says_fr318_works_on_both_engines():
    """FR-318 (電気化学制約) は TOPAS でも効く — 「GSAS で回す」の古い指示を残さない (#249)。

    残っていると ③ は電気化学 operando を TOPAS で回すのを避け、エンジン依存の検算ができない。
    lock_fractions の張り方がエンジンで違う (scale × 胞体積) ことも書く — 係数は同じで良い理由。
    """
    insitu = _SKILL.read_text(encoding="utf-8")
    section = insitu.split("### 3″.", 1)[1].split("\n### ", 1)[0]
    assert "GSAS-II / TOPAS のどちらでも" in section
    assert "scale × 胞体積" in section
    limits = insitu.split("**TOPAS では使えないもの", 1)[1].split("**同じ意味で効くもの**", 1)[0]
    assert "charge_constraint" not in limits, "FR-318 がまだ TOPAS で使えないものに並んでいる"
    diag = (_PLUGIN / "skills" / "operando-diagnose" / "SKILL.md").read_text(encoding="utf-8")
    assert "TOPAS は `charge_constraint`" not in diag


def test_insitu_skill_says_how_to_parallelise_a_topas_series():
    """フレーム並列 (#249) を ③ が使えるだけの案内: どこに書くか・何が並列になるか・GSAS では逐次。"""
    insitu = _SKILL.read_text(encoding="utf-8")
    section = insitu.split("### 3′.", 1)[1].split("\n### ", 1)[0]
    assert '"max_workers"' in section
    assert "ビット同一" in section, "並列でも結果が変わらないことが書かれていない"
    assert "sequential_rietveld" in section and "並列にできない" in section
    assert "逐次で回り" in section, "GSAS-II での扱いが書かれていない"
