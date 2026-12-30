"""The two turns at a doorbell's live view, shared by every copy (Node's
services/media/talkFloor.js and recordingFloor.js).

**Talking: last press wins.** Holding the button takes the turn from whoever
had it, letting go gives it up. One to five viewers, typically one talking:
a queue would be machinery for something that doesn't happen, and being cut
off mid-sentence is self-regulating among people who know each other. There
is no permission to change on a KVS call (AWS mixes every viewer's audio
into what the doorbell hears), so the turn is the decision: the browser
opens its microphone only while it holds it, and the `talk-floor` news says
so. The turn names one session of the person's (its client ID), since the
same person can watch from two places and only the one pressing should get
the microphone. A minute, renewed by pressing again.

**Recording: first press holds.** Taking it from somebody would cut their
recording short and leave two partial clips of one visit, so the first press
holds it and everyone else is told who has it until they stop. Coordination,
not access control: the recording happens in the holder's own browser. Five
and a half minutes: the browser stops at five on its own, and past that a
holder that never let go has gone.

Each is a value per doorbell, changed under the doorbell's lock (the one its
call uses), with its expiry on the due list for the sweep, which lets it go
and tells the screens.
"""

import json
from dataclasses import asdict, dataclass
from datetime import timedelta

from bson import ObjectId

from porchlight.shared.resources import Resources
from porchlight.shared.state import clock

TALK_LASTS = 60.0
RECORDING_LASTS = 5 * 60 + 30.0
KEPT_AFTER = timedelta(minutes=2)
"""How long Redis keeps a turn past its end, in case no sweep ran to let it go."""


@dataclass(frozen=True)
class TalkTurn:
    user_id: str
    identity: str
    since: float
    until: float


@dataclass(frozen=True)
class RecordingTurn:
    user_id: str
    name: str | None
    since: float
    until: float

    def shown(self) -> dict[str, str | None]:
        return {"userId": self.user_id, "name": self.name}


def talk_name(doorbell: ObjectId | str) -> str:
    return f"talk:{doorbell}"


def recording_name(doorbell: ObjectId | str) -> str:
    return f"record:{doorbell}"


async def _talk(r: Resources, doorbell: ObjectId, now: float) -> TalkTurn | None:
    """The talk turn, if it hasn't run out."""
    held = _read(await r.state.read(talk_name(doorbell)), TalkTurn)
    return held if held is not None and held.until > now else None


async def _recording(r: Resources, doorbell: ObjectId, now: float) -> RecordingTurn | None:
    held = _read(await r.state.read(recording_name(doorbell)), RecordingTurn)
    return held if held is not None and held.until > now else None


def _read[T: (TalkTurn, RecordingTurn)](text: str | None, kind: type[T]) -> T | None:
    if text is None:
        return None
    try:
        return kind(**json.loads(text))
    except ValueError, TypeError:
        return None


async def _save(r: Resources, name: str, turn: TalkTurn | RecordingTurn) -> None:
    await r.state.write(
        name, json.dumps(asdict(turn)), lasting=timedelta(seconds=turn.until - turn.since) + KEPT_AFTER
    )
    await r.state.schedule(name, turn.until)


async def _drop(r: Resources, name: str) -> None:
    await r.state.remove(name)
    await r.state.schedule(name, None)


# Talking.


async def who_is_talking(r: Resources, doorbell: ObjectId) -> str | None:
    held = await _talk(r, doorbell, clock())
    return held.user_id if held is not None else None


async def take_talk(r: Resources, doorbell: ObjectId, user_id: ObjectId, identity: str) -> bool:
    """Takes the turn: whoever held it loses it, and is told so by the same
    news that names the new holder. Whether this session already held it
    (pressing again only makes the turn longer)."""
    user = str(user_id)
    async with r.state.locked(str(doorbell)):
        now = clock()
        held = await _talk(r, doorbell, now)
        again = held is not None and held.identity == identity
        since = held.since if again and held is not None else now
        # Including the same person on another of their screens: that one
        # loses it like anybody else.
        await _save(
            r,
            talk_name(doorbell),
            TalkTurn(user_id=user, identity=identity, since=since, until=now + TALK_LASTS),
        )
    if not again:
        await r.news.tell(doorbell, {"type": "talk-floor", "userId": user})
    return again


async def release_talk(
    r: Resources, doorbell: ObjectId, user_id: ObjectId | str, *, identity: str | None = None
) -> bool:
    """Gives it up. Only the holder can, so a late release from someone who
    was cut off can't silence whoever took it from them; and with `identity`
    only that session of theirs (the late release from a phone mustn't
    silence the same person, who has since pressed Talk on their laptop).
    Whether it was let go."""
    async with r.state.locked(str(doorbell)):
        held = await _talk(r, doorbell, clock())
        if (
            held is None
            or held.user_id != str(user_id)
            or (identity is not None and held.identity != identity)
        ):
            return False
        await _drop(r, talk_name(doorbell))
    await r.news.tell(doorbell, {"type": "talk-floor", "userId": None})
    return True


async def release_whoever_talks(r: Resources, doorbell: ObjectId) -> None:
    """The doorbell went: there is nobody left to talk to (Node's
    releaseWhoeverHolds). Without it, the microphone stayed held through the
    doorbell's whole reconnect."""
    async with r.state.locked(str(doorbell)):
        held = await _talk(r, doorbell, clock())
        if held is None:
            return
        await _drop(r, talk_name(doorbell))
    await r.news.tell(doorbell, {"type": "talk-floor", "userId": None})


async def talk_due(r: Resources, doorbell: ObjectId) -> None:
    """For the sweep: a turn that ran out goes, and the screens are told."""
    name = talk_name(doorbell)
    async with r.state.locked(str(doorbell)):
        now = clock()
        held = _read(await r.state.read(name), TalkTurn)
        if held is not None and held.until > now:
            await r.state.schedule(name, held.until)
            return
        await _drop(r, name)
    if held is not None:
        await r.news.tell(doorbell, {"type": "talk-floor", "userId": None})


# Recording.


async def who_is_recording(r: Resources, doorbell: ObjectId) -> dict[str, str | None] | None:
    """{userId, name} of whoever is recording, or None."""
    held = await _recording(r, doorbell, clock())
    return held.shown() if held is not None else None


async def take_recording(
    r: Resources, doorbell: ObjectId, user_id: ObjectId, name: str | None
) -> tuple[bool, dict[str, str | None]]:
    """Takes the turn if it is free: whether it was taken, and who holds it
    after (the caller, when taken). Asking again while holding it is a yes,
    so a retried request whose answer was lost doesn't lock out its sender."""
    user = str(user_id)
    async with r.state.locked(str(doorbell)):
        now = clock()
        held = await _recording(r, doorbell, now)
        if held is not None and held.user_id != user:
            return False, held.shown()
        turn = RecordingTurn(user_id=user, name=name, since=now, until=now + RECORDING_LASTS)
        await _save(r, recording_name(doorbell), turn)
    if held is None:
        await r.news.tell(doorbell, {"type": "record-floor", "recorder": turn.shown()})
    return True, turn.shown()


async def release_recording(r: Resources, doorbell: ObjectId, user_id: ObjectId | str) -> bool:
    """Only the holder can let go, so a late release can't free someone else's."""
    async with r.state.locked(str(doorbell)):
        held = await _recording(r, doorbell, clock())
        if held is None or held.user_id != str(user_id):
            return False
        await _drop(r, recording_name(doorbell))
    await r.news.tell(doorbell, {"type": "record-floor", "recorder": None})
    return True


async def recording_due(r: Resources, doorbell: ObjectId) -> None:
    """For the sweep, as talk_due."""
    name = recording_name(doorbell)
    async with r.state.locked(str(doorbell)):
        now = clock()
        held = _read(await r.state.read(name), RecordingTurn)
        if held is not None and held.until > now:
            await r.state.schedule(name, held.until)
            return
        await _drop(r, name)
    if held is not None:
        await r.news.tell(doorbell, {"type": "record-floor", "recorder": None})
