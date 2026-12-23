"""同梱した TopasAId の規則文書と、その対応表の恒久ガード。

`plugins/tsumugin/third_party/topasaid/` は第三者 (MIT) の原文で、次の 3 つが崩れると実害が出る。

- **権利**: 上流には MIT の対象外のファイル (TOPAS マニュアル由来の章、ICSD 由来の CIF) がある。
  許可一覧に無いファイルが紛れたら落とす
- **同一性**: 原文への変更は `UPSTREAM.toml` に書いたものだけ。逆に適用すると上流のハッシュに戻る
- **対応表**: ③ (LLM) は原文ではなく `references/topasaid-rules-map.md` を優先して読む。規則の抜け、
  実在しないツール名・引数・コード位置は、そのまま「呼べない手順」になる
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_PLUGIN = _ROOT / "plugins" / "tsumugin"
_VENDOR = _PLUGIN / "third_party" / "topasaid"
_MAP = _PLUGIN / "references" / "topasaid-rules-map.md"
_COMMIT = "e28dcffd23e526aec8b8347594ff261bf9895ef4"

_RULE_DOCS = (
    "references/27-rietveld-workflow-conventions.md",
    "references/29-indexing-workflow-conventions.md",
    "references/search-match-conventions.md",
)
#: 同梱してよいファイルの全部。増やすときは、上流での権利 (MIT か) を確かめてから足す。
_ALLOWED = {"LICENSE", "NOTICE", "UPSTREAM.toml", *_RULE_DOCS}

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
