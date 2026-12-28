"""A doorbell's live call as it reports it (module 8): `live` once it is up,
`down` when it dropped and is trying again, `ended` when it is over. The
viewer sessions it moves are Node's until Live view moves (module 9), so
this hands it over: Node's handleCallStatus, checked as it checks it.
"""

from collections.abc import Mapping
from typing import Any

from bson import ObjectId

from porchlight.shared.database import js_length
from porchlight.shared.redis import CallStatus
from porchlight.shared.resources import Resources

CALL_STATES = ("live", "down", "ended")
MAX_SESSION = 64
"""A session's id, in UTF-16 units as Node counts them; longer is no session."""


async def call_status(r: Resources, doorbell_id: ObjectId, frame: Mapping[str, Any]) -> None:
    """Passes the call's state to Node; a state that isn't one goes nowhere."""
    state = frame.get("state")
    if not isinstance(state, str) or state not in CALL_STATES:
        return
    session = frame.get("session")
    if not isinstance(session, str) or js_length(session) > MAX_SESSION:
        session = None
    await r.orders.give(CallStatus(doorbell=doorbell_id, state=state, session=session))
