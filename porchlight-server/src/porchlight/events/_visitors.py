"""Who was at the door, by name, when the doorbell recognised them: Node's
visitorNames (services/faces.js).

The doorbell sends ids (meta.faces[].person), never names: looked up as a
row is shown, so a person renamed or deleted since reads that way. Read
straight from `people`, which Doorbells owns (the faces) and Node writes;
Doorbells will depend on Events (deleting a doorbell deletes its events),
so Events can't depend on Doorbells for this.
"""

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, cast

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.shared.resources import Document

log = logging.getLogger(__name__)

PERSON_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
FACES_READ = 4
"""How many of an alert's faces are looked at, as in Node."""


def named_in(event: Mapping[str, Any]) -> list[str]:
    """The person ids an alert says it saw, in its order."""
    meta = event.get("meta")
    faces = cast(dict[str, object], meta).get("faces") if isinstance(meta, dict) else None
    if not isinstance(faces, list):
        return []
    ids: list[str] = []
    for face in cast(list[object], faces)[:FACES_READ]:
        person = cast(dict[str, object], face).get("person") if isinstance(face, dict) else None
        if isinstance(person, str) and PERSON_ID.fullmatch(person):
            ids.append(person)
    return ids


async def visitor_names(
    db: AsyncDatabase[Document], device: ObjectId, events: Sequence[Mapping[str, Any]]
) -> list[str | None]:
    """Each event's visitor: the first person it names that this doorbell
    still knows, or None. One query for any number of events."""
    wanted = sorted({person for event in events for person in named_in(event)})
    if not wanted:
        return [None for _ in events]
    found = db["people"].find({"device": device, "personId": {"$in": wanted}}, {"personId": 1, "name": 1})
    names = {person["personId"]: person.get("name") async for person in found}
    return [next((names[person] for person in named_in(event) if person in names), None) for event in events]


async def visitor_name(db: AsyncDatabase[Document], device: ObjectId, event: Mapping[str, Any]) -> str | None:
    """One event's visitor. A name is a nicety: a failed lookup is no name,
    never a failed alert."""
    try:
        return (await visitor_names(db, device, [event]))[0]
    except Exception as error:  # logged; the alert goes out without a name, as in Node
        log.warning("Could not name the visitor at %s: %s", device, error)
        return None
