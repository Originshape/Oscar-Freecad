# SPDX-License-Identifier: Apache-2.0
"""What an external client of the MCP bridge does: read the token file, send the token with every request."""

import json
import os
import xmlrpc.client

from freecad.Oscar.cad import server

from .isolation import fresh_dir


def start(engine, port: int = 0, **kw) -> str:
    """``server.start`` with a token file in the test sandbox; the start message."""
    kw.setdefault("token_file", os.path.join(fresh_dir("bridge_"), "token.json"))
    return server.start(engine, port, **kw)


def token() -> str:
    """The running server's token, read from the file it named (never from its memory)."""
    with open(server.token_file(), encoding="utf-8") as f:
        return json.load(f)["token"]


def proxy(url: str = "", *, with_token: str | None = None) -> xmlrpc.client.ServerProxy:
    """A client of the running bridge that presents its token (or ``with_token``)."""
    return xmlrpc.client.ServerProxy(url or f"http://127.0.0.1:{server.port()}", allow_none=True,
                                     headers=[(server.TOKEN_HEADER, token() if with_token is None else with_token)])
