"""The helpers that read a client's values as Node's JavaScript reads them
(shared/database.py), and Mongoose's trimming of empty objects. Each
expected value is what Node 24 gives for the same input."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from porchlight.events._events import as_json
from porchlight.shared.database import (
    MISSING,
    js_date,
    js_length,
    js_number,
    js_parse_int,
    js_string,
    js_time,
    js_truthy,
)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-25T09:00:00.123Z", datetime(2026, 12, 25, 9, 0, 0, 123000, tzinfo=UTC)),
        ("2026-12-25T11:00:00+02:00", datetime(2026, 12, 25, 9, tzinfo=UTC)),
        # No zone: the server's, which is UTC where Node runs.
        ("2026-12-25T09:00:00", datetime(2026, 12, 25, 9, tzinfo=UTC)),
        ("Fri, 25 Dec 2026 09:00:00 GMT", datetime(2026, 12, 25, 9, tzinfo=UTC)),
        (1766656800000, datetime(2025, 12, 25, 10, tzinfo=UTC)),
        (1766656800000.9, datetime(2025, 12, 25, 10, tzinfo=UTC)),
        (None, EPOCH),  # new Date(null) is 0
        (True, EPOCH + timedelta(milliseconds=1)),
        (False, EPOCH),
        (
            datetime(2026, 12, 25, 9, 0, 0, 123456, tzinfo=UTC),
            datetime(2026, 12, 25, 9, 0, 0, 123000, tzinfo=UTC),
        ),
        (datetime(2026, 12, 25, 9), datetime(2026, 12, 25, 9, tzinfo=UTC)),
    ],
)
def test_a_time_is_read_as_new_date_reads_it_to_the_millisecond(value: object, expected: datetime) -> None:
    assert js_date(value) == expected


@pytest.mark.parametrize("value", [MISSING, "", "soon", "2026-13-45", [], {}, float("nan"), 8.64e15 + 1])
def test_what_javascript_makes_an_invalid_date_is_none(value: object) -> None:
    assert js_date(value) is None


def test_a_time_with_a_zone_is_kept_as_the_same_moment() -> None:
    plus_two = datetime(2026, 12, 25, 11, tzinfo=timezone(timedelta(hours=2)))

    assert js_date(plus_two) == datetime(2026, 12, 25, 9, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("50", 50),
        ("10abc", 10),
        ("  7", 7),
        ("-3", -3),
        ("+4", 4),
        ("1.9", 1),
        ("abc", None),
        ("", None),
        (None, None),
    ],
)
def test_a_number_in_a_query_is_read_as_parseint_reads_it(text: str | None, expected: int | None) -> None:
    assert js_parse_int(text) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (MISSING, "undefined"),
        (None, "null"),
        (True, "true"),
        (5, "5"),
        (5.0, "5"),
        (1.5, "1.5"),
        ("ring", "ring"),
        (["ring", "motion"], "ring,motion"),
        ({"a": 1}, "[object Object]"),
    ],
)
def test_a_value_in_a_message_reads_as_a_template_literal_writes_it(value: object, expected: str) -> None:
    assert js_string(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, False), (1, True), ("", False), ("no", True), (None, False), ([], True), ({}, True)],
)
def test_truthiness_is_javascripts(value: object, expected: bool) -> None:
    assert js_truthy(value) is expected


def test_a_length_counts_as_javascript_counts() -> None:
    """UTF-16 code units: an emoji is two."""
    assert (js_length("abc"), js_length("🔔"), js_length("é")) == (3, 2, 1)


def test_a_number_is_written_as_javascript_writes_it() -> None:
    assert [js_number(value) for value in (5.0, 1.5, 1e21, 1e-7, float("nan"), float("-inf"))] == [
        "5", "1.5", "1e+21", "1e-7", "NaN", "-Infinity"
    ]  # fmt: skip


def test_a_time_is_written_as_tojson_writes_it() -> None:
    assert js_time(datetime(2026, 12, 25, 9, 0, 0, 123456, tzinfo=UTC)) == "2026-12-25T09:00:00.123Z"


# Mongoose's toJSON

MINIMIZED: list[tuple[object, object]] = [
    ({}, None),
    ({"a": {}}, None),
    ({"a": {"b": {}}}, None),
    ({"a": []}, {"a": []}),
    ({"a": [{}]}, {"a": [{}]}),
    ({"a": [{"b": {}}]}, {"a": [{}]}),
    ({"a": [[{}]]}, {"a": [[{}]]}),
    ({"a": None}, {"a": None}),
    ({"a": 1, "b": {}}, {"a": 1}),
    ({"faces": [{"person": "x", "box": {}}]}, {"faces": [{"person": "x"}]}),
]
"""Meta as stored, and as Mongoose 8.24.4's toJSON gives it on Node's Event
model (None: left out)."""


@pytest.mark.parametrize(("meta", "shown"), MINIMIZED)
def test_an_event_leaves_out_empty_objects_as_mongoose_minimize_does(meta: object, shown: object) -> None:
    """Observed with Mongoose 8.24.4's toJSON on Node's Event model."""
    event = as_json({"eventId": "e", "kindRank": 0, "receivedAt": EPOCH, "meta": meta})

    assert event.get("meta") == shown
    assert ("meta" in event) is (shown is not None)
