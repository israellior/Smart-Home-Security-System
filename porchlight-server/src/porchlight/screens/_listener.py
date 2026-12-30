"""This copy's ear on Redis: the news channel and the orders channel, each
message handed to the Hub, where this copy's screens hear it (Node's
signaling/news.js, which does the same for Node's screens until it stops).

Sharded pub/sub (SSUBSCRIBE), which ElastiCache Serverless runs inside and
which spreads across a cluster's shards as it grows. The client reconnects
and subscribes again by itself; if listening fails outright, it starts over
a second later (Background.keep). Best-effort, like every push
on the socket: a message published while this copy isn't listening is lost,
and its screens have what they missed when they next load or reconnect.
"""

import asyncio
import logging

from redis.asyncio.cluster import RedisCluster

from porchlight.shared.redis import NEWS_CHANNEL, ORDERS_CHANNEL, Hub, read_news, read_order

log = logging.getLogger(__name__)

WAIT_SECONDS = 1.0
"""How long one read waits for a message before reading again."""


async def listen(redis: RedisCluster, hub: Hub) -> None:
    """Until cancelled. Returns (to be started again) when listening fails."""
    pubsub = redis.pubsub()
    try:
        await pubsub.ssubscribe(NEWS_CHANNEL, ORDERS_CHANNEL)
        log.info("Listening for live news and orders on Redis (%s, %s)", NEWS_CHANNEL, ORDERS_CHANNEL)
        while True:
            message = await pubsub.get_sharded_message(ignore_subscribe_messages=True, timeout=WAIT_SECONDS)
            if message is None:
                continue
            channel, data = _text(message.get("channel")), message.get("data")
            if not isinstance(data, bytes | str):
                continue
            if channel == NEWS_CHANNEL:
                news = read_news(data)
                if news is not None:
                    await hub.news(*news)
            elif channel == ORDERS_CHANNEL:
                order = read_order(data)
                if order is not None:
                    log.info("Order: %s", order)
                    await hub.order(order)
    except asyncio.CancelledError:
        raise
    except Exception as error:  # Redis's: listening starts again (Background.keep)
        log.warning("Redis (live news): %s %s; listening again", type(error).__name__, error)
    finally:
        try:
            await pubsub.aclose()
        except Exception as error:  # going anyway
            log.debug("Closing the subscription: %s", error)


def _text(value: object) -> str | None:
    if isinstance(value, bytes):
        return value.decode()
    return value if isinstance(value, str) else None
