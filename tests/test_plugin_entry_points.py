"""③ プラグインの入口 (skill 名 / command 名) と手順書の分量のガード (Issue #119、ADR-0002)。

- command は同名の skill を起動する。名前が違うのは、公開後の改名が互換性を壊すために残した
  3 件だけ。新しい不一致は fail させる。
- README の対応表は実ファイルと一致する (改名・追加で黙って古くならない)。
- SKILL.md は 500 行以内。超えている 2 件は宣言し、短くなったら宣言も消させる。
"""

from __future__ import annotations

import re
from pathlib import Path

_PLUGIN = Path("plugins/tsumugin")
_README = Path("README.md")
_MAX_SKILL_LINES = 500

#: command 名 → 起動する skill 名。名前が違うものだけ (改名は互換性を壊すので残す。増やさない)。
RENAMED_COMMANDS: dict[str, str] = {
    "insitu-analyze": "insitu",
    "joint-analyze": "joint",
    "mem-fix": "mem-model-fix",
}

#: command を持たない skill。skill 名でそのまま起動できるので command は必須ではない。
SKILLS_WITHOUT_COMMAND = frozenset({"instrument"})

#: 方針 (ADR-0002) より前から 500 行を超えている skill。増やさない。
OVERSIZED_SKILLS = frozenset({"analyze", "insitu"})


def _skill_names() -> set[str]:
    names = {p.parent.name for p in _PLUGIN.glob("skills/*/SKILL.md")}
    assert names, "SKILL.md が 1 つも見つからない (パスの誤り)"
    return names


def _command_to_skill() -> dict[str, str]:
    """各 command の本文が「`X` skill を起動し」で名指しする skill。"""
    mapping: dict[str, str] = {}
    for path in sorted(_PLUGIN.glob("commands/*.md")):
        found = re.search(r"^`([a-z-]+)` skill を起動し", path.read_text("utf-8"), re.MULTILINE)
        assert found, f"{path.as_posix()} がどの skill を起動するか書いていない"
        mapping[path.stem] = found.group(1)
    assert mapping, "command が 1 つも見つからない (パスの誤り)"
    return mapping


def test_frontmatter_name_matches_skill_directory():
    """起動名は frontmatter の name が決めるので、フォルダ名と食い違わせない。"""
    for name in _skill_names():
        text = (_PLUGIN / "skills" / name / "SKILL.md").read_text("utf-8")
        assert re.search(rf"^name: {re.escape(name)}$", text, re.MULTILINE), name


def test_commands_share_the_skill_name_except_declared():
    mapping = _command_to_skill()
    unknown = {c: s for c, s in mapping.items() if s not in _skill_names()}
    assert not unknown, f"実在しない skill を起動する command: {unknown}"
    differing = {c: s for c, s in mapping.items() if c != s}
    assert differing == RENAMED_COMMANDS, (
        "command 名は起動する skill 名と同じにする (ADR-0002)。既存 3 件の改名は互換性を壊す"
    )
    assert _skill_names() - set(mapping.values()) == SKILLS_WITHOUT_COMMAND


def test_readme_table_lists_every_entry_point():
    text = _README.read_text("utf-8")
    rows = re.findall(
        r"^\| `/tsumugin:([a-z-]+)` \| (?:`/tsumugin:([a-z-]+)`|—) \|", text, re.MULTILINE
    )
    alias = {s: c for c, s in RENAMED_COMMANDS.items()}
    expected = {(name, alias.get(name, "")) for name in _skill_names()}
    assert set(rows) == expected
    assert len(rows) == len(expected), "README の表に重複した行がある"


def test_skill_documents_stay_within_the_length_limit():
    over = {
        name
        for name in _skill_names()
        if len((_PLUGIN / "skills" / name / "SKILL.md").read_text("utf-8").splitlines())
        > _MAX_SKILL_LINES
    }
    assert over == OVERSIZED_SKILLS, (
        f"{_MAX_SKILL_LINES} 行を超える SKILL.md は、実測の経緯や詳細を references/ に分ける "
        "(ADR-0002)。短くして収まったなら OVERSIZED_SKILLS から外す"
    )
