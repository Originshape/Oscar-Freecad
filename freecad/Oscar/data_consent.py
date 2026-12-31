# SPDX-License-Identifier: Apache-2.0
"""Whether the user allowed Oscar to send data to a remote AI service, and which data (the FreeCAD side that asks is
``data_consent_gui``).

Nothing goes to a remote AI service before the user said yes to it in FreeCAD, not even a request for its list of
models. The answer is per service (``Service.key``, the address) and for the kinds of data named in the question: when a
later Oscar sends another kind, or a profile gets another address, the user is asked again. A service on this computer
(a loopback address) needs no answer, except for the models Ollama runs in its cloud.

One kind is the user's choice within a yes (``OPTIONAL``): the copy of each chat that OriginShape keeps (``SHARED_CHATS``,
``records``). The question has a box for it, not ticked to start: sharing is something the user does, never something they
missed. A yes with the box unticked is a full yes to the rest, stored with the kind under ``declined``, so nobody has to
share their chats to use the account. In 0.3.0 the box started ticked (``_SHARED_IN_0_3_0``): a yes from then doesn't count and
is asked about again, a no does.
``shares_chats`` is what ``records`` asks before every request; no answer is no.

Two places ask ``allowed``, so no caller can forget to: ``profile_gate.refusal``, in front of every request to an AI
model, and ``auth.transport`` (``require_account``), which every other request to OriginShape goes through. An answer that
can't be read counts as no.

PURE PYTHON: no FreeCAD, no Qt; the answers are kept in the settings file (``params``, read lazily).
"""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .settings_wire import ACCOUNT_PROVIDER, field_of

# Every kind of data Oscar sends, in the words of the question. An id is what the stored answer names: give a kind that
# changes its meaning a new id, so that everyone is asked again.
KINDS: dict[str, str] = {
    "messages": "Your messages, the chat so far and the project's notes",
    "model": "Your open documents: the names of documents, parts and features, their dimensions, parameters, positions "
             "and materials",
    "pictures": "Pictures of the 3D view, which Oscar takes by itself to check its work",
    "files": "The files you attach: pictures, the text of text files and PDFs; of CAD and mesh files the name, the size "
             "and what Oscar measures in them",
    "paths": "Names and paths of files and folders on this computer, which can contain your user name",
    "scripts": "The scripts Oscar writes, their output, and error messages",
    "web": "What Oscar reads for you on the web, such as datasheets and part data",
    "key": "Your API key for this service, if it needs one",
    "signin": "Your OriginShape sign-in and the name of this computer",
    "version": "The version of Oscar; like any website, the service also sees this computer's internet address",
    "system": "The version of FreeCAD and your operating system",
    "ai_settings": "Your AI model settings: the names, providers, addresses and models of your profiles, never an API key",
    "shared_chats": "A copy of each chat you have in FreeCAD while you are signed in, whichever AI answers it: OriginShape's "
                   "models, your own provider or a model on this computer. It holds your messages, the answers, each step "
                   "with its script and result, the files you attached and the STEP, STL and FreeCAD files Oscar wrote. "
                   "OriginShape uses it only to understand what people ask Oscar and how it answers, so that it can support "
                   "you and improve Oscar, never to train or fine-tune AI models",
    "ratings": "A rating, with the message, the answer, the steps and a picture of the model, when you send one",
    "workspace": "While this computer is connected to the OriginShape workspace: whether it is online, and for the tasks "
                 "you start there each step and script, the feature tree and parameters, previews and exported files",
}
_WORK = ("messages", "model", "pictures", "files", "paths", "scripts", "web")
PROVIDER_KINDS = (*_WORK, "key")
SHARED_CHATS = "shared_chats"
_SHARED_IN_0_3_0 = "chat_copies"   # the same kind, asked about with a box that started ticked
OPTIONAL = (SHARED_CHATS,)   # the user can say no to these and yes to the rest
ACCOUNT_KINDS = (*_WORK, "signin", "version", "system", "ai_settings", "ratings", SHARED_CHATS)
WORKSPACE_KINDS = (*ACCOUNT_KINDS, "workspace")
UPDATE_KINDS = ("version",)


@dataclass(frozen=True)
class Service:
    """A remote AI service and what Oscar sends to it."""

    key: str                  # its address, scheme://host[:port]: what an answer is stored under
    name: str                 # what the user reads: "OpenAI (api.openai.com)"
    kinds: tuple[str, ...]
    account: bool = False     # OriginShape's server


def _origin(url: str) -> tuple[str, str]:
    """``(scheme://host[:port], host[:port])`` of ``url``, without a default port; the text itself when it isn't one."""
    try:
        parts = urlsplit(url.strip())
        scheme, host, port = parts.scheme.lower(), (parts.hostname or "").lower(), parts.port
    except ValueError:
        return url, url
    if not host:
        return url, url
    host = f"[{host}]" if ":" in host else host
    if port and port != {"http": 80, "https": 443}.get(scheme):
        host = f"{host}:{port}"
    return f"{scheme}://{host}", host


def _on_this_computer(url: str) -> bool:
    from .auth.config import is_loopback_host

    try:
        return is_loopback_host(urlsplit(url.strip()).hostname or "")
    except ValueError:
        return False


def _vendor(host: str) -> str:
    """The name of the provider preset at ``host`` ("OpenAI"), else ``""``."""
    try:
        from .params import PROVIDER_PRESETS
    except Exception:  # noqa: BLE001 - no FreeCAD (the pure tests): the host says enough
        return ""
    label = next((p["label"] for p in PROVIDER_PRESETS if p["base_url"] and _origin(p["base_url"])[1] == host), "")
    return label.split(" (")[0]


def service_for(profile: Any) -> Service | None:
    """The remote service that chatting with ``profile`` sends data to; None for one on this computer, and for a profile
    without an address (it can't be used)."""
    provider = field_of(profile, "provider") or ""
    if provider == ACCOUNT_PROVIDER:
        return account_service()
    url = field_of(profile, "base_url") or ("https://api.anthropic.com" if provider == "anthropic" else "")
    if not url.strip():
        return None
    if _on_this_computer(url):
        _name, colon, tag = str(field_of(profile, "model") or "").rpartition(":")
        if colon and (tag == "cloud" or tag.endswith("-cloud")):   # "gpt-oss:120b-cloud": the local Ollama passes the chat on
            return Service("https://ollama.com", "Ollama's cloud (ollama.com)", PROVIDER_KINDS)
        return None
    key, host = _origin(url)
    vendor = _vendor(host)
    return Service(key, f"{vendor} ({host})" if vendor else host, PROVIDER_KINDS)


def account_service(kinds: tuple[str, ...] = ACCOUNT_KINDS, url: str = "") -> Service | None:
    """OriginShape's server (the configured one, or the one at ``url``); None when it runs on this computer
    (development)."""
    from .auth import config

    if not url:
        try:
            url = config.api_url()
        except Exception:  # noqa: BLE001 - a server Oscar refuses: nothing is sent to it
            url = config.configured_url()
    if _on_this_computer(url):
        return None
    key, host = _origin(url)
    return Service(key, f"OriginShape ({host})", kinds, account=True)


def _answers() -> dict[str, dict]:
    try:
        from . import params

        answers = params.get_data_consents()
    except Exception:  # noqa: BLE001 - unreadable (or no FreeCAD): no answer
        return {}
    return {key: {**answer, "declined": [*answer["declined"], SHARED_CHATS]}
            if _SHARED_IN_0_3_0 in (answer.get("declined") or ()) and SHARED_CHATS not in (answer.get("kinds") or ())
            else answer for key, answer in answers.items()}


def missing(service: Service) -> tuple[str, ...]:
    """The kinds of data the user still has to answer for: not allowed yet, and for an ``OPTIONAL`` one not declined."""
    answer = _answers().get(service.key) or {}
    allowed_kinds, declined = answer.get("kinds") or (), answer.get("declined") or ()
    return tuple(kind for kind in service.kinds
                 if kind not in allowed_kinds and not (kind in OPTIONAL and kind in declined))


def allowed(service: Service | None) -> bool:
    """Whether the user allowed what Oscar sends to ``service``, and answered for its ``OPTIONAL`` kinds, yes or no
    (None: a service on this computer)."""
    return service is None or not missing(service)


def asked_before(service: Service) -> bool:
    return service.key in _answers()


def allow(service: Service, declined: tuple[str, ...] = ()) -> None:
    """Store the user's yes, without the ``OPTIONAL`` kinds they ``declined``. Raises ``OSError`` when the settings file
    can't be written."""
    from . import params

    no = tuple(kind for kind in service.kinds if kind in declined and kind in OPTIONAL)
    params.add_data_consent(service.key, service.name, [kind for kind in service.kinds if kind not in no], no)


def shares_chats(url: str = "") -> bool:
    """Whether the user lets OriginShape's server (at ``url``, else the configured one) keep a copy of their chats
    (``SHARED_CHATS``). True for a server on this computer (development): nothing leaves it."""
    service = account_service(url=url)
    return service is None or SHARED_CHATS in ((_answers().get(service.key) or {}).get("kinds") or ())


def share_chats(on: bool) -> None:
    """The user's change of mind about ``SHARED_CHATS`` in the settings; the rest of the yes stays. Raises ``OSError``."""
    from . import params

    service = account_service()
    if service is not None:
        kinds = (SHARED_CHATS,)
        params.add_data_consent(service.key, service.name, kinds if on else (), () if on else kinds)


def box_starts_ticked(service: Service, kind: str) -> bool:
    """How the box of an ``OPTIONAL`` kind starts: ticked only when the user ticked it before."""
    return kind in ((_answers().get(service.key) or {}).get("kinds") or ())


def withdraw(key: str) -> bool:
    """Take the yes to the service ``key`` back: nothing more is sent to it. Raises ``OSError``."""
    from . import params

    return params.remove_data_consent(key)


def granted() -> list[dict]:
    """The services the user allowed: ``[{"key", "label"}]``, for the settings dialog."""
    rows = []
    for key, answer in _answers().items():
        label = answer.get("name") or key
        if set(answer.get("kinds") or ()) == set(UPDATE_KINDS):
            label += ", update check only"
        elif SHARED_CHATS in (answer.get("declined") or ()):
            label += ", without a copy of your chats"
        rows.append({"key": key, "label": f"{label}, since {answer.get('granted_at', '')[:10]}"})
    return rows


def refusal_text(service: Service) -> str:
    return (f"Oscar sends nothing to {service.name} until you allow it in FreeCAD. It asks when you send a message, sign in "
            "or test the connection.")


def require_account(kinds: tuple[str, ...] = ACCOUNT_KINDS, url: str = "") -> None:
    """Raise ``auth.transport.NotAllowed`` unless the user allowed Oscar to send these kinds of data to OriginShape's
    server (at ``url``: the one a request is about to go to)."""
    from .auth.transport import NotAllowed

    service = account_service(kinds, url)
    if not allowed(service):
        raise NotAllowed(refusal_text(service))
