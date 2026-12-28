"""The doorbells' link, this server's side of it (Node's src/devicelink),
since module 8 (2026-12-28):

- the inbox (_inbox.py): everything the doorbells say through IoT Core, read
  from SQS by the worker and handed to the module each kind belongs to
  (Doorbells, Events, Updates, Live view);
- the doorbell's certificate for IoT Core (_certificate_route.py), the
  api's: issued by Doorbells, its live video then made by Live view.

Above the modules, beside the removals package: what it reaches is in
several of them, which can't all import each other. Telling a doorbell
something is shared/doorbell_link.py, which every module uses.

Other packages use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

from porchlight.devicelink._certificate_route import router
from porchlight.devicelink._inbox import Inbox, Message, Outcome, Queue, sqs_queue
from porchlight.shared.resources import Resources


def inbox(r: Resources, queue: Queue | None = None) -> Inbox | None:
    """The reader for this worker; None without DEVICE_INBOX_URL. `queue`
    stands in for SQS, for tests."""
    found = queue or sqs_queue(r)
    return Inbox(r, found) if found is not None else None


__all__ = ["Inbox", "Message", "Outcome", "Queue", "inbox", "router"]
