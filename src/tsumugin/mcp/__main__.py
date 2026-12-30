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

from ..autorietveld.backends import (
    BACKEND_NAMES,
    DEFAULT_BACKEND,
    normalize_backend,
    resolve_protocol_backend,
)
from ..errors import TsumuginError
from ..evidence.ic import BICBackend
from ..model import Project
from ..selection import FinalSelectionEngine, ReviewQueue
from ..store.ledger import Ledger
from ..store.snapshot import SnapshotStore
from .server import reserve_protocol_stdout, serve_stdio
from .tools import AnalysisSession

#: 起動口だけが受ける名前 (実解析のエンジン語彙 ``BACKEND_NAMES`` には入れない)
SIMULATED = "simulated"


def build_session(backend: "str | None", wavelength: "float | None" = None) -> AnalysisSession:
    """名前のエンジンで空の ``AnalysisSession`` を組む。

    ``backend`` が ``None`` なら環境変数 ``TSUMUGIN_BACKEND``、それも無ければ既定 (gsasii)。
    ``wavelength`` (Å) が ``None`` なら環境変数 ``TSUMUGIN_WAVELENGTH``、それも無ければエンジン
    既定 (Cu Kα1)。session を取るツール (submit_analysis / identify_*) は呼び出しごとに波長を
    受けないので、Cu 以外のデータはここで合わせないと別の波長のピーク位置で比べてしまう。

    :raises UnknownBackendError: 未知の名前
    :raises GSASUnavailableError / TopasUnavailableError: エンジン未導入
    :raises ValueError: ``TSUMUGIN_WAVELENGTH`` が数でない・正でない
    """
    name = normalize_backend(backend or os.environ.get("TSUMUGIN_BACKEND"))
    if wavelength is None and os.environ.get("TSUMUGIN_WAVELENGTH"):
        wavelength = float(os.environ["TSUMUGIN_WAVELENGTH"])
    if wavelength is not None and not wavelength > 0:
        raise ValueError(f"波長は正の値 (Å) で指定してください: {wavelength!r}")
    if name == SIMULATED:
        from ..backends.simulated import SimulatedBackend

        engine: object = SimulatedBackend()
    else:
        engine = resolve_protocol_backend(name, wavelength=wavelength)
    ledger = Ledger()
    return AnalysisSession(
        project=Project(id="mcp-session"),
        backend=engine,  # type: ignore[arg-type]
        selection=FinalSelectionEngine(
            mode="agent", ledger=ledger, queue=ReviewQueue(ledger=ledger)
        ),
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
    parser.add_argument(
        "--wavelength",
        type=float,
        default=None,
        help=(
            "session を取るツールが精密化に使う波長 (Å)。省略時は環境変数 TSUMUGIN_WAVELENGTH、"
            "それも無ければ Cu Kα1 (1.5406)。放射光・中性子 CW のデータでは必ず合わせる。"
        ),
    )
    args = parser.parse_args(argv)
    # エンジンの import (GSAS-II は import 時に stdout へ print する) より先に取り置く
    protocol_stdout = reserve_protocol_stdout()
    try:
        session = build_session(args.backend, args.wavelength)
    except (TsumuginError, ValueError) as exc:
        print(
            f"tsumugin MCP サーバを起動できません ({type(exc).__name__}): {exc}\n"
            "エンジンを導入するか、合成パターンで試すだけなら --backend simulated を明示してください。",
            file=sys.stderr,
        )
        return 2
    wavelength = getattr(session.backend, "wavelength", None)
    print(
        f"tsumugin MCP: engine={type(session.backend).__name__}"
        + (f" wavelength={wavelength} A" if wavelength is not None else ""),
        file=sys.stderr,
    )
    serve_stdio(session, protocol_stdout=protocol_stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
