"""What a doorbell's settings may be: Node's invalidField, with its words.

The time zone is the one that needs care. Node takes whatever its
Intl.DateTimeFormat takes and stores it as sent, and Node's nightly update
reads it back the same way, so this must never take one Node can't use. It
takes the tz database's names (the tzdata package, so the server's slim image
has them too), in any case, as Node does, and UTC offsets of the shapes Node
takes (+01:00, +0100, -05). Node also knows a few old names the tz database
has dropped (SystemV/AST4, US/Pacific-New); those are refused here, which
only matters to someone typing them by hand: the app sends the browser's own
canonical name.
"""

import re
from functools import cache
from importlib import resources

from porchlight.shared.database import js_length, js_trim

MAX_TEXT = 40
"""A name or a location, after the spaces around are trimmed."""

MAX_TIME_ZONE = 64

EDITABLE = ("name", "location", "autoUpdate", "timeZone")
"""What PATCH /api/devices/{id} changes; anything else sent is ignored."""

OWNER_ONLY = ("name", "location", "autoUpdate")
"""What only the owner may change. The time zone is anyone's on the doorbell."""

TRIMMED = ("name", "location")
"""Stored without the spaces around (the model's trim)."""

NEEDS_NAME = "A doorbell needs a name"
UNKNOWN_TIME_ZONE = "Unknown time zone"

_MINUS = chr(0x2212)
"""Node takes the minus sign as well as the hyphen in front of an offset."""

_OFFSET = re.compile(f"[+\\-{_MINUS}](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?")

_NOT_ZONES = frozenset({"factory"})
"""In the tz database, refused by Node."""


@cache
def _zones() -> frozenset[str]:
    names = resources.files("tzdata").joinpath("zones").read_text(encoding="utf-8").splitlines()
    return frozenset(name.lower() for name in names if name) - _NOT_ZONES


def is_time_zone(value: object) -> bool:
    if not isinstance(value, str) or js_length(value) > MAX_TIME_ZONE:
        return False
    if _OFFSET.fullmatch(value):
        return True
    return value.isascii() and value.lower() in _zones()


def invalid(field: str, value: object) -> str | None:
    """What's wrong with this value for this setting, in Node's words, or None."""
    if field == "autoUpdate":
        return None if isinstance(value, bool) else "autoUpdate must be true or false"
    if field == "timeZone":
        return None if is_time_zone(value) else UNKNOWN_TIME_ZONE
    if not isinstance(value, str):
        return f"{field} must be text"
    if js_length(js_trim(value)) > MAX_TEXT:
        return f"{field} must be at most {MAX_TEXT} characters"
    if field == "name" and not js_trim(value):
        return NEEDS_NAME
    return None
