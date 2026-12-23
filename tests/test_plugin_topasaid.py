"""同梱した TopasAId の規則文書と、その対応表の恒久ガード。

`plugins/tsumugin/third_party/topasaid/` は第三者 (MIT) の原文で、次の 3 つが崩れると実害が出る。

- **権利**: 上流には MIT の対象外のファイル (TOPAS マニュアル由来の章、ICSD 由来の CIF) がある。
  許可一覧に無いファイルが紛れたら落とす
- **同一性**: 原文への変更は `UPSTREAM.toml` に書いたものだけ。逆に適用すると上流のハッシュに戻る
- **対応表**: ③ (LLM) は原文ではなく `references/topasaid-rules-map.md` を優先して読む。規則の抜け、
  実在しないツール名・引数・コード位置は、そのまま「呼べない手順」になる
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import re
import subprocess
import tomllib
from collections import Counter
from pathlib import Path

import pytest

from tsumugin.autorietveld.model import HistogramSpec, PhaseSpec
from tsumugin.mcp._recipe_spec import KNOWN_STAGE_FLAGS
from tsumugin.mcp.tools import MCP_TOOLS

_ROOT = Path(__file__).resolve().parents[1]
_PLUGIN = _ROOT / "plugins" / "tsumugin"
_VENDOR = _PLUGIN / "third_party" / "topasaid"
_MAP = _PLUGIN / "references" / "topasaid-rules-map.md"
_SRC = _ROOT / "src" / "tsumugin"
_COMMIT = "e28dcffd23e526aec8b8347594ff261bf9895ef4"

_RULE_DOCS = (
    "references/27-rietveld-workflow-conventions.md",
    "references/29-indexing-workflow-conventions.md",
    "references/search-match-conventions.md",
)
#: 同梱してよいファイルの全部。増やすときは、上流での権利 (MIT か) を確かめてから足す。
_ALLOWED = {"LICENSE", "NOTICE", "UPSTREAM.toml", *_RULE_DOCS}

_CLASSES = ("実装済み", "可能", "未対応", "不採用", "対象外")
_RULE = r"(?:R|FI|IN|SM)\d+a?"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _upstream() -> dict:
    return tomllib.loads((_VENDOR / "UPSTREAM.toml").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 同梱物


def test_only_the_allowed_files_are_vendored():
    """許可一覧に無い上流のファイル (マニュアルの章など) を同梱しない。欠けも許さない。"""
    actual = {p.relative_to(_VENDOR).as_posix() for p in _VENDOR.rglob("*") if p.is_file()}
    assert actual == _ALLOWED
    # third_party の下に別のものを足すときも、許可一覧を通す
    assert {p.name for p in (_PLUGIN / "third_party").iterdir()} == {"topasaid"}


def test_upstream_manifest_lists_every_vendored_file():
    meta = _upstream()
    assert meta["commit"] == _COMMIT
    assert {f["path"] for f in meta["files"]} == _ALLOWED - {"UPSTREAM.toml"}


@pytest.mark.parametrize("path", sorted(_ALLOWED - {"UPSTREAM.toml"}))
def test_vendored_bytes_match_the_manifest(path: str):
    """同梱版のハッシュが記録と一致し、記録した変更を戻すと上流のハッシュになる。"""
    (entry,) = [f for f in _upstream()["files"] if f["path"] == path]
    data = (_VENDOR / path).read_bytes()
    assert b"\r" not in data, f"{path}: 改行コードが変換されている (.gitattributes を確認)"
    assert _sha256(data) == entry["sha256_vendored"]

    text = data.decode("utf-8")
    header = entry.get("header", "")
    assert text.startswith(header)
    text = text.removeprefix(header)
    for change in reversed(entry.get("changes", [])):
        assert text.count(change["new"]) == change["count"], change
        text = text.replace(change["new"], change["old"])
    assert _sha256(text.encode("utf-8")) == entry["sha256_upstream"]


def test_the_licence_files_are_verbatim():
    """`LICENSE` と `NOTICE` には手を入れない。"""
    for entry in _upstream()["files"]:
        if entry["path"] in ("LICENSE", "NOTICE"):
            assert entry["sha256_vendored"] == entry["sha256_upstream"]
            assert "changes" not in entry and "header" not in entry


def test_git_does_not_convert_line_endings_of_the_vendored_files():
    """`core.autocrlf` が有効な環境の checkout でもハッシュが変わらない。"""
    paths = [(_VENDOR / p).relative_to(_ROOT).as_posix() for p in sorted(_ALLOWED)]
    try:
        out = subprocess.run(
            ["git", "check-attr", "text", "--", *paths],
            cwd=_ROOT, capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git の作業ツリーではない")
    lines = out.splitlines()
    assert len(lines) == len(paths)
    assert all(line.endswith("text: unset") for line in lines), out


def test_third_party_notices_carry_the_licence_and_the_source():
    text = (_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert (_VENDOR / "LICENSE").read_text(encoding="utf-8").strip() in text
    assert (_VENDOR / "NOTICE").read_text(encoding="utf-8").strip() in text
    assert "https://github.com/johnsoevans/topasaid" in text
    assert _COMMIT in text


@pytest.mark.parametrize("path", _RULE_DOCS)
def test_references_to_files_that_are_not_bundled_say_so(path: str):
    """同梱していない文書・スクリプトへの参照は `TOPASAID_DIR/` (利用者の TopasAId) から書く。"""
    text = (_VENDOR / path).read_text(encoding="utf-8")
    bundled = {Path(p).name for p in _RULE_DOCS} | {_MAP.name}
    pattern = re.compile(
        r"(?P<lead>[\w./\\-]*)"
        r"(?P<target>references/[\w*.-]+|scripts/[\w*.-]+|example_inp_files|test_examples|SKILL\.md"
        r"|version\.txt)"
    )
    dangling = []
    for m in pattern.finditer(text):
        if Path(m["target"]).name in bundled:
            continue
        if not m["lead"].startswith("TOPASAID_DIR/"):
            dangling.append(m[0])
    assert not dangling, f"{path}: 参照切れ {dangling}"


# ---------------------------------------------------------------- 対応表


def _source_rules() -> list[str]:
    """原文が定義している規則番号 (`**(R7) …` の形)。"""
    found: list[str] = []
    for path in _RULE_DOCS:
        text = (_VENDOR / path).read_text(encoding="utf-8")
        found += re.findall(rf"\*\*\(({_RULE})\)", text)
    return found


def _map_text() -> str:
    return _MAP.read_text(encoding="utf-8")


def _rows() -> list[tuple[str, str, str]]:
    """対応表の行 (規則, 分類, 扱い)。"""
    return re.findall(rf"^\| ({_RULE}) \| ([^|]+?) \| (.+) \|$", _map_text(), re.MULTILINE)


def test_the_source_defines_the_expected_number_of_rules():
    """抽出が壊れて 0 件になっても、下の突き合わせは通ってしまう。"""
    rules = _source_rules()
    assert len(rules) == len(set(rules))
    assert Counter(re.sub(r"\d.*", "", r) for r in rules) == {"R": 83, "FI": 23, "IN": 26, "SM": 34}


def test_every_rule_appears_exactly_once_in_the_map():
    counts = Counter(rule for rule, _, _ in _rows())
    assert {r: n for r, n in counts.items() if n > 1} == {}
    assert set(_source_rules()) == set(counts)


def test_every_table_row_is_parsed():
    """書式の崩れた行 (列の数が違う等) が、検査から黙って外れない。"""
    loose = re.findall(rf"^\|\s*\**({_RULE})\b", _map_text(), re.MULTILINE)
    assert loose == [rule for rule, _, _ in _rows()]


def test_the_totals_in_the_map_match_its_rows():
    rows = _rows()
    assert {kind for _, kind, _ in rows} <= set(_CLASSES)
    count = Counter((re.sub(r"\d.*", "", rule), kind) for rule, kind, _ in rows)
    for prefix in ("R", "FI", "IN", "SM"):
        cells = [count[(prefix, kind)] for kind in _CLASSES]
        line = "| " + " | ".join([prefix, *map(str, cells), str(sum(cells))]) + " |"
        assert line in _map_text(), f"集計が違う。正しい行: {line}"


#: コード位置 `topas/recipe.py::build_topas_recipe` (`src/tsumugin/` からの相対)。
_LOCATION = re.compile(r"`([\w/]+\.py)::(\w+)`")
#: ② の呼び出し `auto_rietveld(backend=…)`。
_CALL = re.compile(r"`(\w+)\(([^`]*)\)`")


def test_implemented_rules_point_at_code_that_exists():
    for rule, kind, note in _rows():
        locations = _LOCATION.findall(note)
        assert kind != "実装済み" or locations, f"{rule}: 実装済みなのにコード位置が無い"
    for path, symbol in _LOCATION.findall(_map_text()):
        source = (_SRC / path).read_text(encoding="utf-8")
        assert re.search(
            rf"^\s*(?:def|class)\s+{symbol}\b|^\s*{symbol}\s*[:=]", source, re.MULTILINE
        ), f"{path} に {symbol} の定義が無い"


def test_possible_rules_name_a_tool_and_every_tool_and_argument_exists():
    for rule, kind, note in _rows():
        assert kind != "可能" or _CALL.search(note), f"{rule}: 可能なのに ② の呼び出しが無い"
        assert kind != "不採用" or "理由:" in note, f"{rule}: 不採用の理由が無い"
    for name, args in _CALL.findall(_map_text()):
        assert name in MCP_TOOLS, f"MCP_TOOLS に無いツール: {name}"
        # 入れ子 ({} や []) の中の = は引数ではないが、JSON は : で書くので出てこない
        keywords = re.findall(r"(\w+)=", args)
        unknown = set(keywords) - set(inspect.signature(MCP_TOOLS[name]).parameters)
        assert not unknown, f"{name} に無い引数: {unknown}"


def test_stage_flags_and_spec_fields_in_the_map_exist():
    text = _map_text()
    flags = set(re.findall(r"`\{\"(\w+)\":", text))
    assert flags, "段フラグの例が 1 つも拾えていない"
    assert flags <= KNOWN_STAGE_FLAGS, flags - KNOWN_STAGE_FLAGS
    for prefix, spec in (("histograms", HistogramSpec), ("phases", PhaseSpec)):
        used = set(re.findall(rf"`{prefix}\[\]\.(\w+)", text))
        assert used, f"{prefix}[] の欄が 1 つも拾えていない"
        assert used <= {f.name for f in dataclasses.fields(spec)}


def test_the_map_says_what_wins_and_how_to_run():
    """冒頭 (最初の見出しの前後) に、優先順位と INP を書かないことがある。"""
    head = _map_text().split("\n## ", 1)[0]
    assert "この対応表を優先" in head
    assert "INP を手で書かない" in head
    assert "MCP ツールだけ" in head


@pytest.mark.parametrize("skill", ["analyze", "phase-id"])
def test_skills_link_to_the_map_and_say_when_to_read_it(skill: str):
    path = _PLUGIN / "skills" / skill / "SKILL.md"
    body = path.read_text(encoding="utf-8")
    link = "../../references/topasaid-rules-map.md"
    paragraphs = [p for p in body.split("\n\n") if link in p]
    assert paragraphs, f"{skill}: 対応表への参照が無い"
    assert any("とき" in p for p in paragraphs), f"{skill}: いつ読むかが無い"
    assert (path.parent / link).resolve() == _MAP.resolve()
    assert _MAP.is_file()


def test_the_map_links_to_the_vendored_originals():
    targets = set(re.findall(r"\]\((\.\./[^)#]+)\)", _map_text()))
    assert {(_MAP.parent / t).resolve() for t in targets} >= {
        (_VENDOR / p).resolve() for p in _RULE_DOCS
    }
    assert all((_MAP.parent / t).exists() for t in targets)
