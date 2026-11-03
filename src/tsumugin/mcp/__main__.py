"""``python -m tsumugin.mcp`` — ② の MCP ツール群を stdio で配信する (③ プラグインの起動口)。

プラグイン (``plugins/tsumugin/.claude-plugin/plugin.json`` の ``mcpServers``) はこのモジュールを
起動する。stdout は JSON-RPC 専用 (``reserve_protocol_stdout``) なので、起動できない理由は
stderr に出して非 0 で終える。

**エンジンは名前で選び、無ければ止める**: 仮説探索/相同定の系 (``submit_analysis`` /
``identify_*`` など session を取るツール) は session の backend で精密化する。GSAS-II が
無い環境で ``SimulatedBackend`` へ黙って落とすと、合成パターンの結果を実解析と取り違える。
シミュレーションは ``--backend simulated`` と明示したときだけ使う。
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

from ..autorietveld.backends import BACKEND_NAMES, DEFAULT_BACKEND, resolve_protocol_backend
from ..errors import TsumuginError
from ..evidence.ic import BICBackend
from ..model import Project
from ..selection import FinalSelectionEngine
from ..store.ledger import Ledger
from ..store.snapshot import SnapshotStore
from .server import reserve_protocol_stdout, serve_stdio
from .tools import AnalysisSession

#: 起動口だけが受ける名前 (実解析のエンジン語彙 ``BACKEND_NAMES`` には入れない)
SIMULATED = "simulated"


def build_session(backend: "str | None") -> AnalysisSession:
    """名前のエンジンで空の ``AnalysisSession`` を組む。

    ``backend`` が ``None`` なら環境変数 ``TSUMUGIN_BACKEND``、それも無ければ既定 (gsasii)。

    :raises UnknownBackendError: 未知の名前
    :raises GSASUnavailableError / TopasUnavailableError: エンジン未導入
    """
    name = (backend or os.environ.get("TSUMUGIN_BACKEND") or DEFAULT_BACKEND).strip().lower()
    if name == SIMULATED:
        from ..backends.simulated import SimulatedBackend

        engine: object = SimulatedBackend()
    else:
        engine = resolve_protocol_backend(name)
    ledger = Ledger()
    return AnalysisSession(
        project=Project(id="mcp-session"),
        backend=engine,  # type: ignore[arg-type]
        selection=FinalSelectionEngine(mode="agent", ledger=ledger),
        ledger=ledger,
        snapshots=SnapshotStore(ledger=ledger),
        evidence=BICBackend(),
    )


def main(argv: "Sequence[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tsumugin.mcp",
        description="Tsumugin の MCP ツール群を stdio で配信する。",
    )
    parser.add_argument(
        "--backend",
        default=None,
        help=(
            f"仮説探索/相同定で使う精密化エンジン ({', '.join((*BACKEND_NAMES, SIMULATED))})。"
            f"省略時は環境変数 TSUMUGIN_BACKEND、それも無ければ {DEFAULT_BACKEND}。"
        ),
    )
    args = parser.parse_args(argv)
    # エンジンの import (GSAS-II は import 時に stdout へ print する) より先に取り置く
    protocol_stdout = reserve_protocol_stdout()
    try:
        session = build_session(args.backend)
    except TsumuginError as exc:
        print(
            f"tsumugin MCP サーバを起動できません ({type(exc).__name__}): {exc}\n"
            "エンジンを導入するか、合成パターンで試すだけなら --backend simulated を明示してください。",
            file=sys.stderr,
        )
        return 2
    serve_stdio(session, protocol_stdout=protocol_stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
