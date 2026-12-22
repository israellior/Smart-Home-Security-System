"""Helpers for writing documents the way the Node server's Mongoose does.

Until step 4 ends, both servers read and write the same database, so a
document either one writes must look the same to the other: the same
field names, ObjectIds where Mongoose keeps ObjectIds, `createdAt` and
`updatedAt` on every write (Mongoose's timestamps), and `__v: 0` on a new
document (Mongoose's version key).
"""

from datetime import UTC, datetime


def now() -> datetime:
    """The current time as the database keeps it: UTC, to the millisecond."""
    moment = datetime.now(UTC)
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def js_time(moment: datetime) -> str:
    """A date as Node writes one in JSON: UTC, milliseconds, Z
    ("2026-12-21T14:04:03.348Z")."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def js_trim(text: str) -> str:
    """JavaScript's String.prototype.trim: its whitespace and line ends,
    which aren't quite Python's (it trims U+FEFF; Python trims U+001C-001F)."""
    return text.strip(_JS_WHITESPACE)


_JS_WHITESPACE = "".join(
    chr(code)
    for code in (
        *(0x09, 0x0A, 0x0B, 0x0C, 0x0D),  # tab, the line ends, vertical tab, form feed
        *(0x20, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x202F, 0x205F, 0x3000),  # Unicode's spaces (Zs)
        *(0x2028, 0x2029),  # the line and paragraph separators
        0xFEFF,  # the byte order mark
    )
)


DUPLICATE_KEY = 11000
"""MongoDB's error code when a unique index refuses a write."""
