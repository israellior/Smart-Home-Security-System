"""The app's main screen: a person's doorbells with what's new on each,
adding one, claiming new hardware, joining with a share code, a doorbell's
details and settings, the person's own notification settings and how far
they've seen, the share code, and who is on it. Node's deviceController
(module 6, 2026-12-28): its checks in its order, with its words. Removing
someone, which is also how a member leaves, came in module 7: their open
screens are closed by whoever holds them (an order: shared/redis.py).
Deleting a doorbell is the removals package's, since it reaches into Events.

Choices made differently from Node: a body that is JSON but not an object
(null, a number, text) is read as an empty one, where Node answers 500.
Someone removed by their id in capitals has their screens closed too (Node
compares the id as typed, and misses them).
"""

import contextlib
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Annotated, Any, Protocol, cast

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from porchlight.accounts import SignedIn, contacts
from porchlight.doorbells._access import NOT_FOUND, BelongsTo, MemberOf, OwnsIt
from porchlight.doorbells._codes import (
    claim_code,
    claim_hash,
    is_claim_code,
    new_share_code,
    share_code,
    usable_key,
)
from porchlight.doorbells._doorbells import DEFAULTS, NOTIFICATIONS, Doorbells, Memberships, as_read
from porchlight.doorbells._rules import EDITABLE, OWNER_ONLY, TRIMMED, invalid
from porchlight.doorbells._view import for_member, role_of, watermark
from porchlight.shared.database import js_json, js_time, js_trim, js_truthy, now
from porchlight.shared.limits import RateLimits
from porchlight.shared.redis import EndMember
from porchlight.shared.resources import Document, Resources, resources

SHARE_CODE_NEEDED = "A share code is required"
NO_SUCH_CODE = "No doorbell found with that code"
LOOKS_LIKE_A_CLAIM_CODE = (
    'That looks like the claim code on a new doorbell. Use "Set up a new doorbell" instead.'
)
NOBODY_YET = "Nobody has set this doorbell up yet. Claim it with the code on the unit itself."
CLAIMING_OFF = "Claiming is not configured on this server"
NOT_A_CLAIM_CODE = "A claim code is six letters and numbers"
TOO_MANY = "Too many attempts. Try again in a few minutes."
SPENT = "That code has already been used. Ask whoever set the doorbell up to share it with you."
ALREADY_OWNED = "That doorbell is already set up. Ask its owner to share it with you."
SPENT_JUST_NOW = "That code has already been used"
ONLY_OWNER_CHANGES = "Only the doorbell owner can change that"
NO_SHARE_CODE = "Could not allocate a share code, please try again"
MEMBER_NOT_FOUND = "Member not found"
ONLY_OWNER_REMOVES = "Only the doorbell owner can remove other people"
OWNER_CANNOT_LEAVE = "The owner cannot leave a doorbell. Delete it instead."
OWNER_CANNOT_GO = "The owner cannot be removed"

SHARE_CODE_TRIES = 5
"""A new code that happens to be taken is made again, this many times in all."""

PER_PERSON = ("claim:account", 10, timedelta(minutes=10))
"""Wrong claim codes one person may try (name, how many, in how long)."""

PER_CODE = ("claim:code", 5, timedelta(hours=1))
"""Tries at one code, from however many accounts."""


class UnreadCounts(Protocol):
    """Per doorbell, how many alerts came after each person's mark. Events
    counts them (it owns them); api.py hands its counter over. A Strategy
    (GoF), injected, because events imports this module and not the reverse."""

    async def __call__(
        self, db: AsyncDatabase[Document], marks: Sequence[tuple[ObjectId, datetime]]
    ) -> Mapping[ObjectId, int]: ...


def unread_counter(request: Request) -> UnreadCounts:
    """The counter api.py handed this app (use_unread_counts)."""
    return cast(UnreadCounts, request.app.state.unread_counts)


router = APIRouter(prefix="/api/devices")

JsonBody = Annotated[Any, Body()]
TheResources = Annotated[Resources, Depends(resources)]
TheUnreadCounts = Annotated[UnreadCounts, Depends(unread_counter)]


def _fields(body: object) -> dict[str, Any]:
    """What was sent, as Node's controllers see it: an object's fields, and
    nothing for anything else (Node finds no fields in a list either)."""
    return cast(dict[str, Any], body) if isinstance(body, dict) else {}


def _same(stored: object, wanted: object) -> bool:
    """Whether a setting would really change (Mongoose writes only those)."""
    return type(stored) is type(wanted) and stored == wanted


@router.get("")
async def list_doorbells(caller: SignedIn, r: TheResources, unread: TheUnreadCounts) -> dict[str, object]:
    """The person's doorbells in the order they joined them, each with how
    many alerts are new to them."""
    memberships = await Memberships(r.db).of_person(caller.user_id)
    devices = await Doorbells(r.db).documents([m["device"] for m in memberships if "device" in m])
    theirs = [(m, devices[m["device"]]) for m in memberships if m.get("device") in devices]
    counts = await unread(r.db, [(device["_id"], watermark(m)) for m, device in theirs])
    return {
        "devices": [
            {**for_member(device, m), "newEventCount": counts.get(device["_id"], 0)} for m, device in theirs
        ]
    }


@router.post("", status_code=201)
async def add(caller: SignedIn, r: TheResources, body: JsonBody = None) -> dict[str, object]:
    """A doorbell made in the app, with no hardware yet; the person owns it.
    A name or location left out, null or empty is the default."""
    fields = _fields(body)
    name, location = fields.get("name"), fields.get("location")
    for field, value in (("name", name), ("location", location)):
        if value is None or value == "":
            continue
        if error := invalid(field, value):
            raise HTTPException(status_code=400, detail=error)
    device = await Doorbells(r.db).create(
        name=js_trim(name) if isinstance(name, str) and name else cast(str, DEFAULTS["name"]),
        location=js_trim(location) if isinstance(location, str) else "",
    )
    membership = await Memberships(r.db).add(device["_id"], caller.user_id, "owner")
    return {"device": for_member(device, membership)}


@router.post("/join", status_code=201)
async def join(
    caller: SignedIn, r: TheResources, response: Response, body: JsonBody = None
) -> dict[str, object]:
    """Onto a doorbell with its share code, as a member. 200 and
    alreadyMember for someone on it already. A doorbell nobody owns yet
    can't be joined: whoever has the hardware claims it first."""
    typed = _fields(body).get("shareCode")
    code = share_code(typed)
    if not code:
        raise HTTPException(status_code=400, detail=SHARE_CODE_NEEDED)
    doorbells, memberships = Doorbells(r.db), Memberships(r.db)
    device = await doorbells.with_share_code(code)
    if device is None:
        hint = LOOKS_LIKE_A_CLAIM_CODE if is_claim_code(typed) else NO_SUCH_CODE
        raise HTTPException(status_code=404, detail=hint)

    existing = await memberships.get(device["_id"], caller.user_id)
    if existing is not None:
        response.status_code = 200
        return {"device": for_member(device, existing), "alreadyMember": True}
    if not await memberships.has_owner(device["_id"]):
        raise HTTPException(status_code=409, detail=NOBODY_YET)
    try:
        membership = await memberships.add(device["_id"], caller.user_id, "member")
    except DuplicateKeyError:
        # The same person joining twice at once: the other request won.
        won = await memberships.get(device["_id"], caller.user_id)
        if won is None:
            raise
        response.status_code = 200
        return {"device": for_member(device, won), "alreadyMember": True}
    return {"device": for_member(device, membership)}


@router.post("/claim", status_code=201)
async def claim(
    caller: SignedIn, r: TheResources, response: Response, body: JsonBody = None
) -> dict[str, object]:
    """Ownership of new hardware, with the one-time code on the unit.

    Six characters are few enough to guess by script, so tries are counted
    per person and per code, in the database every copy of this server
    shares. Every try counts until one works, which forgives the misses."""
    key = usable_key(
        r.settings.claim_code_pepper.get_secret_value() if r.settings.claim_code_pepper else None
    )
    if key is None:
        raise HTTPException(status_code=503, detail=CLAIMING_OFF)
    code = claim_code(_fields(body).get("claimCode"))
    if not is_claim_code(code):
        raise HTTPException(status_code=400, detail=NOT_A_CLAIM_CODE)
    hashed = claim_hash(key, code)

    limits = RateLimits(r.db)
    person = str(caller.user_id)
    verdicts = [
        await limits.consume(name, who, limit=limit, window=window)
        for (name, limit, window), who in ((PER_PERSON, person), (PER_CODE, hashed))
    ]
    if not all(verdict.allowed for verdict in verdicts):
        wait = max(verdict.retry_after for verdict in verdicts)
        raise HTTPException(
            status_code=429, detail=TOO_MANY, headers={"Retry-After": str(math.ceil(wait.total_seconds()))}
        )

    doorbells, memberships = Doorbells(r.db), Memberships(r.db)
    device = await doorbells.with_claim_hash(hashed)
    if device is None:
        raise HTTPException(status_code=404, detail=NO_SUCH_CODE)
    if js_truthy(device.get("claimedAt")):
        raise HTTPException(status_code=409, detail=SPENT)
    existing = await memberships.get(device["_id"], caller.user_id)
    if existing is not None:
        await limits.forget(PER_PERSON[0], person)
        response.status_code = 200
        return {"device": for_member(device, existing), "alreadyMember": True}
    if await memberships.has_owner(device["_id"]):
        raise HTTPException(status_code=409, detail=ALREADY_OWNED)

    claimed = await doorbells.claim(device["_id"])
    if claimed is None:
        raise HTTPException(status_code=409, detail=SPENT_JUST_NOW)
    try:
        membership = await memberships.add(claimed["_id"], caller.user_id, "owner")
    except Exception:
        # The code must still work for whoever tries again. The add's error
        # is the one to report, whatever the undo does.
        with contextlib.suppress(Exception):
            await doorbells.unclaim(claimed["_id"])
        raise
    await limits.forget(PER_PERSON[0], person)
    await limits.forget(PER_CODE[0], hashed)
    return {"device": for_member(claimed, membership)}


@router.get("/{device}")
async def details(caller: BelongsTo) -> dict[str, object]:
    return {"device": for_member(caller.device, caller.membership)}


@router.patch("/{device}")
async def change_settings(caller: BelongsTo, r: TheResources, body: JsonBody = None) -> dict[str, object]:
    """The name, location and automatic updates (the owner's), and the time
    zone (anyone's on it). All are checked before any is saved; only what
    really changes is written. Anything else sent is ignored."""
    fields = _fields(body)
    if not caller.is_owner and any(field in fields for field in OWNER_ONLY):
        raise HTTPException(status_code=403, detail=ONLY_OWNER_CHANGES)
    for field in EDITABLE:
        if field in fields and (error := invalid(field, fields[field])):
            raise HTTPException(status_code=400, detail=error)
    wanted = {
        field: js_trim(fields[field]) if field in TRIMMED else fields[field]
        for field in EDITABLE
        if field in fields
    }
    current = as_read(caller.device)
    changed = {field: value for field, value in wanted.items() if not _same(current.get(field), value)}
    device = caller.device
    if changed:
        found = await Doorbells(r.db).change(caller.doorbell_id, changed)
        if found is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        device = found
    return {"device": for_member(device, caller.membership)}


@router.patch("/{device}/preferences")
async def change_preferences(caller: BelongsTo, r: TheResources, body: JsonBody = None) -> dict[str, object]:
    """The person's own notification settings on this doorbell, any of the
    three, each taken as JavaScript's Boolean() takes it."""
    fields = _fields(body)
    wanted = {key: js_truthy(fields[key]) for key in NOTIFICATIONS if key in fields}
    changed = {
        key: value
        for key, value in wanted.items()
        if caller.membership.get(key, NOTIFICATIONS[key]) is not value
    }
    membership = caller.membership
    if changed:
        found = await Memberships(r.db).change(membership["_id"], changed)
        if found is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        membership = found
    return {"device": for_member(caller.device, membership)}


@router.post("/{device}/seen")
async def seen(caller: BelongsTo, r: TheResources) -> dict[str, object]:
    """The person has looked at the activity: alerts until now aren't new to them."""
    found = await Memberships(r.db).change(caller.membership["_id"], {"lastSeenAt": now()})
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return {"lastSeenAt": js_time(found["lastSeenAt"])}


@router.post("/{device}/share-code")
async def make_share_code(caller: OwnsIt, r: TheResources) -> dict[str, object]:
    """A new share code, replacing any before it. Made on demand, because a
    code that exists can leak."""
    doorbells = Doorbells(r.db)
    for _ in range(SHARE_CODE_TRIES):
        try:
            found = await doorbells.change(caller.doorbell_id, {"shareCode": new_share_code()})
        except DuplicateKeyError:
            # Only the share code changes here, so only its index can refuse.
            continue
        if found is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        return {"device": for_member(found, caller.membership)}
    raise HTTPException(status_code=503, detail=NO_SHARE_CODE)


@router.delete("/{device}/share-code")
async def drop_share_code(caller: OwnsIt, r: TheResources) -> dict[str, object]:
    """No share code: nobody new can join. Those on it stay."""
    found = await Doorbells(r.db).drop_share_code(caller.doorbell_id)
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return {"device": for_member(found, caller.membership)}


@router.get("/{device}/members")
async def members(caller: BelongsTo, r: TheResources) -> dict[str, object]:
    """Everyone on the doorbell in the order they joined, with their names
    and emails (anyone on it sees them). People whose account is gone aren't
    shown."""
    rows = await Memberships(r.db).of_doorbell(caller.doorbell_id)
    people = await contacts(r.db, [row["user"] for row in rows if "user" in row])
    shown: list[Document] = []
    for row in rows:
        contact = people.get(row["user"]) if "user" in row else None
        if contact is None:
            continue
        shown.append(
            {
                "userId": row["user"],
                "name": contact.name,
                "email": contact.email,
                "role": role_of(row),
                "joinedAt": row.get("createdAt"),
                "isYou": row["user"] == caller.user_id,
            }
        )
    return {"members": js_json(shown)}


@router.delete("/{device}/members/{user_id}", status_code=204)
async def remove_member(user_id: str, caller: MemberOf, r: TheResources) -> Response:
    """The owner removing someone, or anyone leaving. The owner can do
    neither to themselves: nobody would be left to manage or delete it."""
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=404, detail=MEMBER_NOT_FOUND)
    # As typed, as Node compares it: their own id in capitals isn't "me".
    is_self = user_id == str(caller.user_id)
    if not is_self and caller.role != "owner":
        raise HTTPException(status_code=403, detail=ONLY_OWNER_REMOVES)
    memberships = Memberships(r.db)
    target = await memberships.get(caller.doorbell.id, ObjectId(user_id))
    if target is None:
        raise HTTPException(status_code=404, detail=MEMBER_NOT_FOUND)
    if role_of(target) == "owner":
        raise HTTPException(status_code=409, detail=OWNER_CANNOT_LEAVE if is_self else OWNER_CANNOT_GO)
    await memberships.remove(target["_id"])
    # Their live line to this doorbell, and any live view they have open,
    # go with the membership rather than at their next reconnect.
    await r.orders.give(EndMember(doorbell=caller.doorbell.id, user=target["user"]))
    return Response(status_code=204)
