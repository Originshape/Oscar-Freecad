# SPDX-License-Identifier: Apache-2.0
"""The one gate in front of every request to an AI service: chat, Test connection, the model list, the metadata probe, the
website's test. ``refusal(profile)`` says why a profile can't be used now.

PURE PYTHON: no FreeCAD, no Qt.
"""

from typing import Any

from . import data_consent, provider_keys
from .settings_wire import field_of, unusable_reason


def refusal(profile: Any) -> tuple[str, str]:
    """``("", "")`` when ``profile`` may be used now, else ``(code, what to tell the user)``: ``endpoint_changed`` (the
    user hasn't confirmed its address here, see ``settings_wire``), ``no_service`` (no provider or no address yet: Oscar
    never fills one in), ``key_unreadable`` or ``data_consent`` (the user hasn't allowed Oscar to send data to its service,
    see ``data_consent``; last, so that the question comes only for a profile that could be used)."""
    name = field_of(profile, "name") or "Profile"
    provider = field_of(profile, "provider") or ""
    if profile is not None and not provider:
        return "no_service", f"The profile “{name}” has no AI provider yet. Choose one in Oscar's settings (⚙ → AI model)."
    if provider == "openai_compat" and not (field_of(profile, "base_url") or "").strip():
        return "no_service", (f"The profile “{name}” has no base URL. Enter its server's address in Oscar's settings "
                              "(⚙ → AI model).")
    reason = unusable_reason(profile)
    if reason:
        return "endpoint_changed", reason
    if provider_keys.unreadable(profile):
        return "key_unreadable", (f"The API key of the profile “{name}” could not be read from the system keychain. Unlock "
                                  "the keychain and try again, or enter the key again in Oscar's settings (⚙ → AI model).")
    service = data_consent.service_for(profile)
    if not data_consent.allowed(service):
        return "data_consent", data_consent.refusal_text(service)
    return "", ""
