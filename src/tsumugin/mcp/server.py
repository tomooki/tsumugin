"""MCP サーバ (SDK 依存の薄いアダプタ層 / M4 / REQ-021/102/303/405 / interfaces.py mcp/server 節)。

**2 層分離 (D7)**: MCP ツール群の実処理は SDK 非依存の ``mcp.tools`` が担い、本モジュールは MCP
プロトコル (JSON-RPC) との配線のみを担う薄いアダプタ層である。``MCP_TOOLS`` を単一情報源として
低レベル MCP ``Server`` の ``list_tools`` / ``call_tool`` ハンドラへ MCP ツール群を配線する。

**SDK 遅延 import 契約 (WebUIUnavailableError と対称)**: コア依存は numpy のみ (CLAUDE.md /
REQ-403)。``mcp`` SDK は optional extra ``mcp``。**トップレベルで mcp を import しない**ことで、
``import tsumugin.mcp.server`` 自体は SDK 未導入でも成功させる。SDK を要求するのは
``create_mcp_server`` / ``serve_stdio`` / ``serve_local`` の呼び出し時点のみで、未導入なら
``MCPUnavailableError`` (extra 導入案内) へ変換する (REQ-102/EDGE-009)。実処理関数 ``mcp.tools``
は本例外・SDK に一切依存せず動作する。

**無認証ネットワーク公開しない (REQ-303/405)**: 既定は stdio トランスポート (``serve_stdio``、
本質的にローカル)。``serve_local`` はローカルバインド (``host="127.0.0.1"`` 既定) の任意
トランスポートに限り、外部公開の口を構造的に作らない。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TextIO

from ..errors import MCPUnavailableError
from .tools import MCP_TOOLS, SESSION_TRANSITIONS, AnalysisSession

if TYPE_CHECKING:  # 【型のみ参照】: 実行時 import を避けコア依存 (numpy のみ) を汚染しない 🔵 REQ-403
    pass

__all__ = [
    "AnalysisSession",
    "create_mcp_server",
    "reserve_protocol_stdout",
    "serve_local",
    "serve_stdio",
]

# 【未導入誘導メッセージ】: extra mcp の導入手順 (pip / uv 両方) を明示する (WebUI と対称) 🟡
_MCP_EXTRA_HINT = (
    "MCP サーバには optional extra 'mcp' (公式 Model Context Protocol Python SDK) が必要です。"
    "`pip install 'tsumugin[mcp]'` または `uv sync --extra mcp` で導入してください。"
)


def _require_mcp() -> Any:
    """mcp SDK を遅延 import し、未導入なら誘導エラーへ変換する (WebUI ``_require_fastapi`` と対称)。

    【機能概要】: ``import mcp`` を関数内で行い、未導入 (ImportError/ModuleNotFoundError) を
      ``MCPUnavailableError`` (extra mcp 案内) へ変換する遅延 import ゲート。
    【実装方針】: モジュール読込時ではなく呼び出し時に評価することで、SDK 未導入環境でも
      ``import tsumugin.mcp.server`` を成功させる (遅延 import 契約, WebUIUnavailableError 対称)。
    🔵 信頼性レベル: 遅延 import 契約は interfaces.py mcp/server 節 / CLAUDE.md 由来。
    """
    try:
        # 【遅延 import】: 呼び出し時にのみ mcp SDK を要求する 🔵 REQ-102
        import mcp  # noqa: F401
    except ImportError as exc:  # 【未導入捕捉】: extra mcp 案内へ変換 (ModuleNotFoundError も含む) 🔵
        raise MCPUnavailableError(_MCP_EXTRA_HINT) from exc
    return mcp


def create_mcp_server(session: AnalysisSession) -> object:
    """MCP ``Server`` を構築し ``MCP_TOOLS`` の MCP ツール群を実処理関数へ配線して返す。🔵 REQ-021/102

    【SDK 遅延 import】: 本関数呼び出し時にのみ mcp SDK を import。未導入なら
      ``MCPUnavailableError`` を送出する (実処理関数 ``mcp.tools`` は SDK 非依存で動作,
      REQ-102/EDGE-009)。
    【配線】: ``MCP_TOOLS`` を単一情報源に、低レベル ``mcp.server.Server`` の ``list_tools`` /
      ``call_tool`` ハンドラへ MCP ツール群を登録する。各ツールは第 1 引数 ``session`` を束縛して
      呼び出され、素の型 dict 応答を JSON テキストコンテンツとして返す。
    【非破壊】: 渡された session は書き換えない (2 層分離, D7)。``submit_analysis`` の結果は、
      ``SESSION_TRANSITIONS`` が返す新しい session をサーバ内で持ち替えて後続のツールへ渡す。
    🔵 信頼性レベル: シグネチャ・MCP ツール群配線は interfaces.py mcp/server 節 / REQ-021 に確定。

    Args:
        session: MCP ツール群が委譲先へアクセスするための不変 facade (``AnalysisSession``)。

    Returns:
        構築済みの MCP ``Server`` インスタンス (呼び出し側が任意トランスポートで駆動する)。

    Raises:
        MCPUnavailableError: optional extra ``mcp`` (mcp SDK) 未導入のとき。
    """
    # 【遅延 import ゲート】: 未導入なら extra mcp 案内で早期に送出する 🔵 REQ-102
    _require_mcp()
    import json

    import mcp.types as mcp_types
    from mcp.server import Server

    server: Any = Server("tsumugin")
    current = session

    # 【ツール記述子】: MCP_TOOLS の**全**ツールを list_tools で公開する。内訳は MCP_TOOLS 側が
    #   単一情報源 (M4 8 + M6 2 + M8 実構造 3 + M9 逐次 3 + M8-③ MEM 3 + operando 診断 4 = 23)。
    #   ここに総数を焼き込まない (レジストリへの追加が本モジュールの記述と乖離しないように)。
    #   入力スキーマは緩い object (追加プロパティ許容) とし、実処理関数側の引数検証・既定値へ委ねる 🔵
    _tool_descriptors = [
        mcp_types.Tool(
            name=name,
            description=(getattr(fn, "__doc__", None) or name).strip().splitlines()[0],
            inputSchema={"type": "object", "additionalProperties": True},
        )
        for name, fn in MCP_TOOLS.items()
    ]

    @server.list_tools()
    async def _list_tools() -> list[Any]:
        # 【ツール公開】: MCP_TOOLS の全 len(MCP_TOOLS) 記述子をそのまま返す (単一情報源) 🔵 REQ-021
        return _tool_descriptors

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict[str, Any] | None) -> list[Any]:
        # 【境界縮退】: ③ (LLM) が不正な kwarg / 未知ツール名を渡しても例外を MCP 境界へ貫通させず、
        #   正常経路と同じ TextContent(JSON) 形で {"error", "error_type"} dict へ縮退する
        #   (CLAUDE.md 不変条件「② ツールは例外を送出しない」)。json.dumps(allow_nan=False) が
        #   NaN/inf 混入時に送出する ValueError もここで同様に縮退する 🔵
        nonlocal current
        try:
            # 【配線】: 名前から実処理関数を引き当て、session を束縛して委譲する 🔵 REQ-021
            fn = MCP_TOOLS.get(name)
            if fn is None:
                raise ValueError(f"unknown tool: {name}")
            kwargs = dict(arguments or {})
            # 【第 1 引数束縛】: session-facade 型ツール (M4/M6) は (session, **kwargs) 形で session を
            #   束縛する。M8 の実構造 Rietveld ツール (rietveld_tools) は session を取らない計器+
            #   アクチュエータのため kwargs のみで呼ぶ。第 1 引数名で判別する (architecture.md §6) 🔵
            import inspect

            params = list(inspect.signature(fn).parameters)  # type: ignore[arg-type]
            advanced = current
            if name in SESSION_TRANSITIONS:
                result, advanced = SESSION_TRANSITIONS[name](current, **kwargs)
            elif params and params[0] == "session":
                result = fn(current, **kwargs)  # type: ignore[operator]
            else:
                result = fn(**kwargs)  # type: ignore[operator]
            # 【応答整形】: 素の型 dict を JSON テキストコンテンツで返す (SDK が転送) 🔵
            text = json.dumps(result, allow_nan=False)
            # 応答を返せたときだけ持ち替える (失敗した投入で前の結果を失わない)
            current = advanced
        except Exception as exc:  # 【境界縮退】: 例外は他の error dict と同型で返す 🔵
            text = json.dumps({"error": str(exc), "error_type": type(exc).__name__})
        return [mcp_types.TextContent(type="text", text=text)]

    return server


def reserve_protocol_stdout() -> "TextIO":
    """プロセスの stdout を JSON-RPC 専用に取り置き、以後の出力を全て stderr へ回す。

    GSAS-II は import 時と精密化の途中で stdout に print する (``GSAS-II binary directory: …``
    など)。stdio トランスポートでは stdout の 1 行 1 行が JSON-RPC として読まれるので、混ざると
    クライアントがメッセージを読めず止まる。Python の ``print`` だけでなく C 拡張の書き込みも
    防ぐため、fd 1 そのものを stderr へ付け替え、元の fd 1 の複製だけを返す。

    **エンジンを import する前に呼ぶ** (import 時の print も防ぐため)。
    """
    import io
    import os
    import sys

    sys.stdout.flush()
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return io.TextIOWrapper(os.fdopen(protocol_fd, "wb"), encoding="utf-8")


def serve_stdio(session: AnalysisSession, *, protocol_stdout: "TextIO | None" = None) -> None:
    """既定・ローカルの stdio トランスポートで MCP サーバを起動する (ブロッキング)。🔵 REQ-405

    【機能概要】: ``create_mcp_server(session)`` を構築し、stdio トランスポート
      (標準入出力・本質的にローカル) で駆動する。ネットワーク露出の口を持たない。
    【SDK 遅延 import】: 未導入なら ``create_mcp_server`` 内で ``MCPUnavailableError`` を送出する。
    🔵 信頼性レベル: シグネチャ・stdio 既定は interfaces.py mcp/server 節 / REQ-405 に依拠。

    Args:
        session: 配信対象の ``AnalysisSession``。
        protocol_stdout: JSON-RPC を書く先 (``reserve_protocol_stdout`` の戻り値)。省略時は
            プロセスの stdout (他の出力が混ざらないことを呼び出し側が保証する)。

    Raises:
        MCPUnavailableError: optional extra ``mcp`` (mcp SDK) 未導入のとき。
    """
    # 【遅延 import ゲート】: 未導入なら create_mcp_server 内で extra mcp 案内が上がる 🔵 REQ-102
    server = create_mcp_server(session)
    import anyio
    from mcp.server.stdio import stdio_server

    out = anyio.wrap_file(protocol_stdout) if protocol_stdout is not None else None

    async def _run() -> None:
        # 【stdio 駆動】: 標準入出力ストリームで Server を走らせる (ローカル・無公開) 🔵 REQ-405
        async with stdio_server(stdout=out) as (read_stream, write_stream):
            await server.run(  # type: ignore[attr-defined]
                read_stream, write_stream, server.create_initialization_options()
            )

    # 【ブロッキング配信】: stdio でローカルサーバを起動する 🔵 REQ-405
    anyio.run(_run)


def serve_local(session: AnalysisSession, *, host: str = "127.0.0.1", port: int = 0) -> None:
    """ローカルバインド (既定 ``127.0.0.1``) の任意トランスポートで起動する。🟡 REQ-303/405

    【機能概要】: ローカルホストへバインドした MCP サーバを起動する。既定 ``host="127.0.0.1"`` /
      ``port=0`` (任意ポート)。
    【SDK 遅延 import】: 未導入なら ``create_mcp_server`` 内で ``MCPUnavailableError`` を送出する。

    .. warning::
        本サーバに認証は無い。``host`` を ``127.0.0.1`` 以外 (例 ``0.0.0.0``) に変更すると、
        解析データ全量が同一ネットワークへ無認証で公開される。M4 はローカル利用専用であり、
        外部公開はサポートしない (REQ-303/405)。既定は localhost バインドで外部公開の口を作らない。
    🟡 信頼性レベル: シグネチャ・既定値は interfaces.py mcp/server 節 / REQ-303/405 に依拠、
      トランスポート駆動は SDK バージョン差があり実装時確定。

    Args:
        session: 配信対象の ``AnalysisSession``。
        host: バインドホスト (kw-only)。既定 ``127.0.0.1`` (localhost・外部非公開)。
        port: バインドポート (kw-only)。既定 ``0`` (OS 任意ポート)。

    Raises:
        MCPUnavailableError: optional extra ``mcp`` (mcp SDK) 未導入のとき。
    """
    # 【遅延 import ゲート】: 未導入なら create_mcp_server 内で extra mcp 案内が上がる 🔵 REQ-102
    server = create_mcp_server(session)
    import anyio
    from mcp.server.streamable_http import StreamableHTTPServerTransport

    # 【ローカルバインド担保】: 127.0.0.1 以外への公開口を構造的に作らない。SSE/HTTP トランスポートは
    #   ASGI アプリとして host/port にバインドして駆動する (無認証ゆえ既定 localhost 固定) 🟡 REQ-303
    async def _run() -> None:
        transport = StreamableHTTPServerTransport(mcp_session_id=None)
        import uvicorn
        from starlette.applications import Starlette
        from starlette.routing import Mount

        async def _handle_streamable_http(scope: Any, receive: Any, send: Any) -> None:
            await transport.handle_request(scope, receive, send)

        app = Starlette(routes=[Mount("/mcp", app=_handle_streamable_http)])

        async def _serve_connection() -> None:
            async with transport.connect() as (read_stream, write_stream):
                await server.run(  # type: ignore[attr-defined]
                    read_stream, write_stream, server.create_initialization_options()
                )

        config = uvicorn.Config(app, host=host, port=port, log_level="warning")
        async with anyio.create_task_group() as tg:
            tg.start_soon(_serve_connection)
            await uvicorn.Server(config).serve()

    anyio.run(_run)
