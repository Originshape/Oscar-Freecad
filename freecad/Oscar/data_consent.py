# SPDX-License-Identifier: Apache-2.0
"""Whether the user allowed Oscar to send data to a remote AI service, and which data (the FreeCAD side that asks is
``data_consent_gui``).

Nothing goes to a remote AI service before the user said yes to it in FreeCAD, not even a request for its list of
models. The answer is per service (``Service.key``, the address) and for the kinds of data named in the question: when a
later Oscar sends another kind, or a profile gets another address, the user is asked again. A service on this computer
(a loopback address) needs no answer, except for the models Ollama runs in its cloud.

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
    "records": "A copy of each chat on this account, with the files you attached and the STEP, STL and FreeCAD files Oscar "
               "wrote. OriginShape keeps it",
    "ratings": "A rating, with the message, the answer, the steps and a picture of the model, when you send one",
    "workspace": "While this computer is connected to the OriginShape workspace: whether it is online, and for the tasks "
                 "you start there each step and script, the feature tree and parameters, previews and exported files",
}
_WORK = ("messages", "model", "pictures", "files", "paths", "scripts", "web")
PROVIDER_KINDS = (*_WORK, "key")
ACCOUNT_KINDS = (*_WORK, "signin", "version", "system", "ai_settings", "records", "ratings")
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

        return params.get_data_consents()
    except Exception:  # noqa: BLE001 - unreadable (or no FreeCAD): no answer
        return {}


def missing(service: Service) -> tuple[str, ...]:
    """The kinds of data the user hasn't allowed ``service`` to get."""
    allowed_kinds = (_answers().get(service.key) or {}).get("kinds") or ()
    return tuple(kind for kind in service.kinds if kind not in allowed_kinds)


def allowed(service: Service | None) -> bool:
    """Whether everything Oscar sends to ``service`` was allowed (None: a service on this computer)."""
    return service is None or not missing(service)


def asked_before(service: Service) -> bool:
    return service.key in _answers()


def allow(service: Service) -> None:
    """Store the user's yes. Raises ``OSError`` when the settings file can't be written."""
    from . import params

    params.add_data_consent(service.key, service.name, service.kinds)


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
