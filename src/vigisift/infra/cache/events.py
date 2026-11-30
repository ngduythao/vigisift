import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Mapping

from redis.asyncio import Redis

from vigisift.domain.events import EventType

Deliver = Callable[[str], object]

log = logging.getLogger(__name__)

# Waits between reconnect attempts: quick for a blip, then no faster than every 30 s.
FIRST_RETRY_SEC = 0.5
MAX_RETRY_SEC = 30.0


class RedisEventBus:
    """WebSocket fanout across instances.

    The in-memory hub only knows connections on ITS OWN instance. With 2 instances
    behind a load balancer, telemetry handled by instance B never reaches a browser
    connected to instance A. Every instance publishes to one Redis channel and
    subscribes to it, then pushes into its own hub.

    Pub/sub is fire-and-forget: events published while an instance is restarting, or while
    Valkey is unreachable, are lost. That's acceptable for a realtime UI because the console
    reloads over REST: after the listener reconnects it tells the local browsers to (`resync`).
    """

    def __init__(self, redis: Redis, deliver: Deliver, channel: str) -> None:
        self._redis = redis
        self._deliver = deliver
        self._channel = channel
        self._ready = asyncio.Event()
        self._subscribed = False
        self._retry_sec = FIRST_RETRY_SEC

    async def publish(self, event: Mapping[str, object]) -> None:
        """Best effort: the change behind the event is already committed, and a console that
        missed it reloads on `resync`. A Valkey outage must not turn a saved verdict into a 500.
        """
        try:
            await self._redis.publish(self._channel, json.dumps(event, ensure_ascii=False))
        except Exception as error:
            log.warning("couldn't publish a %s event: %r", event.get("type"), error)

    def is_connected(self) -> bool:
        return self._subscribed

    async def wait_ready(self, timeout: float = 10) -> None:
        """Wait for the first subscription; raise if Valkey can't be reached in time."""
        try:
            async with asyncio.timeout(timeout):
                await self._ready.wait()
        except TimeoutError:
            raise RuntimeError(f"can't subscribe to Valkey within {timeout:g} s") from None

    async def run(self) -> None:
        """Listen for good, reconnecting after any failure (redis-py doesn't by itself)."""
        while True:
            try:
                await self._listen()
            except Exception as error:
                log.warning(
                    "event listener lost Valkey (%s); retrying in %g s", error, self._retry_sec
                )
            self._subscribed = False
            await asyncio.sleep(self._retry_sec)
            self._retry_sec = min(self._retry_sec * 2, MAX_RETRY_SEC)

    async def _listen(self) -> None:
        pubsub = self._redis.pubsub()
        try:
            await pubsub.subscribe(self._channel)
            self._subscribed = True
            self._retry_sec = FIRST_RETRY_SEC
            if self._ready.is_set():
                # Events published while this instance was cut off never arrived.
                log.info("event listener back on Valkey")
                self._deliver(json.dumps({"type": EventType.RESYNC}))
            self._ready.set()
            async for message in pubsub.listen():
                if message.get("type") == "message":
                    self._deliver(str(message["data"]))
        finally:
            with contextlib.suppress(Exception):
                await pubsub.aclose()
