"""Helpers for writing documents the way the Node server's Mongoose did.

Node and this server shared the database through the move (step 4), so a
document either one wrote had to look the same to the other, and the
documents Node wrote are still most of it: the same field names, ObjectIds
where Mongoose kept ObjectIds, `createdAt` and `updatedAt` on every write
(Mongoose's timestamps), and `__v: 0` on a new document (Mongoose's
version key).
"""

import logging
import math
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, TypeGuard, cast

from bson import ObjectId
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import OperationFailure

log = logging.getLogger(__name__)


def now() -> datetime:
    """The current time as the database keeps it: UTC, to the millisecond."""
    moment = datetime.now(UTC)
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def js_time(moment: datetime) -> str:
    """A date as Node writes one in JSON: UTC, milliseconds, Z
    ("2026-12-21T14:04:03.348Z")."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def js_json(value: object) -> object:
    """A stored value as Node sends it in JSON (Mongoose's toJSON, then
    JSON.stringify): ObjectIds as their hex, dates as js_time, all the way
    down."""
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return js_time(value)
    if isinstance(value, dict):
        return {str(key): js_json(inner) for key, inner in cast(dict[object, object], value).items()}
    if isinstance(value, list):
        return [js_json(inner) for inner in cast(list[object], value)]
    return value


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


def js_single_spaced(text: str) -> str:
    """`text.trim().replace(/\\s+/g, " ")`: trimmed, and every run of
    JavaScript's whitespace (the set js_trim uses) made one space."""
    return _JS_WHITESPACE_RUN.sub(" ", js_trim(text))


_JS_WHITESPACE_RUN = re.compile(f"[{re.escape(_JS_WHITESPACE)}]+")


def js_length(text: str) -> int:
    """A string's length as JavaScript counts it: in UTF-16 units, so an emoji is 2."""
    return len(text.encode("utf-16-le")) // 2


def js_slice(text: str, end: int) -> str:
    """`text.slice(0, end)`: the first `end` UTF-16 units, as JavaScript counts
    them. A pair cut in two leaves half of it, as in JavaScript."""
    return text.encode("utf-16-le", "surrogatepass")[: 2 * end].decode("utf-16-le", "surrogatepass")


def js_finite(value: object) -> TypeGuard[float]:
    """Number.isFinite(value): a number (not true or false), and not NaN or
    infinite. A whole number too big for a double is Infinity to JSON.parse."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def js_integer(value: object) -> TypeGuard[float]:
    """Number.isInteger(value): a number with nothing after the point, so 3.0 is one."""
    return js_finite(value) and (isinstance(value, int) or float(value).is_integer())


def js_round(value: float) -> int:
    """Math.round: halves go up, so -2.5 is -2 (Python's round makes it -2 and 2.5 2)."""
    return math.floor(value + 0.5)


def js_string(value: object) -> str:
    """`value` as a JavaScript template literal writes it ("${value}"), for
    Node's error messages: a missing field is "undefined", a list is its
    items joined with commas, an object "[object Object]"."""
    if value is MISSING:
        return "undefined"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return js_number(value)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        items = cast(list[object], value)
        return ",".join("" if item is None else js_string(item) for item in items)
    return "[object Object]"


def js_number(value: float) -> str:
    """A number as JavaScript writes one: 1 not 1.0, 1e+21 not 1e21."""
    if value != value:  # NaN
        return "NaN"
    if value in (float("inf"), float("-inf")):
        return "Infinity" if value > 0 else "-Infinity"
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    text = repr(value)
    if "e" in text:
        mantissa, exponent = text.split("e")
        sign = "-" if exponent.startswith("-") else "+"
        return f"{mantissa}e{sign}{exponent.lstrip('+-').lstrip('0') or '0'}"
    return text


def js_truthy(value: object) -> bool:
    """JavaScript's Boolean(value): an empty list or object is true, 0 and "" are false."""
    if value is MISSING or value is None or value is False:
        return False
    if isinstance(value, int | float) and not isinstance(value, bool):
        return value != 0 and value == value
    if isinstance(value, str):
        return value != ""
    return True


def js_date(value: object) -> datetime | None:
    """`new Date(value)`, for a time a client sent: an ISO 8601 or RFC 2822
    string, or milliseconds since 1970; or a datetime of the server's own, as
    `new Date(date)` takes a Date. None where JavaScript gets an Invalid Date
    (MISSING is undefined); null is 1970, as `new Date(null)` is 0. To the
    millisecond, as JavaScript keeps it."""
    moment: datetime | None = None
    if value is None or isinstance(value, bool):
        value = int(value or 0)  # new Date(true) is 1 ms after 1970, as in Node
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    elif isinstance(value, int | float):
        if value == value and abs(value) <= 8.64e15:
            try:
                moment = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(value))
            except OverflowError:
                return None
    elif isinstance(value, str):
        moment = _parse_js_date(value.strip())
    if moment is None:
        return None
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def _parse_js_date(text: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except TypeError, ValueError, IndexError:
            return None
    # Without a zone, the server's: UTC, in the container Node runs in.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def js_parse_int(text: str | None) -> int | None:
    """Number.parseInt(text, 10): the leading whole number, so "10abc" is 10;
    None where JavaScript gets NaN."""
    if text is None:
        return None
    found = _LEADING_INT.match(text.strip(_JS_WHITESPACE))
    return int(found.group()) if found else None


_LEADING_INT = re.compile(r"[+-]?[0-9]+")


class _Missing:
    """A field the client left out, which JavaScript reads as undefined."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Any = _Missing()


DUPLICATE_KEY = 11000
"""MongoDB's error code when a unique index refuses a write."""

INDEX_CONFLICTS = (85, 86)
"""IndexOptionsConflict and IndexKeySpecsConflict."""


async def ensure_index(
    collection: AsyncCollection[dict[str, Any]], keys: list[tuple[str, int]], *, name: str, **options: Any
) -> None:
    """Makes an index Node's Mongoose makes, with its name and options, so
    making it again changes nothing, and it stays once Node is gone. Pass only
    the options Node's index has (unique=False would be one it hasn't). One
    that exists with other options is left as it is, with a warning."""
    try:
        await collection.create_index(keys, name=name, background=True, **options)
    except OperationFailure as error:
        if error.code not in INDEX_CONFLICTS:
            raise
        log.warning("%s: index %s exists with other options; left as it is", collection.name, name)
