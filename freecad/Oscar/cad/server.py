"""Oscar MCP bridge server.

Exposes the CadEngine over XML-RPC on localhost so external AI clients can
drive the application the same way the built-in chat does. The server owns
no CAD state of its own: every call is forwarded to the shared engine, which
routes document/view work onto the GUI thread.

Security posture: loopback only, only for non-browser clients, and (W4) a
per-start token. The engine can run arbitrary code (execute_code), so a web
page the user happens to have open must not be able to reach it — neither
with a plain cross-site POST nor via DNS rebinding. Requests are therefore
refused when they carry an Origin header (browsers send one on a
cross-site POST; XML-RPC clients never do), when the Host header is not
this loopback listener (DNS rebinding), when the body is not text/xml (a
cross-site request that skips the CORS preflight cannot be), or when the
body is oversized. And since v1 accepted any local client that could spell
XML-RPC, every request must now present the bridge's own token in the
``X-Oscar-Token`` header (constant-time comparison, before dispatch: an
unauthenticated call never reaches the engine). The token is random per
start — restarting the bridge rotates it, and the old token dies with the
server that issued it — and is delivered through a user-only file the
caller names (``freecad.Oscar.bridge.token_file_path``: the settings folder, or
``OSCAR_BRIDGE_TOKEN_FILE``), the same OS-level protection the credential
keystore's file fallback uses. Deployed clients that cannot present a token
yet run with ``OSCAR_BRIDGE_REQUIRE_TOKEN=0``: the documented legacy mode
(v1 behavior, unauthenticated). Binding to anything wider than localhost
stays a decision for a future version with real remote authentication —
not silently here.
"""

import hmac
import json
import os
import re
import secrets
import socket
import socketserver
import tempfile
import threading
import xmlrpc.client
from urllib.parse import urlsplit
from xmlrpc.server import SimpleXMLRPCRequestHandler, SimpleXMLRPCServer

DEFAULT_PORT = 9876   # freecad.Oscar.bridge.configured_port() applies OSCAR_BRIDGE_PORT on top of this
TOKEN_HEADER = "X-Oscar-Token"            # the header every request must carry when a token is required
ENV_REQUIRE_TOKEN = "OSCAR_BRIDGE_REQUIRE_TOKEN"   # "0" = the legacy unauthenticated mode (v1 clients)

# A script can legitimately be large, but nothing a client sends needs more.
MAX_REQUEST_BYTES = 32 * 1024 * 1024

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# Characters outside the XML 1.0 Char set. xmlrpc.client only escapes & < >,
# so one stray ESC/NUL in a script's output makes the whole reply ill-formed
# and the client loses the result of a call that already ran.
_XML_ILLEGAL = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _clean(value):
    """Replace XML-illegal characters in every string of a reply value."""
    if isinstance(value, str):
        return _XML_ILLEGAL.sub("\ufffd", value)
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def token_required() -> bool:
    """True unless ``OSCAR_BRIDGE_REQUIRE_TOKEN=0`` (the legacy mode for clients deployed before the token).

    Read at START time: the running server keeps the decision it started with, like the port."""
    return os.environ.get(ENV_REQUIRE_TOKEN, "1") != "0"


def _write_token_file(path: str, port: int, token: str) -> None:
    """Write the token file: user-only (0600), replaced atomically — the keystore file's discipline.

    The JSON keeps the token under the field name ``token`` so anything that ever parses and logs this
    structure hits turnlog's write-time redaction; the value itself is never logged by this module."""
    payload = json.dumps({"port": port, "token": token}, indent=1) + "\n"
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".oscar_bridge_token.", dir=folder, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        try:
            os.chmod(tmp, 0o600)   # best effort: meaningful on POSIX; on Windows the user profile's ACL does the work
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _remove_quietly(path: str) -> None:
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


class _Handler(SimpleXMLRPCRequestHandler):
    def _reject(self, code: int, reason: str) -> None:
        self.close_connection = True
        self.send_response(code, reason)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()
        # The request body was never read; closing on unread data makes the
        # kernel send an RST that can wipe the response before the client
        # reads it. Half-close, then drain a bounded amount.
        try:
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(0.5)
            left = 1 << 20
            while left > 0:
                chunk = self.connection.recv(65536)
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:
            pass

    def _host_is_this_listener(self) -> bool:
        host = self.headers.get("Host")
        if host is None:
            return True  # HTTP/1.0-style client; browsers always send Host
        try:
            parts = urlsplit("//" + host.strip())
            name, port = parts.hostname, parts.port
        except ValueError:
            return False
        return ((name or "").lower() in _LOOPBACK_HOSTS
                and port == self.server.server_address[1])

    def do_POST(self):
        # Every check runs before the body is read.
        if self.headers.get("Origin") is not None:
            return self._reject(403, "cross-origin requests are not accepted")
        if not self._host_is_this_listener():
            return self._reject(403, "unexpected Host header")
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        if ctype.strip().lower() != "text/xml":
            return self._reject(415, "Content-Type must be text/xml")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._reject(411, "Content-Length required")
        if size < 0 or size > MAX_REQUEST_BYTES:
            return self._reject(413, "request too large")
        token = getattr(self.server, "bridge_token", None)
        if token is not None:
            presented = self.headers.get(TOKEN_HEADER)
            if not presented:
                return self._reject(401, "bridge token required: send it in the X-Oscar-Token header "
                                         "(the token is in the file the bridge named when it started)")
            if not hmac.compare_digest(presented, token):
                return self._reject(401, "invalid bridge token")
        super().do_POST()


class _ThreadingXMLRPCServer(socketserver.ThreadingMixIn, SimpleXMLRPCServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second process bind a port that is
    # still listening; on POSIX it only skips TIME_WAIT.
    allow_reuse_address = os.name != "nt"

    def _dispatch(self, method, params):
        try:
            return _clean(super()._dispatch(method, params))
        except xmlrpc.client.Fault:
            raise
        except Exception as exc:
            # Same text the stdlib would build, minus illegal characters.
            raise xmlrpc.client.Fault(1, _clean("%s:%s" % (type(exc), exc)))


_server: _ThreadingXMLRPCServer | None = None
_thread: threading.Thread | None = None
_stopper: threading.Thread | None = None


def start(engine, port: int = DEFAULT_PORT, host: str = "127.0.0.1", token_file: str = "") -> str:
    """Start serving the engine; returns a status message.

    ``token_file`` (resolved by ``freecad.Oscar.bridge.token_file_path``) is where the per-start token is delivered.
    With the token required (the default) and no file location available, the bridge refuses to serve rather
    than silently accept unauthenticated clients."""
    global _server, _thread
    if host not in _LOOPBACK_HOSTS:
        return f"bridge refused to bind {host!r} — loopback only"
    if _stopper is not None:
        # A stop() still releasing the socket would make this bind fail.
        _stopper.join(2.0)
    if _server is not None:
        return f"Oscar MCP bridge already running on {_server.server_address[1]}"
    require = token_required()
    token = ""
    if require and not (token_file or "").strip():
        return ("bridge not started: a token is required but no token-file location is available "
                "(set OSCAR_BRIDGE_TOKEN_FILE)")
    try:
        server = _ThreadingXMLRPCServer(
            (host, port), requestHandler=_Handler,
            allow_none=True, logRequests=False
        )
    except OSError as e:
        return f"bridge could not bind {host}:{port} — {e}"
    if require:
        token = secrets.token_urlsafe(32)
        try:
            _write_token_file(token_file, server.server_address[1], token)
        except OSError as e:
            server.server_close()
            return f"bridge not started: could not write the token file ({token_file}) — {e}"
        server.bridge_token = token        # the handler compares against this, in constant time
        server.token_file = token_file
    else:
        server.bridge_token = None         # legacy mode: no authentication (v1 behavior)
        server.token_file = ""
        # A file left by an earlier token-mode run on this port would promise
        # a token nobody will be asked for: remove it (same port = ours).
        _remove_quietly(token_file)

    server.register_instance(engine)
    _thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05},
        daemon=True, name="oscar-bridge"
    )
    _thread.start()
    _server = server
    if require:
        return (f"Oscar MCP bridge listening on {host}:{server.server_address[1]} "
                f"(token file: {token_file})")
    return (f"Oscar MCP bridge listening on {host}:{server.server_address[1]} "
            f"(unauthenticated legacy mode: {ENV_REQUIRE_TOKEN}=0)")


def stop() -> str:
    """Stop the server and release the port."""
    global _server, _thread, _stopper
    if _server is None:
        return "bridge was not running"

    server, _thread = _server, None
    _server = None
    _remove_quietly(getattr(server, "token_file", ""))

    def shutdown():
        server.shutdown()
        server.server_close()

    # shutdown() blocks until the accept loop exits; never stall the GUI over
    # it — but give the (50 ms poll) loop a moment so the port is normally
    # free by the time we return, and start() waits for stragglers.
    _stopper = threading.Thread(target=shutdown, daemon=True,
                                name="oscar-bridge-stop")
    _stopper.start()
    _stopper.join(1.0)
    return "bridge stopped"


def is_running() -> bool:
    return _server is not None


def port() -> int:
    return _server.server_address[1] if _server else DEFAULT_PORT


def token_file() -> str:
    """The path of the current server's token file ("" when stopped or in legacy mode). Never the token itself."""
    return getattr(_server, "token_file", "") if _server else ""


def requires_token() -> bool:
    """True when the running server demands the token (False in legacy mode; the default when stopped)."""
    return getattr(_server, "bridge_token", None) is not None
