"""プラグインから MCP サーバを起動できること (``python -m tsumugin.mcp`` と plugin.json の配線)。

③ のスキルは ② の MCP ツールを呼ぶ前提で書かれているが、以前は stdio サーバを起動する
入口がどこにも無く、plugin.json にも ``mcpServers`` が無かった — プラグインを入れても
ツールが 1 つも現れない。ここでは入口・配線・マーケットプレイスの 3 点を固定する。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tsumugin.backends.simulated import SimulatedBackend
from tsumugin.errors import GSASUnavailableError
from tsumugin.mcp import __main__ as launcher
from tsumugin.mcp.tools import AnalysisSession

_ROOT = Path(__file__).resolve().parents[1]
_PLUGIN = _ROOT / "plugins" / "tsumugin"
_MANIFEST = json.loads((_PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
_MARKET = json.loads((_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))


@pytest.fixture
def no_fd_swap(monkeypatch):
    # main() は fd 1 を付け替える。pytest の捕捉を壊さないよう、テスト内では取り置きを差し替える
    sentinel = object()
    monkeypatch.setattr(launcher, "reserve_protocol_stdout", lambda: sentinel)
    return sentinel


def test_build_session_uses_named_backend():
    session = launcher.build_session("simulated")
    assert isinstance(session, AnalysisSession)
    assert isinstance(session.backend, SimulatedBackend)
    # 仮説の裁定 (compare/accept) は evidence が無いと動かない
    assert session.evidence is not None


def test_build_session_defaults_to_gsasii(monkeypatch):
    seen: list[object] = []

    def fake_resolve(name, **_kw):
        seen.append(name)
        return SimulatedBackend()

    monkeypatch.setattr(launcher, "resolve_protocol_backend", fake_resolve)
    monkeypatch.delenv("TSUMUGIN_BACKEND", raising=False)
    launcher.build_session(None)
    assert seen == ["gsasii"]


def _capture_resolve(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def fake_resolve(name, **kw):
        calls.append({"name": name, **kw})
        return SimulatedBackend()

    monkeypatch.setattr(launcher, "resolve_protocol_backend", fake_resolve)
    return calls


def test_wavelength_defaults_to_engine_default(monkeypatch):
    calls = _capture_resolve(monkeypatch)
    monkeypatch.delenv("TSUMUGIN_WAVELENGTH", raising=False)
    launcher.build_session("gsasii")
    assert calls[0]["wavelength"] is None


def test_wavelength_reaches_engine_from_env_and_argument(monkeypatch):
    # session を取るツールは呼び出しごとに波長を受けない — 放射光データを Cu Kα1 で比べないよう
    # 起動時の波長が必ずエンジンへ届くこと
    calls = _capture_resolve(monkeypatch)
    monkeypatch.setenv("TSUMUGIN_WAVELENGTH", "0.79958")
    launcher.build_session("gsasii")
    launcher.build_session("gsasii", 0.5)  # 引数が環境変数に勝つ
    assert [c["wavelength"] for c in calls] == [0.79958, 0.5]


@pytest.mark.parametrize("bad", ["abc", "0", "-1.5"])
def test_bad_wavelength_refuses_to_start(monkeypatch, capsys, no_fd_swap, bad):
    _capture_resolve(monkeypatch)
    monkeypatch.setenv("TSUMUGIN_WAVELENGTH", bad)
    monkeypatch.setattr(launcher, "serve_stdio", lambda s, **_kw: pytest.fail("served"))
    assert launcher.main(["--backend", "gsasii"]) == 2
    assert capsys.readouterr().out == ""


def test_build_session_reads_backend_from_env(monkeypatch):
    seen: list[object] = []
    monkeypatch.setattr(
        launcher,
        "resolve_protocol_backend",
        lambda name, **_kw: seen.append(name) or SimulatedBackend(),
    )
    monkeypatch.setenv("TSUMUGIN_BACKEND", "topas")
    launcher.build_session(None)
    assert seen == ["topas"]


def test_missing_engine_is_not_silently_replaced_by_simulation(monkeypatch, capsys, no_fd_swap):
    # GSAS-II が無いときに SimulatedBackend で黙って起動すると、合成パターンの結果を実解析と
    # 取り違える。起動を止め、理由を stderr に出す (stdout は JSON-RPC 専用)。
    def unavailable(name, **_kw):
        raise GSASUnavailableError("GSAS-II が見つかりません")

    monkeypatch.setattr(launcher, "resolve_protocol_backend", unavailable)
    served: list[object] = []
    monkeypatch.setattr(launcher, "serve_stdio", lambda s, **_kw: served.append(s))
    assert launcher.main([]) != 0
    assert served == []
    out = capsys.readouterr()
    assert out.out == ""
    assert "GSAS-II" in out.err and "--backend simulated" in out.err


def test_main_serves_stdio_with_built_session(monkeypatch, no_fd_swap):
    served: list[tuple[AnalysisSession, object]] = []
    monkeypatch.setattr(
        launcher, "serve_stdio", lambda s, *, protocol_stdout: served.append((s, protocol_stdout))
    )
    assert launcher.main(["--backend", "simulated"]) == 0
    assert len(served) == 1
    session, out = served[0]
    assert isinstance(session.backend, SimulatedBackend)
    # JSON-RPC は取り置いた stdout へ書く (プロセスの stdout には他の出力が混ざる)
    assert out is no_fd_swap


def test_unknown_backend_name_is_refused(monkeypatch, capsys, no_fd_swap):
    monkeypatch.setattr(launcher, "serve_stdio", lambda s, **_kw: pytest.fail("served"))
    assert launcher.main(["--backend", "topaz"]) != 0
    assert "topaz" in capsys.readouterr().err


def test_reserved_stdout_carries_only_protocol_output():
    # GSAS-II は import 時・精密化中に stdout へ print する。混ざると JSON-RPC が読めず止まる
    # (実測: 取り置き無しの起動はハンドシェイクで固まった)。print も C 層の write(1) も stderr へ。
    code = (
        "import os\n"
        "from tsumugin.mcp.server import reserve_protocol_stdout\n"
        "out = reserve_protocol_stdout()\n"
        "print('noise-print')\n"
        "os.write(1, b'noise-fd\\n')\n"
        "out.write('protocol\\n'); out.flush()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, cwd=_ROOT, timeout=60, check=True
    )
    assert proc.stdout.strip() == b"protocol"
    assert b"noise-print" in proc.stderr and b"noise-fd" in proc.stderr


def test_plugin_manifest_launches_this_module():
    server = _MANIFEST["mcpServers"]["tsumugin"]
    assert server["args"][-2:] == ["-m", "tsumugin.mcp"]
    # 入れたプラグインはキャッシュへ複写されるので、リポジトリへの相対パスでは起動できない。
    # Python は利用者が環境変数で指す (未設定なら PATH の python)。
    assert "${TSUMUGIN_PYTHON" in server["command"]


def test_marketplace_points_at_plugin():
    entries = {p["name"]: p for p in _MARKET["plugins"]}
    entry = entries["tsumugin"]
    assert (_ROOT / entry["source"]).resolve() == _PLUGIN.resolve()
    # 版は plugin.json の 1 か所だけに持つ (2 か所にあると上げ忘れた側が更新検出を止める)
    assert "version" not in entry
