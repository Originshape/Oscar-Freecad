# SPDX-License-Identifier: Apache-2.0
"""The one gate in front of every request to an AI service: chat, Test connection, the model list, the metadata probe, the
website's test. ``refusal(profile)`` says why a profile can't be used now.

PURE PYTHON: no FreeCAD, no Qt.
"""

from typing import Any

from . import provider_keys
from .settings_wire import field_of, unusable_reason


def refusal(profile: Any) -> tuple[str, str]:
    """``("", "")`` when ``profile`` may be used now, else ``(code, what to tell the user)``: ``endpoint_changed`` (the
    user hasn't confirmed its address here, see ``settings_wire``) or ``key_unreadable``."""
    reason = unusable_reason(profile)
    if reason:
        return "endpoint_changed", reason
    if provider_keys.unreadable(profile):
        return "key_unreadable", (f"The API key of the profile “{field_of(profile, 'name') or 'Profile'}” could not be read "
                                  "from the system keychain. Unlock the keychain and try again, or enter the key again in "
                                  "Oscar's settings (⚙ → AI model).")
    return "", ""
