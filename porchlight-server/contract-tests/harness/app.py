"""Things the app does in a step or two, which many tests need as a starting point."""

from dataclasses import dataclass
from typing import Any

import httpx

from harness.api import api, expect
from harness.doorbells import Doorbell, mint
from harness.people import Person


def user_id_of(person: Person) -> str:
    """The server's id for this person, as the member list shows it."""
    return expect(api(person).get("/api/auth/me"), 200)["user"]["id"]


def new_doorbell(owner: Person) -> str:
    """A doorbell this person has just added in the app, with no hardware yet. Returns its id."""
    return expect(api(owner).post("/api/devices", json={}), 201)["device"]["_id"]


def new_share_code(owner: Person, doorbell_id: str) -> str:
    """A fresh share code for this doorbell, made by its owner."""
    return expect(api(owner).post(f"/api/devices/{doorbell_id}/share-code"), 200)["device"]["shareCode"]


def join(person: Person, share_code: str) -> httpx.Response:
    """This person joining a doorbell with a share code."""
    return api(person).post("/api/devices/join", json={"shareCode": share_code})


def shared_doorbell(owner: Person, member: Person) -> str:
    """A doorbell shared with this person: made by the owner, joined by the member. Returns its id."""
    doorbell_id = new_doorbell(owner)
    expect(join(member, new_share_code(owner, doorbell_id)), 201)
    return doorbell_id


@dataclass(frozen=True)
class Claimed:
    """A doorbell in someone's app with real hardware behind it."""

    hardware: Doorbell
    """The unit, which sends alerts and clips with its credential."""

    id: str
    """The app's id for it, in /api/devices/{id}/..."""


def claimed_doorbell(owner: Person, *members: Person) -> Claimed:
    """Fresh hardware, claimed by this owner with the code on the unit, and shared with these members."""
    hardware = mint()
    claimed = api(owner).post("/api/devices/claim", json={"claimCode": hardware.claim_code})
    doorbell_id = expect(claimed, 201)["device"]["_id"]
    for member in members:
        expect(join(member, new_share_code(owner, doorbell_id)), 201)
    return Claimed(hardware, doorbell_id)


def activity(person: Person, doorbell_id: str, **params: Any) -> dict[str, Any]:
    """A page of the doorbell's Activity list, as this person sees it."""
    return expect(api(person).get(f"/api/devices/{doorbell_id}/events", params=params), 200)


def event_ids(page: dict[str, Any]) -> list[str]:
    return [event["eventId"] for event in page["events"]]


def new_event_count(person: Person, doorbell_id: str) -> int:
    """The badge on this doorbell in the person's list: alerts that arrived since they last looked."""
    doorbells = expect(api(person).get("/api/devices"), 200)["devices"]
    return next(d for d in doorbells if d["_id"] == doorbell_id)["newEventCount"]
