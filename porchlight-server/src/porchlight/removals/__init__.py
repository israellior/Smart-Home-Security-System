"""Removals: what ends for good, across the modules. Deleting a doorbell,
deleting an account, and signing out everywhere (moved from Node in module
7, 2026-12-28).

Each reaches into several modules: a doorbell's purge into Events (its
clips and events), Doorbells (its people, memberships and itself, its IoT
identity) and Live view (its KVS channel); an account's deletion also into
Accounts and Notifications. Those can't import each other in a circle
(Events imports Doorbells, Doorbells imports Accounts), so this package
sits above them: a Mediator (GoF). It knows the order Node's purgeDevice
goes in; each module only forgets its own part (`forget_*`). Removing one
person from one doorbell needs only Doorbells, so it's there.

What only the holder of the browsers' sockets and the live calls can do is
asked of it with an order (shared/redis.py): Node, until Live view moves.
"""

from porchlight.removals._routes import router

__all__ = ["router"]
