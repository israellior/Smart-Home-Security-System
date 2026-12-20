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


DUPLICATE_KEY = 11000
"""MongoDB's error code when a unique index refuses a write."""
