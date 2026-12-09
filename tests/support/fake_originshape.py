"""tests/support/fake_originshape.py - FakeOriginShape: a router-style fake of the OriginShape API on 127.0.0.1.

A helper module with no test case on purpose. It speaks the OriginShape API with REAL checks: PKCE S256, exact
redirect URIs, refresh-token rotation with reuse detection, and the RFC 8628 device state machine with interval
enforcement. So the plugin's auth package and the OriginShape provider are tested against the protocol, not against
mocks of themselves.
It imports nothing from ``oscar`` (``support.server`` is imported lazily, only to render a scripted ``Round``).

Usage::

    from support.fake_originshape import FakeOriginShape, follow_authorize, gateway_error, message_json, sse_text

    with FakeOriginShape() as fake:                  # binds 127.0.0.1:<free port>, serves on daemon threads
        os.environ["OSCAR_API_URL"] = fake.url       # fake.url is the API URL and the OAuth issuer
        grant = fake.issue_tokens()                  # a signed-in grant without running a flow (token JSON dict)
        key = fake.add_api_key()                     # a valid personal API key (os_live_...)
        ...
        fake.calls                                   # every request in order (RecordedCall)
        fake.counts["token:refresh_token"]           # per-route counters (COUNTER KEYS below)

ROUTES
  GET  /.well-known/oauth-authorization-server   the RFC 8414 metadata; ``metadata_overrides`` is merged over it
  GET  /.well-known/jwks.json                     {"keys": []}
  GET  /oauth/authorize                           a user who decides at once: 302 to ``redirect_uri?code=..&state=..``
                                                  (or ``?error=access_denied&state=..``). Unknown client or a redirect
                                                  URI that is not http://127.0.0.1|[::1]:<port>/callback: a 400 page,
                                                  never a redirect. Bad PKCE / response_type / scope:
                                                  error=invalid_request.
  POST /oauth/token                               form-encoded (JSON accepted):
      authorization_code  unused, unexpired (``code_ttl``), same client, exact redirect_uri,
                          BASE64URL(SHA256(code_verifier)) == code_challenge. A code used twice revokes its grant.
      refresh_token       rotates (old one marked used). Reusing a used token revokes the whole grant -> invalid_grant.
      device_code         authorization_pending | slow_down (polled faster than the interval: interval += 5) |
                          access_denied | expired_token | tokens once, then invalid_grant.
  POST /oauth/device_authorization                {device_code, user_code (XXXX-XXXX), verification_uri[_complete],
                                                  expires_in, interval}
  POST /oauth/revoke                              revokes the grant of a refresh token; always 200
  GET  /v1/me                                     ``me`` (the /v1/me shape) for a valid bearer, else 401 envelope
  GET  /v1/models                                 ``models`` (the /v1/models shape) for a valid bearer, else 401 envelope
  GET  /v1/plugin                                 ``plugin`` (latest / min version, download link): public, no bearer
  POST /v1/llm/anthropic/v1/messages              the gateway (below): the checks, then the scripted replies
  POST /v1/me/consent                             accept the Terms: 403 forbidden for a personal API key (only Oscar's
                                                  own sign-in or the website may), 400 invalid_request unless ``accept_terms`` is
                                                  true, 409 conflict for a ``terms_version`` that isn't the current one,
                                                  else 200 {"consent"}; ``me`` follows (``consent_posts``: the bodies)
  GET  /v1/me/ai-settings                         ``ai_settings`` (the AiSettings of ai-settings-sync.md) for a valid bearer;
                                                  403 forbidden for a personal API key
  PUT  /v1/me/ai-settings                         a write from Oscar: 409 conflict (``details.current``, in the error
                                                  envelope) unless ``version`` is the stored one; 400 invalid_request for
                                                  what the contract refuses (unknown fields, a field named like a
                                                  credential, a base URL with a user, password, query or fragment, names
                                                  not unique, bad ids / provider / reasoning / overrides); else 200 with
                                                  the stored settings (version + 1, ``updated_by`` "freecad")
  PUT  /v1/freecad/chats/{id}/turns/{n}           a chat record (``chat_turns[(id, n)]``, replaced when sent again) |
  PUT  /v1/freecad/chats/{id}/files?name&kind&turn   a file (``chat_files``; 201, or 200 for bytes already kept; 411
                                                  without Content-Length, 413 past ``file_limit`` / ``stl_limit``).
                                                  Both: 404 while ``me`` has no ``consent`` (a server from before the
                                                  Terms), 403 terms_required until the current Terms are accepted,
                                                  422 for an id, a turn, a name or a kind out of range
  anything else                                   404 with the API's error envelope

A valid bearer is an issued, unexpired access token whose grant is not revoked, or a key in ``api_keys`` (as
``Authorization: Bearer`` or ``x-api-key``).

SCRIPTING (plain attributes; change them at any time)
  authorize_decision = "approve" | "deny"     what the simulated user answers on /oauth/authorize
  authorize_state = None | str                replace the state in that redirect (a forged or stale callback)
  access_ttl = 900                            expires_in of new access tokens (seconds, also enforced)
  code_ttl = 60                               authorization codes expire after this (seconds)
  device_interval = 5, device_expires_in = 600   the device authorization answer
  time_scale = 1.0                            real seconds per protocol second for the device interval and expiry
                                              (0.01 runs a 5 s interval in 50 ms; the answer still says 5)
  enforce_interval = True                     answer slow_down when polled faster than the interval
  device_auto = None | "approve" | "deny"     decide automatically after ``device_auto_after`` pending polls
  me = {...}                                  the /v1/me body; ``set_account(status=, balance=, available=, low=,
                                              email=, plan=, plan_name=)`` edits the usual fields (the gateway
                                              obeys them, see GATEWAY). It has no ``consent`` / ``legal`` (a server
                                              from before the Terms) until ``set_consent(accepted=, current=)``
  models = {...}                              the /v1/models body
  ai_settings = {...}                         the stored AiSettings; ``web_edit(mutate)`` makes a write from the
                                              website (``mutate(settings)`` changes a copy; ``has_key`` and
                                              ``base_url_local`` follow the contract's rules for a website write)
  before_ai_put = None | callable(fake)       runs before a PUT is handled (a website write that lands first: a 409)
  conflict_details_beside = False             put a 409's ``details`` beside the error envelope instead of in it;
                                              ``conflict_without_details = True`` leaves them out
  metadata_overrides = {}                     merged over the discovery document (a value of None deletes the key)
  delays = {"/oauth/token": 0.3}              sleep BEFORE handling a path (to overlap concurrent requests)
  reply_delays = {"/oauth/token": 0.3}        sleep AFTER handling, before answering (the server acted; the
                                              client is still waiting)
  fail(path, status, body=None, *, method=None, headers=None, times=1)
                                              answer the next ``times`` matching requests with this status, before
                                              any route logic (the gateway's checks included); status 0 drops the
                                              connection without an answer (a network failure). ``body=None`` is
                                              an RFC 6749 error under /oauth, else an ``upstream_error`` envelope
  reject_token(token)                         the next bearer check of this access token fails with 401 (once)
  approve_device(user_code=None) / deny_device(...) / expire_device(...)   decide a pending device code (None =
                                              the latest one)

GATEWAY  (POST /v1/llm/anthropic/v1/messages)
  This fake's own checks (the answers the client must handle), each with the API's error envelope; the first that
  fails answers:
    1. bearer (above)                         401 unauthorized
    2. ``me`` user status (``enforce_account``)   403 waitlisted (action_url = links.waitlist) | 403 suspended
    3. ``llm_configured = False``             501 llm_not_configured ("The OriginShape server has no AI model
                                              configured."): a server without an AI model. Never retried.
    4. a JSON body whose ``model`` is an id in ``models`` (``enforce_models``)   400 invalid_request |
                                              400 model_unavailable
    5. ``me`` credits available > 0 (``enforce_account``)   402 insufficient_credits (action_url = links.billing)
  enforce_account = True, enforce_models = True, llm_configured = True   switch those checks
  gateway = []                                replies served in order once the checks pass; when empty, a short
                                              answer: ``sse_text()`` for ``"stream": true``, else ``message_json()``
                                              (the ``model`` in it is the alias the request named)
    items: ``sse_text(text, usage=...)``; ``message_json(text, usage=...)``; ``gateway_error(status, code,
    message, *, error_type=, action_url=, headers=)`` (the API's error envelope, e.g. 429 rate_limited with
    ``headers={"Retry-After": "2"}``); ``raw_reply(body, status=, content_type=, headers=)``; a ``str`` (=
    ``sse_text(str)``); a ``support.scripted_llm.Round`` (rendered by ``support.server.render_anthropic``)
  gateway_requests                            RecordedCall list (path, lower-case headers, json), refused ones too
  gateway_url                                 fake.url + "/v1/llm/anthropic/v1/messages"

STATE you can assert on
  calls, calls_to(path), gateway_requests, counts, grants (id -> Grant), revoked_tokens, api_keys,
  devices (user_code -> Device), refresh_state(token) -> "active" | "used" | "revoked" | "unknown",
  grant_of(refresh_token) -> Grant | None, consent_posts (bodies), chat_turns ((chat id, turn) -> body),
  chat_files (dicts: chat, name, kind, turn, size, sha256, content_length, stored), ai_settings_puts (the raw
  body of every PUT /v1/me/ai-settings, refused ones too), ai_settings_refusals (the 400 messages)

COUNTER KEYS
  "discovery", "jwks", "authorize", "token:authorization_code", "token:refresh_token", "token:device_code",
  "token:other", "device_authorization", "revoke", "me", "models", "gateway", "unauthorized", "not_found", "fault",
  "consent", "chat_turn", "chat_file"
"""

import base64
import collections
import copy
import hashlib
import json
import re
import secrets
import socketserver
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

CLIENT_ID = "oscar-freecad"
SCOPE = "oscar:chat oscar:account offline_access"
SCOPES = frozenset(SCOPE.split())
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
GATEWAY_PATH = "/v1/llm/anthropic/v1/messages"
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
_REDIRECT_RE = re.compile(r"http://(?:127\.0\.0\.1|\[::1\]):\d{1,5}/callback")
_CHALLENGE_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER_RE = re.compile(r"[A-Za-z0-9\-._~]{43,128}")
_ERROR_TYPES = {
    "unauthorized": "authentication_error", "forbidden": "permission_error", "waitlisted": "permission_error",
    "suspended": "permission_error", "insufficient_credits": "billing_error", "rate_limited": "rate_limit_error",
    "not_found": "not_found_error", "invalid_request": "invalid_request_error",
    "model_unavailable": "invalid_request_error", "conflict": "invalid_request_error", "upstream_error": "api_error",
    "llm_not_configured": "api_error", "terms_required": "permission_error",
}
_CHAT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
_CHAT_PATH_RE = re.compile(r"^/v1/freecad/chats/(?P<chat>[^/]+)/(?:turns/(?P<turn>[^/]+)|(?P<files>files))$")
_REASONS = {200: "OK", 201: "Created", 302: "Found", 400: "Bad Request", 401: "Unauthorized", 402: "Payment Required",
            403: "Forbidden", 404: "Not Found", 409: "Conflict", 411: "Length Required", 413: "Payload Too Large",
            422: "Unprocessable Entity", 429: "Too Many Requests",
            500: "Internal Server Error", 501: "Not Implemented", 502: "Bad Gateway", 503: "Service Unavailable",
            529: "Overloaded"}
LLM_NOT_CONFIGURED_MESSAGE = "The OriginShape server has no AI model configured."


# -- records and state ------------------------------------------------------------------------------------

@dataclass
class RecordedCall:
    """One request the fake received."""

    n: int
    method: str
    path: str          # without the query
    query: dict
    headers: dict      # lower-case names
    form: dict         # the parsed form body ({} for JSON or empty bodies)
    json: Any          # the parsed JSON body (None for form or empty bodies)
    raw: bytes


@dataclass
class Grant:
    """A "connected device": what a successful sign-in creates."""

    id: str
    client_id: str
    device_name: str
    scope: str
    revoked: bool = False


@dataclass
class Device:
    """One device authorization (RFC 8628)."""

    device_code: str
    user_code: str
    scope: str
    device_name: str
    interval: int
    issued_at: float
    expires_at: float
    last_poll: float
    status: str = "pending"   # pending | approved | denied | exchanged
    polls: int = 0


@dataclass
class _Code:
    code: str
    client_id: str
    redirect_uri: str
    challenge: str
    scope: str
    device_name: str
    expires_at: float
    used: bool = False
    grant_id: str = ""


@dataclass
class _Refresh:
    grant_id: str
    used: bool = False


@dataclass
class _Fault:
    path: str
    status: int
    body: bytes
    headers: dict
    method: str | None
    times: int


# -- gateway replies --------------------------------------------------------------------------------------

@dataclass
class GatewayReply:
    """A pre-built gateway answer."""

    status: int = 200
    body: bytes = b""
    content_type: str = "text/event-stream"
    headers: dict = field(default_factory=dict)


def _sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode("utf-8")


def sse_text(text: str = "Hello from the fake OriginShape gateway.", *, usage: dict | None = None,
             model: str = "oscar-default", stop_reason: str = "end_turn") -> GatewayReply:
    """An Anthropic Messages stream that answers ``text`` (``usage`` feeds message_start / message_delta)."""
    usage = dict(usage or {"input_tokens": 12, "output_tokens": 7})
    start_usage = {k: v for k, v in usage.items() if k != "output_tokens"}
    start_usage.setdefault("output_tokens", 1)
    body = b"".join([
        _sse("message_start", {"type": "message_start", "message": {
            "id": "msg_" + secrets.token_hex(6), "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None, "usage": start_usage}}),
        _sse("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
        _sse("ping", {"type": "ping"}),
        _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": text}}),
        _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                               "usage": {"output_tokens": usage.get("output_tokens", 1)}}),
        _sse("message_stop", {"type": "message_stop"}),
    ])
    return GatewayReply(200, body)


def message_json(text: str = "Hello from the fake OriginShape gateway.", *, usage: dict | None = None,
                 model: str = "oscar-default", stop_reason: str = "end_turn") -> GatewayReply:
    """A non-streaming Anthropic Messages answer (``application/json``)."""
    body = {"id": "msg_" + secrets.token_hex(6), "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}], "stop_reason": stop_reason, "stop_sequence": None,
            "usage": dict(usage or {"input_tokens": 12, "output_tokens": 7})}
    return GatewayReply(200, json.dumps(body).encode("utf-8"), "application/json")


AI_TOP_FIELDS = {"version", "active_profile_id", "profiles"}
AI_PROFILE_FIELDS = {"id", "name", "provider", "base_url", "base_url_local", "model", "reasoning", "overrides",
                     "has_key"}
AI_OVERRIDES = ("max_output", "temperature", "context_window", "tools", "ollama_native")
AI_CREDENTIAL_WORDS = ("key", "token", "secret", "password", "authorization")
_AI_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _ai_field_problem(names, allowed) -> str:
    for name in names:
        if name not in allowed:
            return f"Unknown field {name!r}. Provider keys never leave FreeCAD."
        if name != "has_key" and any(word in name.lower() for word in AI_CREDENTIAL_WORDS):
            return "Provider keys never leave FreeCAD."
    return ""


_AI_CREDENTIAL_RE = re.compile(
    r"sk-ant-[A-Za-z0-9_\-]{20,}|\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{32,}|\bos_live_[A-Za-z0-9_\-]{20,}"
    r"|\bgsk_[A-Za-z0-9]{32,}|\bxai-[A-Za-z0-9]{32,}|\bpplx-[A-Za-z0-9]{32,}|\bcsk-[A-Za-z0-9]{32,}|\bfw_[A-Za-z0-9]{20,}"
    r"|\bAIza[0-9A-Za-z_\-]{35}|\bgh[pousr]_[A-Za-z0-9]{36,}|\bxox[abprs]-[A-Za-z0-9\-]{10,}"
    r"|(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")   # as the API's guard


_AI_MASKED = re.compile(r"[*•●∙]{3,}|[xX]{4,}|(?:…|\.{2,})(?=[A-Za-z0-9])")   # the API's keys.py, word by word
_AI_MASKED_IN_KEYISH = re.compile(r"[*•●]{2}|(?<=[A-Za-z0-9])(?:…|\.{3,})")


def _ai_looks_like_a_key(text: str) -> bool:
    """The API's ``keys.looks_like_a_key``: a credential's shape, or a word that is (or holds) a masked key."""
    if _AI_CREDENTIAL_RE.search(text):
        return True
    return any(_AI_MASKED.search(w) or (re.search(r"[0-9_-]", w) and _AI_MASKED_IN_KEYISH.search(w))
               for w in text.split())


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _ai_problem_field(body) -> str:
    """The ``details.field`` of a refused body: the first profile the checks refuse (``profiles.<n>``), else ""."""
    if not isinstance(body, dict) or not isinstance(body.get("profiles"), list):
        return ""
    for index, profile in enumerate(body["profiles"]):
        if _ai_settings_problem({"version": 0, "active_profile_id": None, "profiles": [profile]}):
            return f"profiles.{index}"
    return ""


def _ai_settings_problem(body) -> str:
    """What the API refuses in a PUT /v1/me/ai-settings body (ai-settings-sync.md sections 1 and 2, as
    ``ai_settings/schemas.py`` checks it), or ""."""
    if not isinstance(body, dict):
        return "A JSON object is required."
    if any(_ai_looks_like_a_key(text) or "\x00" in text for text in _strings(body)):
        return "Provider keys never leave FreeCAD."
    problem = _ai_field_problem(body, AI_TOP_FIELDS)
    if problem:
        return problem
    if isinstance(body.get("version"), bool) or not isinstance(body.get("version"), int):
        return "version is required."
    profiles = body.get("profiles")
    if not isinstance(profiles, list) or len(profiles) > 50:
        return "profiles: at most 50."
    names, ids = set(), set()
    for p in profiles:
        if not isinstance(p, dict):
            return "A profile is an object."
        problem = _ai_field_problem(p, AI_PROFILE_FIELDS) or _ai_field_problem(p.get("overrides") or {}, set(AI_OVERRIDES))
        if problem:
            return problem
        if set(p) != AI_PROFILE_FIELDS or not isinstance(p["overrides"], dict) or set(p["overrides"]) != set(AI_OVERRIDES):
            return "A profile has every field."
        if not isinstance(p["id"], str) or not _AI_ID_RE.fullmatch(p["id"]) or p["id"] in ids:
            return "Profile ids are 1-64 of A-Z a-z 0-9 _ - and unique."
        ids.add(p["id"])
        if not isinstance(p["name"], str) or not 1 <= len(p["name"]) <= 80 or p["name"].casefold() in names:
            return "Profile names are 1-80 characters and unique."
        names.add(p["name"].casefold())
        if p["provider"] not in ("originshape", "anthropic", "openai_compat"):
            return "Unknown provider."
        if p["reasoning"] not in ("auto", "off", "low", "medium", "high"):
            return "Unknown reasoning."
        if not isinstance(p["model"], str) or len(p["model"]) > 200 or not isinstance(p["has_key"], bool) \
                or not isinstance(p["base_url_local"], bool):
            return "A profile field has the wrong type or length."
        url = p["base_url"]
        if not isinstance(url, str) or len(url) > 500:
            return "base_url: at most 500 characters."
        if p["provider"] == "originshape" and p["model"] not in ("origin1", "origin1-super"):
            return "The OriginShape account's model is origin1 or origin1-super."
        if p["provider"] == "originshape" or p["base_url_local"]:
            if url:
                return "base_url must be empty here."
        elif url:   # empty: an unfinished profile
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                return "base_url must be an http(s) URL."
            if parts.username or parts.password or parts.query or parts.fragment or "?" in url or "#" in url:
                return "Provider keys never leave FreeCAD."
        o = p["overrides"]
        checks = (o["max_output"] is None or (type(o["max_output"]) is int and 256 <= o["max_output"] <= 1_000_000),
                  o["temperature"] is None or (isinstance(o["temperature"], (int, float))
                                               and not isinstance(o["temperature"], bool) and 0 <= o["temperature"] <= 2),
                  o["context_window"] is None or (type(o["context_window"]) is int
                                                  and 1024 <= o["context_window"] <= 10_000_000),
                  o["tools"] in (None, "auto", "native", "text"),
                  o["ollama_native"] in (None, True, False))
        if not all(checks):
            return "An override is out of range."
    if body.get("active_profile_id") is not None and body["active_profile_id"] not in ids:
        return "active_profile_id must be one of the profiles."
    return ""


def envelope(code: str, message: str = "", *, error_type: str | None = None, action_url: str | None = None) -> dict:
    """The API's error body."""
    error = {"type": error_type or _ERROR_TYPES.get(code, "api_error"), "code": code, "message": message or code}
    if action_url:
        error["action_url"] = action_url
    return {"type": "error", "error": error}


def gateway_error(status: int, code: str, message: str = "", *, error_type: str | None = None,
                  action_url: str | None = None, headers: dict | None = None) -> GatewayReply:
    """An HTTP error with the spec's error envelope, e.g. ``gateway_error(402, "insufficient_credits", "...")``."""
    body = json.dumps(envelope(code, message, error_type=error_type, action_url=action_url)).encode("utf-8")
    return GatewayReply(status, body, "application/json", dict(headers or {}))


def raw_reply(body: bytes | str, *, status: int = 200, content_type: str = "text/event-stream",
              headers: dict | None = None) -> GatewayReply:
    """Any body, sent as it is (e.g. an upstream error passed through verbatim)."""
    data = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    return GatewayReply(status, data, content_type, dict(headers or {}))


def follow_authorize(authorize_url: str, *, timeout: float = 10.0) -> requests.Response:
    """Play the browser: GET the authorize URL, follow its ONE redirect (to the loopback callback) and return the
    callback's response (the plugin's page). Raises AssertionError when the authorize step does not redirect."""
    first = requests.get(authorize_url, allow_redirects=False, timeout=timeout)
    location = first.headers.get("Location")
    if first.status_code not in (301, 302, 303, 307, 308) or not location:
        raise AssertionError(f"the authorize step answered HTTP {first.status_code} without a redirect")
    return requests.get(location, allow_redirects=False, timeout=timeout)


def default_me(app: str) -> dict:
    """A /v1/me body (an approved trial account with 42.5 credits)."""
    return {
        "user": {"id": "user-1", "email": "ada@example.com", "name": "Ada", "avatar_url": None, "status": "approved",
                 "is_admin": False, "created_at": "2026-10-01T00:00:00Z"},
        "org": {"id": "org-1", "plan": "trial", "plan_name": "Trial", "subscription_status": None,
                "current_period_end": None},
        "credits": {"balance": 42.5, "available": 42.5, "low": False},
        "links": {"app": app, "billing": app + "/billing", "manage": app + "/settings", "waitlist": app + "/waitlist",
                  "download": app + "/download"},
        "plugin": {"latest_version": "0.1.0", "min_version": "0.1.0"},
    }


# Aliases the real gateway still serves but never lists in /v1/models (gateway/models_catalog.py): the retired
# spellings. The fake's gateway accepts them too, so tests with an old profile keep working the way the server does.
HIDDEN_MODELS = ("oscar-default", "oscar-fast")


def default_models() -> dict:
    """A /v1/models body as the real server sends it (gateway/models_catalog.py): the lineup only, ``origin1`` as the
    default, a 1M context window and 64000 output tokens (audit 2026-10-28: this fake listed the retired aliases, so
    tests could not see what a retired name gets)."""
    caps = {"vision": True, "tools": True, "reasoning": "adaptive", "prompt_caching": True}
    names = {"origin1": "Claude Sonnet 5.5", "origin1-super": "Claude Opus 5.5"}
    return {"default": "origin1", "data": [
        {"id": alias, "display_name": names[alias], "context_window": 1000000, "max_output_tokens": 64000,
         "capabilities": dict(caps)} for alias in names]}


# -- the server -------------------------------------------------------------------------------------------

class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:   # TCPServer's bind: HTTPServer's would do a reverse DNS lookup
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = host, port


class FakeOriginShape:
    """The fake API. See the module docstring for routes, scripting and state."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 0, start: bool = True):
        self.lock = threading.RLock()
        self.clock = time.monotonic
        self._host, self._port = host, port
        self._httpd: _Server | None = None
        self._thread: threading.Thread | None = None
        # scripting
        self.authorize_decision = "approve"
        self.authorize_state: str | None = None
        self.access_ttl = 900
        self.code_ttl = 60
        self.device_interval = 5
        self.device_expires_in = 600
        self.time_scale = 1.0
        self.enforce_interval = True
        self.device_auto: str | None = None
        self.device_auto_after = 0
        self.llm_configured = True
        self.enforce_account = True
        self.enforce_models = True
        self.metadata_overrides: dict = {}
        self.delays: dict[str, float] = {}
        self.reply_delays: dict[str, float] = {}
        self.gateway: list = []
        self.me: dict = {}
        self.models: dict = default_models()
        self.ai_settings: dict = {"version": 0, "updated_at": None, "updated_by": None, "active_profile_id": None,
                                  "profiles": []}
        self.before_ai_put = None
        self.conflict_details_beside = False
        self.conflict_without_details = False
        self.ai_settings_puts: list[bytes] = []
        self.ai_settings_refusals: list[str] = []
        self.plugin: dict = {"latest_version": "0.1.0", "min_version": "0.1.0", "download_url": ""}
        self.file_limit = 50_000_000      # PUT .../files: 413 past this (an .stl: past stl_limit)
        self.stl_limit = 100_000_000
        # state
        self.calls: list[RecordedCall] = []
        self.gateway_requests: list[RecordedCall] = []
        self.counts: collections.Counter = collections.Counter()
        self.grants: dict[str, Grant] = {}
        self.devices: dict[str, Device] = {}
        self.revoked_tokens: list[str] = []
        self.api_keys: set[str] = set()
        self.consent_posts: list = []
        self.chat_turns: dict[tuple[str, int], dict] = {}
        self.chat_files: list[dict] = []
        self._codes: dict[str, _Code] = {}
        self._refresh: dict[str, _Refresh] = {}
        self._access: dict[str, tuple[str, float]] = {}
        self._faults: list[_Fault] = []
        self._rejects: set[str] = set()
        if start:
            self.start()

    # lifecycle ------------------------------------------------------------------------------------------

    def start(self) -> "FakeOriginShape":
        """Bind and serve on a daemon thread (idempotent)."""
        if self._httpd is not None:
            return self
        owner = self

        class Handler(_Handler):
            fake = owner

        httpd = _Server((self._host, self._port), Handler)
        self._port = httpd.server_address[1]
        self._httpd = httpd
        if not self.me:
            self.me = default_me(self.url)
        self._thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
                                        name="fake-originshape")
        self._thread.start()
        return self

    def close(self) -> None:
        """Stop serving and close the socket (idempotent). ``url`` stays valid, and now refuses connections."""
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            try:
                httpd.shutdown()
            finally:
                httpd.server_close()
        if self._thread is not None:
            self._thread.join(2.0)
            self._thread = None

    shutdown = close

    def __enter__(self) -> "FakeOriginShape":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        """``http://127.0.0.1:<port>``: the API URL and the OAuth issuer."""
        return f"http://{self._host}:{self._port}"

    @property
    def gateway_url(self) -> str:
        return self.url + GATEWAY_PATH

    # helpers for tests ----------------------------------------------------------------------------------

    def issue_tokens(self, *, device_name: str = "test", scope: str = SCOPE) -> dict:
        """A new grant and its token JSON (what /oauth/token answers), without running a flow."""
        with self.lock:
            return self._tokens(self._new_grant(device_name, scope))

    def add_api_key(self, key: str | None = None) -> str:
        """Register (and return) a personal API key the fake accepts as a bearer."""
        key = key or "os_live_" + secrets.token_urlsafe(32)
        with self.lock:
            self.api_keys.add(key)
        return key

    def set_account(self, *, status: str | None = None, email: str | None = None, balance: float | None = None,
                    available: float | None = None, low: bool | None = None, plan: str | None = None,
                    plan_name: str | None = None) -> None:
        """Edit the usual /v1/me fields (``available`` follows ``balance`` unless given)."""
        with self.lock:
            if status is not None:
                self.me["user"]["status"] = status
            if email is not None:
                self.me["user"]["email"] = email
            if balance is not None:
                self.me["credits"]["balance"] = balance
                self.me["credits"]["available"] = balance if available is None else available
            elif available is not None:
                self.me["credits"]["available"] = available
            if low is not None:
                self.me["credits"]["low"] = low
            if plan is not None:
                self.me["org"]["plan"] = plan
            if plan_name is not None:
                self.me["org"]["plan_name"] = plan_name

    def set_consent(self, *, accepted: str | None = "2026-11-02", current: str = "2026-11-02",
                    marketing: bool | None = None) -> None:
        """Give /v1/me the ``consent`` and ``legal`` objects of a server that knows the Terms: the account accepted
        version ``accepted`` (None: none yet) and ``current`` is the version in force."""
        with self.lock:
            self.me["consent"] = {"terms_version": accepted, "terms_accepted_at": "2026-11-01T09:00:00Z" if accepted
                                  else None, "terms_current": accepted is not None and accepted == current,
                                  "marketing_emails": marketing}
            self.me["legal"] = {"terms_version": current, "terms_url": self.url + "/terms",
                                "privacy_url": self.url + "/privacy"}

    def _terms_current(self) -> bool:
        consent = self.me.get("consent") or {}
        return consent.get("terms_version") == (self.me.get("legal") or {}).get("terms_version") and bool(
            consent.get("terms_version"))

    def fail(self, path: str, status: int, body: Any = None, *, method: str | None = None,
             headers: dict | None = None, times: int = 1) -> None:
        """Answer the next ``times`` requests to ``path`` (and ``method``, when given) with ``status`` and ``body``
        (dict -> JSON, str/bytes as is, None -> an error body in the path's style). Status 0 drops the connection."""
        if body is None:
            body = ({"error": "temporarily_unavailable", "error_description": "scripted failure"}
                    if path.startswith("/oauth") else envelope("upstream_error", "scripted failure"))
        data = (json.dumps(body).encode("utf-8") if isinstance(body, (dict, list))
                else body.encode("utf-8") if isinstance(body, str) else bytes(body))
        with self.lock:
            self._faults.append(_Fault(path, status, data, dict(headers or {}), method, times))

    def reject_token(self, token: str) -> None:
        """Make the next bearer check of ``token`` fail with 401 (a server-side invalidation the client must
        recover from by refreshing)."""
        with self.lock:
            self._rejects.add(token)

    def approve_device(self, user_code: str | None = None) -> None:
        self._decide(user_code, "approved")

    def deny_device(self, user_code: str | None = None) -> None:
        self._decide(user_code, "denied")

    def expire_device(self, user_code: str | None = None) -> None:
        with self.lock:
            device = self._device(user_code)
            device.expires_at = self.clock() - 1.0

    def refresh_state(self, token: str) -> str:
        """``"active"``, ``"used"`` (rotated away) or ``"unknown"``; a token of a revoked grant is ``"revoked"``."""
        with self.lock:
            entry = self._refresh.get(token)
            if entry is None:
                return "unknown"
            if self.grants[entry.grant_id].revoked:
                return "revoked"
            return "used" if entry.used else "active"

    def grant_of(self, refresh_token: str) -> Grant | None:
        with self.lock:
            entry = self._refresh.get(refresh_token)
            return self.grants.get(entry.grant_id) if entry is not None else None

    def calls_to(self, path: str) -> list[RecordedCall]:
        with self.lock:
            return [c for c in self.calls if c.path == path]

    # internals (called with ``lock`` held) --------------------------------------------------------------

    def _device(self, user_code: str | None) -> Device:
        if user_code is None:
            if not self.devices:
                raise AssertionError("no device authorization was requested")
            return list(self.devices.values())[-1]
        return self.devices[user_code]

    def _decide(self, user_code: str | None, status: str) -> None:
        with self.lock:
            device = self._device(user_code)
            if device.status == "pending":
                device.status = status

    def _new_grant(self, device_name: str, scope: str) -> Grant:
        grant = Grant("grant-" + secrets.token_hex(6), CLIENT_ID, device_name, scope)
        self.grants[grant.id] = grant
        return grant

    def _tokens(self, grant: Grant) -> dict:
        access = "fake-at-" + secrets.token_urlsafe(24)
        refresh = "fake-rt-" + secrets.token_urlsafe(32)
        self._access[access] = (grant.id, self.clock() + self.access_ttl)
        self._refresh[refresh] = _Refresh(grant.id)
        return {"access_token": access, "token_type": "Bearer", "expires_in": self.access_ttl,
                "refresh_token": refresh, "scope": grant.scope}

    def _bearer(self, headers: dict) -> bool:
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else headers.get("x-api-key", "").strip()
        if not token:
            return False
        if token in self.api_keys:
            return True
        if token in self._rejects:
            self._rejects.discard(token)
            return False
        entry = self._access.get(token)
        if entry is None:
            return False
        grant_id, expires_at = entry
        return self.clock() < expires_at and not self.grants[grant_id].revoked

    def _take_fault(self, method: str, path: str) -> _Fault | None:
        for fault in self._faults:
            if fault.path == path and (fault.method is None or fault.method == method):
                fault.times -= 1
                if fault.times <= 0:
                    self._faults.remove(fault)
                return fault
        return None

    def _metadata(self) -> dict:
        url = self.url
        data = {
            "issuer": url,
            "authorization_endpoint": url + "/oauth/authorize",
            "token_endpoint": url + "/oauth/token",
            "device_authorization_endpoint": url + "/oauth/device_authorization",
            "revocation_endpoint": url + "/oauth/revoke",
            "jwks_uri": url + "/.well-known/jwks.json",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token", DEVICE_GRANT],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": sorted(SCOPES),
            "originshape": {"app_origin": url, "gateway_base_url": url + "/v1/llm/anthropic",
                            "manage_url": url + "/settings", "billing_url": url + "/billing",
                            "download_url": url + "/download"},
        }
        for key, value in self.metadata_overrides.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        return data

    # routes: each returns (status, headers, body, content type) -----------------------------------------

    def _json(self, status: int, body: Any, headers: dict | None = None) -> tuple:
        return status, dict(headers or {}), json.dumps(body).encode("utf-8"), "application/json"

    def _oauth_error(self, code: str, description: str = "", status: int = 400) -> tuple:
        body = {"error": code}
        if description:
            body["error_description"] = description
        return self._json(status, body)

    def route_discovery(self, call: RecordedCall) -> tuple:
        self.counts["discovery"] += 1
        return self._json(200, self._metadata())

    def route_jwks(self, call: RecordedCall) -> tuple:
        self.counts["jwks"] += 1
        return self._json(200, {"keys": []})

    def route_authorize(self, call: RecordedCall) -> tuple:
        self.counts["authorize"] += 1
        q = call.query
        redirect_uri = q.get("redirect_uri", "")
        if q.get("client_id") != CLIENT_ID or not _REDIRECT_RE.fullmatch(redirect_uri):
            body = b"<!doctype html><title>Sign-in error</title><p>Unknown client or redirect URI.</p>"
            return 400, {}, body, "text/html; charset=utf-8"
        state = self.authorize_state if self.authorize_state is not None else q.get("state")

        def back(**params: str) -> tuple:
            if state is not None:
                params["state"] = state
            return 302, {"Location": f"{redirect_uri}?{urlencode(params)}"}, b"", "text/plain"

        scope = q.get("scope") or SCOPE
        if (q.get("response_type") != "code" or q.get("code_challenge_method") != "S256"
                or not _CHALLENGE_RE.fullmatch(q.get("code_challenge", "")) or not set(scope.split()) <= SCOPES):
            return back(error="invalid_request", error_description="bad authorization request")
        if self.authorize_decision == "deny":
            return back(error="access_denied")
        code = "fake-code-" + secrets.token_urlsafe(16)
        self._codes[code] = _Code(code, CLIENT_ID, redirect_uri, q["code_challenge"], scope,
                                  q.get("device_name", ""), self.clock() + self.code_ttl)
        return back(code=code)

    def route_token(self, call: RecordedCall) -> tuple:
        form = call.form or (call.json if isinstance(call.json, dict) else {})
        grant_type = form.get("grant_type", "")
        if grant_type == "authorization_code":
            self.counts["token:authorization_code"] += 1
        elif grant_type == "refresh_token":
            self.counts["token:refresh_token"] += 1
        elif grant_type == DEVICE_GRANT:
            self.counts["token:device_code"] += 1
        else:
            self.counts["token:other"] += 1
            return self._oauth_error("unsupported_grant_type")
        if form.get("client_id") != CLIENT_ID:
            return self._oauth_error("invalid_client", status=401)
        if grant_type == "authorization_code":
            return self._grant_code(form)
        if grant_type == "refresh_token":
            return self._grant_refresh(form)
        return self._grant_device(form)

    def _grant_code(self, form: dict) -> tuple:
        entry = self._codes.get(form.get("code", ""))
        if entry is None:
            return self._oauth_error("invalid_grant", "unknown code")
        if entry.used:   # a code used twice revokes the grant created from it
            if entry.grant_id in self.grants:
                self.grants[entry.grant_id].revoked = True
            return self._oauth_error("invalid_grant", "code already used")
        if self.clock() >= entry.expires_at:
            return self._oauth_error("invalid_grant", "code expired")
        if form.get("redirect_uri") != entry.redirect_uri:
            return self._oauth_error("invalid_grant", "redirect_uri mismatch")
        verifier = form.get("code_verifier", "")
        if not _VERIFIER_RE.fullmatch(verifier):
            return self._oauth_error("invalid_grant", "bad code_verifier")
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
        if digest != entry.challenge:
            return self._oauth_error("invalid_grant", "PKCE verification failed")
        entry.used = True
        grant = self._new_grant(entry.device_name, entry.scope)
        entry.grant_id = grant.id
        return self._json(200, self._tokens(grant))

    def _grant_refresh(self, form: dict) -> tuple:
        entry = self._refresh.get(form.get("refresh_token", ""))
        if entry is None:
            return self._oauth_error("invalid_grant", "unknown refresh token")
        grant = self.grants[entry.grant_id]
        if grant.revoked:
            return self._oauth_error("invalid_grant", "grant revoked")
        if entry.used:   # reuse of a rotated token: theft detection revokes the whole grant
            grant.revoked = True
            return self._oauth_error("invalid_grant", "refresh token reused")
        entry.used = True
        return self._json(200, self._tokens(grant))

    def _grant_device(self, form: dict) -> tuple:
        device = next((d for d in self.devices.values() if d.device_code == form.get("device_code")), None)
        if device is None or device.status == "exchanged":
            return self._oauth_error("invalid_grant", "unknown or used device code")
        now = self.clock()
        if now >= device.expires_at:
            return self._oauth_error("expired_token")
        if device.status == "denied":
            return self._oauth_error("access_denied")
        too_fast = self.enforce_interval and now - device.last_poll < device.interval * self.time_scale
        device.last_poll = now
        if too_fast:
            device.interval += 5
            return self._oauth_error("slow_down")
        if device.status == "pending":
            device.polls += 1
            if self.device_auto in ("approve", "deny") and device.polls > self.device_auto_after:
                device.status = "approved" if self.device_auto == "approve" else "denied"
            if device.status == "denied":
                return self._oauth_error("access_denied")
            if device.status == "pending":
                return self._oauth_error("authorization_pending")
        device.status = "exchanged"
        return self._json(200, self._tokens(self._new_grant(device.device_name, device.scope)))

    def route_device_authorization(self, call: RecordedCall) -> tuple:
        self.counts["device_authorization"] += 1
        form = call.form or (call.json if isinstance(call.json, dict) else {})
        if form.get("client_id") != CLIENT_ID:
            return self._oauth_error("invalid_client", status=401)
        scope = form.get("scope") or SCOPE
        if not set(scope.split()) <= SCOPES:
            return self._oauth_error("invalid_scope")
        user_code = ""
        while not user_code or user_code in self.devices:
            letters = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(8))
            user_code = f"{letters[:4]}-{letters[4:]}"
        now = self.clock()
        device = Device("fake-dc-" + secrets.token_urlsafe(24), user_code, scope, form.get("device_name", ""),
                        self.device_interval, now, now + self.device_expires_in * self.time_scale, now)
        self.devices[user_code] = device
        return self._json(200, {
            "device_code": device.device_code, "user_code": user_code, "verification_uri": self.url + "/device",
            "verification_uri_complete": f"{self.url}/device?user_code={user_code}",
            "expires_in": self.device_expires_in, "interval": self.device_interval})

    def route_revoke(self, call: RecordedCall) -> tuple:
        self.counts["revoke"] += 1
        form = call.form or (call.json if isinstance(call.json, dict) else {})
        token = form.get("token", "")
        entry = self._refresh.get(token)
        if entry is not None:
            self.grants[entry.grant_id].revoked = True
            self.revoked_tokens.append(token)
        return self._json(200, {})

    def _unauthorized(self) -> tuple:
        self.counts["unauthorized"] += 1
        return self._json(401, envelope("unauthorized", "Sign in again."))

    def route_me(self, call: RecordedCall) -> tuple:
        self.counts["me"] += 1
        if not self._bearer(call.headers):
            return self._unauthorized()
        return self._json(200, copy.deepcopy(self.me))

    def route_models(self, call: RecordedCall) -> tuple:
        self.counts["models"] += 1
        if not self._bearer(call.headers):
            return self._unauthorized()
        return self._json(200, copy.deepcopy(self.models))

    # the AI model settings (ai-settings-sync.md) ------------------------------------------------------------

    def _api_key_bearer(self, call: RecordedCall) -> bool:
        auth = call.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else call.headers.get("x-api-key", "").strip()
        return token in self.api_keys

    def web_edit(self, mutate) -> dict:
        """A write from the website: ``mutate(settings)`` edits a copy of the stored settings. As the contract says, an
        existing profile keeps the stored ``has_key`` / ``base_url_local`` (a non-empty ``base_url`` clears
        ``base_url_local``) and a new one starts with both false. Returns the new settings."""
        with self.lock:
            current = copy.deepcopy(self.ai_settings)
            stored = {p["id"]: p for p in current["profiles"]}
            mutate(current)
            for profile in current["profiles"]:
                old = stored.get(profile["id"])
                profile["has_key"] = bool(old and old.get("has_key"))
                local = bool(old and old.get("base_url_local"))
                profile["base_url_local"] = local and not profile.get("base_url")
                profile.setdefault("overrides", {k: None for k in AI_OVERRIDES})
            current.update(version=current["version"] + 1, updated_by="web",
                           updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            self.ai_settings = current
            return copy.deepcopy(current)

    def route_ai_settings_get(self, call: RecordedCall) -> tuple:
        self.counts["ai_settings_get"] += 1
        if not self._bearer(call.headers):
            return self._unauthorized()
        if self._api_key_bearer(call):
            return self._json(403, envelope("forbidden", "Only the website or Oscar's own sign-in may."))
        return self._json(200, copy.deepcopy(self.ai_settings))

    def route_ai_settings_put(self, call: RecordedCall) -> tuple:
        self.counts["ai_settings_put"] += 1
        self.ai_settings_puts.append(call.raw)
        if not self._bearer(call.headers):
            return self._unauthorized()
        if self._api_key_bearer(call):
            return self._json(403, envelope("forbidden", "Only the website or Oscar's own sign-in may."))
        if self.before_ai_put is not None:
            hook, self.before_ai_put = self.before_ai_put, None
            hook(self)
        body = call.json if isinstance(call.json, dict) else None
        problem, where = _ai_settings_problem(body), _ai_problem_field(body)
        if problem:
            self.ai_settings_refusals.append(problem)
            error = envelope("invalid_request", problem)
            if where:
                error["error"]["details"] = [{"field": where, "message": problem}]
            return self._json(400, error)
        if body["version"] != self.ai_settings["version"]:
            error = envelope("conflict", "The settings changed since you read them.")
            details = {"current": copy.deepcopy(self.ai_settings)}
            if self.conflict_details_beside:
                error["details"] = details
            elif not self.conflict_without_details:
                error["error"]["details"] = details
            return self._json(409, error)
        self.ai_settings = {"version": self.ai_settings["version"] + 1,
                            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "updated_by": "freecad",
                            "active_profile_id": body["active_profile_id"], "profiles": copy.deepcopy(body["profiles"])}
        return self._json(200, copy.deepcopy(self.ai_settings))

    def route_plugin(self, call: RecordedCall) -> tuple:
        self.counts["plugin"] += 1
        body = copy.deepcopy(self.plugin)
        body["download_url"] = body["download_url"] or self.url + "/download"
        return self._json(200, body)

    def route_consent(self, call: RecordedCall) -> tuple:
        self.counts["consent"] += 1
        if not self._bearer(call.headers):
            return self._unauthorized()
        body = call.json if isinstance(call.json, dict) else {}
        self.consent_posts.append(copy.deepcopy(call.json))
        auth = call.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else call.headers.get("x-api-key", "").strip()
        if token in self.api_keys:
            return self._json(403, envelope("forbidden", "An API key can't accept the Terms. Accept them on the "
                                            "OriginShape website, or sign in to Oscar with your OriginShape account."))
        if "consent" not in self.me:
            return self._json(404, envelope("not_found", "Not found."))
        if body.get("accept_terms") is not True:
            return self._json(400, envelope("invalid_request", "accept_terms must be true."))
        current = (self.me.get("legal") or {}).get("terms_version")
        if body.get("terms_version") != current:
            return self._json(409, envelope("conflict", "These are not the current Terms."))
        consent = self.me["consent"]
        consent.update(terms_version=current, terms_accepted_at="2026-11-02T10:00:00Z", terms_current=True)
        if body.get("marketing_emails") is not None:
            consent["marketing_emails"] = bool(body["marketing_emails"])
        return self._json(200, {"consent": copy.deepcopy(consent)})

    def _records_refusal(self, call: RecordedCall) -> tuple | None:
        """The answer of the first check of a chat record route that fails, or None."""
        if not self._bearer(call.headers):
            return self._unauthorized()
        if "consent" not in self.me:   # a server from before the Terms has no such route
            self.counts["not_found"] += 1
            return self._json(404, envelope("not_found", "Not found."))
        status = (self.me.get("user") or {}).get("status")
        if status in ("waitlisted", "suspended"):
            return self._json(403, envelope(status, f"Your account is {status}."))
        if not self._terms_current():
            return self._json(403, envelope("terms_required", "Accept the current Terms first."))
        return None

    def route_chat_turn(self, call: RecordedCall) -> tuple:
        self.counts["chat_turn"] += 1
        refusal = self._records_refusal(call)
        if refusal is not None:
            return refusal
        match = _CHAT_PATH_RE.match(call.path)
        chat, turn = match["chat"], match["turn"]
        if not _CHAT_ID_RE.fullmatch(chat) or not turn.isdigit() or int(turn) > 100_000:
            return self._json(422, envelope("invalid_request", "chat id or turn out of range"))
        body = call.json
        if not isinstance(body, dict) or not isinstance(body.get("prompt"), str) or len(body["prompt"]) > 100_000:
            return self._json(422, envelope("invalid_request", "bad record"))
        self.chat_turns[(chat, int(turn))] = copy.deepcopy(body)
        return self._json(200, {"ok": True})

    def route_chat_file(self, call: RecordedCall) -> tuple:
        self.counts["chat_file"] += 1
        refusal = self._records_refusal(call)
        if refusal is not None:
            return refusal
        chat = _CHAT_PATH_RE.match(call.path)["chat"]
        name, kind = call.query.get("name", ""), call.query.get("kind", "")
        if not _CHAT_ID_RE.fullmatch(chat) or not 1 <= len(name) <= 255 or kind not in ("attachment", "output"):
            return self._json(422, envelope("invalid_request", "chat id, name or kind out of range"))
        if "content-length" not in call.headers:
            return self._json(411, envelope("length_required", "Send a Content-Length."))
        limit = self.stl_limit if name.lower().endswith(".stl") else self.file_limit
        if len(call.raw) > limit:
            return self._json(413, envelope("too_large", "The file is too large."))
        digest = hashlib.sha256(call.raw).hexdigest()
        known = next((f for f in self.chat_files if f["sha256"] == digest and f["stored"]), None)
        turn = call.query.get("turn")
        self.chat_files.append({"chat": chat, "name": name, "kind": kind, "turn": int(turn) if turn else None,
                                "size": len(call.raw), "sha256": digest, "stored": known is None,
                                "content_length": int(call.headers["content-length"])})
        answer = {"id": (known or {}).get("id") or secrets.token_hex(8), "sha256": digest, "size": len(call.raw)}
        self.chat_files[-1]["id"] = answer["id"]
        return self._json(200 if known else 201, answer)

    def _gateway_refusal(self, call: RecordedCall) -> tuple | None:
        """The answer of the first server check that fails (after the bearer), or None."""
        user, links = self.me.get("user") or {}, self.me.get("links") or {}
        status = user.get("status")
        if self.enforce_account and status == "waitlisted":
            return self._json(403, envelope("waitlisted", "Your account is on the waitlist.",
                                            action_url=links.get("waitlist")))
        if self.enforce_account and status == "suspended":
            return self._json(403, envelope("suspended", "Your account is suspended."))
        if not self.llm_configured:
            return self._json(501, envelope("llm_not_configured", LLM_NOT_CONFIGURED_MESSAGE))
        if self.enforce_models:
            if not isinstance(call.json, dict):
                return self._json(400, envelope("invalid_request", "The request body is not a JSON object."))
            ids = [m.get("id") for m in self.models.get("data", []) if isinstance(m, dict)]
            if call.json.get("model") not in ids and call.json.get("model") not in HIDDEN_MODELS:
                return self._json(400, envelope("model_unavailable", f"Use one of: {', '.join(map(str, ids))}."))
        available = (self.me.get("credits") or {}).get("available", 0)
        if self.enforce_account and isinstance(available, (int, float)) and available <= 0:
            return self._json(402, envelope("insufficient_credits", "You have no credits left.",
                                            action_url=links.get("billing")))
        return None

    @staticmethod
    def _reply_model(call: RecordedCall) -> str:
        alias = call.json.get("model") if isinstance(call.json, dict) else None
        return alias if isinstance(alias, str) and alias else "oscar-default"

    def route_gateway(self, call: RecordedCall) -> tuple:
        self.counts["gateway"] += 1
        self.gateway_requests.append(call)
        if not self._bearer(call.headers):
            return self._unauthorized()
        refusal = self._gateway_refusal(call)
        if refusal is not None:
            return refusal
        model = self._reply_model(call)
        if self.gateway:
            item = self.gateway.pop(0)
        else:
            streaming = isinstance(call.json, dict) and call.json.get("stream") is True
            item = sse_text(model=model) if streaming else message_json(model=model)
        if isinstance(item, str):
            item = sse_text(item, model=model)
        if not isinstance(item, GatewayReply) and hasattr(item, "events"):   # a support.scripted_llm.Round
            from support.server import render_anthropic   # lazy: it imports oscar

            chunks, terminal = render_anthropic(item, model)
            item = GatewayReply(200, b"".join(chunks + terminal))
        if not isinstance(item, GatewayReply):
            raise TypeError(f"cannot serve a {type(item).__name__} from the fake gateway")
        headers = {"Cache-Control": "no-cache", **item.headers}
        return item.status, headers, item.body, item.content_type

    def route_for(self, method: str, path: str) -> str | None:
        """The route of a path that ``ROUTES`` can't name exactly (one with an id in it): the chat records here, more
        in a subclass (``fake_workspace.FakeWorkspace``, which falls back to this one). None: 404."""
        match = _CHAT_PATH_RE.match(path) if method == "PUT" else None
        if match is None:
            return None
        return "route_chat_file" if match["files"] else "route_chat_turn"

    ROUTES = {
        ("GET", "/.well-known/oauth-authorization-server"): "route_discovery",
        ("GET", "/.well-known/jwks.json"): "route_jwks",
        ("GET", "/oauth/authorize"): "route_authorize",
        ("POST", "/oauth/token"): "route_token",
        ("POST", "/oauth/device_authorization"): "route_device_authorization",
        ("POST", "/oauth/revoke"): "route_revoke",
        ("GET", "/v1/me"): "route_me",
        ("POST", "/v1/me/consent"): "route_consent",
        ("GET", "/v1/models"): "route_models",
        ("GET", "/v1/plugin"): "route_plugin",
        ("GET", "/v1/me/ai-settings"): "route_ai_settings_get",
        ("PUT", "/v1/me/ai-settings"): "route_ai_settings_put",
        ("POST", GATEWAY_PATH): "route_gateway",
    }


class _Handler(BaseHTTPRequestHandler):
    fake: FakeOriginShape
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's signature
        pass

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        fake = self.fake
        parts = urlsplit(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        headers = {k.lower(): v for k, v in self.headers.items()}
        form: dict = {}
        body_json: Any = None
        if raw:
            if "json" in headers.get("content-type", ""):
                try:
                    body_json = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body_json = None
            else:
                form = dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))
        with fake.lock:
            call = RecordedCall(len(fake.calls) + 1, method, parts.path,
                                dict(parse_qsl(parts.query, keep_blank_values=True)), headers, form, body_json, raw)
            fake.calls.append(call)
        delay = fake.delays.get(parts.path)
        if delay:
            time.sleep(delay)
        with fake.lock:
            fault = fake._take_fault(method, parts.path)
            if fault is not None:
                fake.counts["fault"] += 1
                answer = (fault.status, fault.headers, fault.body, "application/json")
            else:
                route = FakeOriginShape.ROUTES.get((method, parts.path)) or fake.route_for(method, parts.path)
                if route is None:
                    fake.counts["not_found"] += 1
                    answer = fake._json(404, envelope("not_found", "Not found."))
                else:
                    try:
                        answer = getattr(fake, route)(call)
                    except Exception as e:  # noqa: BLE001 - a fake bug is answered, never a stderr traceback
                        answer = fake._json(500, envelope("upstream_error", f"fake error: {type(e).__name__}: {e}"))
        status, extra, body, content_type = answer
        reply_delay = fake.reply_delays.get(parts.path)
        if reply_delay:
            time.sleep(reply_delay)
        if status == 0:   # a scripted network failure: drop the connection without an answer
            self.close_connection = True
            return
        try:
            self.send_response(status, _REASONS.get(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            for name, value in extra.items():
                self.send_header(name, str(value))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            pass
        self.close_connection = True
