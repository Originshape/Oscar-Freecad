# SPDX-License-Identifier: Apache-2.0
"""The API keys of the user's own providers: in the system keychain, never in the settings file.

Each key is one entry of ``auth.keystore`` (the store the OriginShape sign-in uses: the macOS Keychain, Windows
Credential Manager, the Secret Service; a file only the user can read where none can be used) under a random name, its
*ref*. The settings file holds the ref (a profile's ``key_ref``) and never the key. ``params`` calls ``attach`` on the
profiles it reads, so everything else in Oscar sees ``api_key`` as before, and ``detach`` on the profiles it writes.

* A changed key is saved under a new ref before the settings file is written, and the old entry goes after it. A failure
  on the way leaves the old file with its old keys (``KeyNotSaved``, an ``OSError``: nothing was changed).
* An empty ``api_key`` next to a ``key_ref`` is a key that could not be read (a locked keychain): the ref stays, and so
  does the key. Only the user removes one (``Profile.set_key("")``, or the profile itself): that clears the ref.
* A key read once is remembered for this session, so the keychain isn't asked at every read of the settings.
* ``redact`` takes the keys out of the text of a settings file: an older Oscar left copies of it with keys in them.

PURE PYTHON: no FreeCAD, no Qt.
"""

import errno
import json
import re
import threading
import time
from typing import Any

from .auth import keystore
from .turnlog import log_event

RETRY_S = 60.0   # a key that couldn't be read is asked for again after this, not at every read of the settings

# "api_key": "..." in the text of a settings file; the string may be cut off by the end of a truncated file
_KEY_TEXT = re.compile(rb'"api_key"(\s*:\s*)("(?:[^"\\]|\\.)*(?:"|\\?\Z))', re.DOTALL)

_LOCK = threading.RLock()
_KNOWN: dict[str, str] = {}          # ref -> key
_UNREADABLE: dict[str, float] = {}   # ref -> when reading it failed (time.monotonic)


class KeyNotSaved(OSError):
    """No store took a key, so the settings were not written either."""


def _ref_of(profile: dict) -> str:
    ref = profile.get("key_ref")
    return ref if keystore.is_key_ref(ref) else ""


def _key_of(profile: dict) -> str:
    key = profile.get("api_key")
    return key.strip() if isinstance(key, str) else ""


def _read(ref: str) -> str:
    """The key of ``ref``, ``""`` when it can't be read now."""
    with _LOCK:
        if ref in _KNOWN:
            return _KNOWN[ref]
        failed = _UNREADABLE.get(ref)
        if failed is not None and time.monotonic() - failed < RETRY_S:
            return ""
        reason = "no_entry"
        try:
            key = keystore.load_key(ref)
        except keystore.KeystoreError as e:
            key, reason = "", e.code
        if key:
            _KNOWN[ref] = key
            _UNREADABLE.pop(ref, None)
        else:
            _UNREADABLE[ref] = time.monotonic()
            log_event("provider_key", outcome="unreadable", reason=reason)
        return key


def _holds(ref: str, key: str) -> bool:
    try:
        return keystore.load_key(ref) == key
    except keystore.KeystoreError:
        return False


def _save(key: str) -> tuple[str, bool]:
    """``(ref, new)`` of a stored ``key``: an entry that already holds it, else a new one, read back before it counts."""
    known = next((ref for ref, value in _KNOWN.items() if value == key), "")
    if known and _holds(known, key):   # it may have been deleted in the keychain itself
        return known, False
    ref, reason = keystore.new_key_ref(), "not_read_back"
    try:
        keystore.save_key(ref, key)
        saved = keystore.load_key(ref) == key
    except keystore.KeystoreError as e:
        saved, reason = False, e.code
    if not saved:
        log_event("provider_key", outcome="not_saved", reason=reason)
        _delete(ref)
        raise KeyNotSaved(errno.EIO, "the API key could not be saved in the system keychain, so nothing was changed. "
                                     "Unlock the keychain and try again")
    _KNOWN[ref] = key
    return ref, True


def _delete(ref: str) -> None:
    _KNOWN.pop(ref, None)
    _UNREADABLE.pop(ref, None)
    try:
        keystore.delete_key(ref)
    except keystore.KeystoreError as e:
        log_event("provider_key", outcome="not_deleted", reason=e.code)


def refs(profiles: Any) -> set[str]:
    """The refs that stored profiles use."""
    if not isinstance(profiles, list):
        return set()
    return {ref for ref in (_ref_of(p) for p in profiles if isinstance(p, dict)) if ref}


def attach(profiles: list[dict]) -> None:
    """Give profiles, as the settings file holds them, their ``api_key`` (in place). A key that is still in the file
    itself stays as it is."""
    for profile in profiles:
        if not _key_of(profile):
            ref = _ref_of(profile)
            profile["api_key"] = _read(ref) if ref else ""


def detach(profiles: list[dict]) -> tuple[list[dict], set[str]]:
    """``(the profiles as the settings file keeps them, the refs made for them)``. Raises ``KeyNotSaved``, with nothing
    kept, when a key can't be stored."""
    stored: list[dict] = []
    made: set[str] = set()
    with _LOCK:
        try:
            for profile in profiles:
                ref, key = _ref_of(profile), _key_of(profile)
                if key and _KNOWN.get(ref) != key:
                    ref, new = _save(key)
                    if new:
                        made.add(ref)
                kept = {name: value for name, value in profile.items() if name not in ("api_key", "key_ref")}
                stored.append({**kept, "key_ref": ref} if ref else kept)
        except KeyNotSaved:
            discard(made)
            raise
    return stored, made


def discard(unused: set[str]) -> None:
    """Remove the entries of refs that no profile uses any more."""
    with _LOCK:
        for ref in unused:
            _delete(ref)


def unreadable(profile: Any) -> bool:
    """Whether a ``params.Profile`` has a stored key that couldn't be read."""
    return bool(getattr(profile, "key_ref", "")) and not getattr(profile, "api_key", "")


def retry() -> None:
    """Ask for the keys that couldn't be read at the next read of the settings (the user is trying again)."""
    with _LOCK:
        _UNREADABLE.clear()


def in_plain_text(profiles: Any) -> bool:
    """Whether profiles, as the settings file holds them, have a key in them (from an older Oscar, or by hand)."""
    return isinstance(profiles, list) and any(isinstance(p, dict) and _key_of(p) for p in profiles)


def redact(raw: bytes, *, save: bool = False) -> bytes:
    """The text of a settings file, whole or damaged, without the keys in it: each becomes the ``key_ref`` of the entry
    that holds it. A key without an entry gets one with ``save`` (the text may be its only copy; raises ``KeyNotSaved``)
    and is left out otherwise. A key cut off by the end of the file is left out."""
    def replace(match: "re.Match[bytes]") -> bytes:
        try:
            key = json.loads(match.group(2).decode("utf-8")).strip()
        except ValueError:   # cut off, or not text
            key = ""
        if not key:
            return b'"api_key"' + match.group(1) + b'""'
        ref = _save(key)[0] if save else next((r for r, value in _KNOWN.items() if value == key), "")
        return b'"key_ref"' + match.group(1) + b'"' + ref.encode("ascii") + b'"'

    with _LOCK:
        return _KEY_TEXT.sub(replace, raw)


def storage_note() -> str:
    """Where the keys are kept on this computer, for the settings dialog."""
    if keystore.backend_name() == "file" or keystore.keys_in_file():
        return ("Oscar can't use a system keychain on this computer, so your API keys are kept in a file that only your "
                "user account can read.")
    return "Your API keys are kept in the system keychain."


def forget() -> None:
    """Drop what this session remembers (tests)."""
    with _LOCK:
        _KNOWN.clear()
        _UNREADABLE.clear()
