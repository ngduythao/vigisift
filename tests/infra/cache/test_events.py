import asyncio
import json
import uuid

import pytest
from redis.asyncio import Redis

from tests.conftest import REDIS_URL
from vigisift.features.telemetry.hub import TelemetryHub
from vigisift.infra.cache import events as events_module
from vigisift.infra.cache.events import RedisEventBus


async def test_one_publish_reaches_every_instance(redis: Redis) -> None:
    hubs = [TelemetryHub(), TelemetryHub()]
    buses = [RedisEventBus(redis, hub.publish, "vigisift:test-fanout") for hub in hubs]
    listeners = [asyncio.create_task(bus.run()) for bus in buses]
    for bus in buses:
        await bus.wait_ready()

    with hubs[0].subscribe() as first, hubs[1].subscribe() as second:
        await buses[1].publish({"text": "hello"})
        received = await asyncio.wait_for(asyncio.gather(first.get(), second.get()), timeout=2)
    for task in listeners:
        task.cancel()

    assert [json.loads(m) for m in received] == [{"text": "hello"}] * 2


async def test_the_listener_comes_back_after_losing_valkey_and_asks_for_a_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(events_module, "FIRST_RETRY_SEC", 0.05)
    # Named, so the test kills only this bus's connection, not other clients of the dev Valkey.
    name = f"test-bus-{uuid.uuid4().hex[:6]}"
    redis = Redis.from_url(REDIS_URL, decode_responses=True, client_name=name)
    hub = TelemetryHub()
    bus = RedisEventBus(redis, hub.publish, f"vigisift:{name}")
    listener = asyncio.create_task(bus.run())
    try:
        await bus.wait_ready()
        with hub.subscribe() as received:
            [own] = [
                c for c in await redis.client_list() if c["name"] == name and "P" in c["flags"]
            ]
            await redis.client_kill_filter(_id=own["id"])

            resync = json.loads(await asyncio.wait_for(received.get(), timeout=3))
            await bus.publish({"text": "after"})
            after = json.loads(await asyncio.wait_for(received.get(), timeout=3))
            assert bus.is_connected()
    finally:
        listener.cancel()
        await redis.aclose()

    assert resync == {"type": "resync"}
    assert after == {"text": "after"}


async def test_startup_fails_clearly_when_valkey_is_unreachable() -> None:
    unreachable = Redis.from_url("redis://127.0.0.1:1/0")
    bus = RedisEventBus(unreachable, lambda _m: None, "vigisift:test-down")
    listener = asyncio.create_task(bus.run())
    try:
        with pytest.raises(RuntimeError, match="Valkey"):
            await bus.wait_ready(timeout=0.5)
    finally:
        listener.cancel()
        await unreachable.aclose()


async def test_publishing_while_valkey_is_down_does_not_raise() -> None:
    """The change behind an event is already committed; a 500 would misreport it."""
    unreachable = Redis.from_url("redis://127.0.0.1:1/0")
    try:
        await RedisEventBus(unreachable, lambda _m: None, "c").publish({"type": "x"})
    finally:
        await unreachable.aclose()
