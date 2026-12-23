"""The Oscar MCP bridge — localhost access for external AI clients.

External assistants (anything speaking XML-RPC to localhost) get the exact
same engine the built-in Oscar chat uses: every bridge call lands on the
shared CadEngine, which owns GUI-thread routing, the script namespace and
the background-job registry. Default port 9876, loopback only;
``OSCAR_BRIDGE_PORT`` overrides it (a test instance can then run beside
the user's live app, e.g. the GUI smoke test in CI).

W4: requests must carry the bridge token (``X-Oscar-Token``; see
``freecad.Oscar.cad.server``). The token lives for one server run and is delivered
through ``token_file_path()`` below — a port-specific file in Oscar's
settings folder (or ``OSCAR_BRIDGE_TOKEN_FILE``), user-only. Clients that
cannot present it yet: run the app with ``OSCAR_BRIDGE_REQUIRE_TOKEN=0``
(the documented legacy mode).
"""

import os

import FreeCAD

from .auth.config import settings_dir
from .cad import server as _server
from .cad.engine import get_engine

DEFAULT_PORT = 9876
ENV_PORT = "OSCAR_BRIDGE_PORT"
ENV_TOKEN_FILE = "OSCAR_BRIDGE_TOKEN_FILE"


def configured_port() -> int:
    """The port the bridge uses: ``OSCAR_BRIDGE_PORT`` when it is an integer in 1..65535, else 9876.

    Read at call time. A value that is not a valid port is ignored (the default applies) instead of
    stopping the application from starting its bridge."""
    raw = os.environ.get(ENV_PORT, "").strip()
    try:
        port = int(raw)
    except ValueError:
        return DEFAULT_PORT
    return port if 1 <= port <= 65535 else DEFAULT_PORT


def token_file_path(port: int | None = None) -> str:
    """Where this bridge's token is (to be) written: ``OSCAR_BRIDGE_TOKEN_FILE`` when set, else a
    port-specific file in Oscar's settings folder; ``""`` when neither exists (the server then refuses
    to run with a token required — it never serves unauthenticated by accident).

    The name carries the port so a second instance (``OSCAR_BRIDGE_PORT``, e.g. a test beside the
    live app) writes its own file instead of overwriting the live one."""
    override = (os.environ.get(ENV_TOKEN_FILE) or "").strip()
    if override:
        return override
    folder = settings_dir()
    if not folder:
        return ""
    return os.path.join(folder, f"oscar_bridge_token_{port or configured_port()}.json")


def start(port: int | None = None) -> str:
    from .cad import dispatch

    dispatch.init()  # called from GUI contexts (autostart, menu command)
    chosen = port or configured_port()
    message = _server.start(get_engine(), chosen, token_file=token_file_path(chosen))
    FreeCAD.Console.PrintMessage(message + "\n")
    return message


def stop() -> str:
    return _server.stop()


def is_running() -> bool:
    return _server.is_running()


def status_line() -> str:
    if _server.is_running():
        line = f"running on port {_server.port()}"
        if _server.token_file():
            return f"{line} (token file: {_server.token_file()})"
        if not _server.requires_token():
            return f"{line} (unauthenticated legacy mode)"
        return line
    return f"stopped (port {configured_port()})"
