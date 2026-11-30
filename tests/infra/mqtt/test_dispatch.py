import asyncio
import logging

import pytest

from vigisift.infra.mqtt import client
from vigisift.infra.mqtt.client import MAX_PAYLOAD_BYTES, Subscription, decode, dispatch


async def test_a_failing_handler_is_logged_not_swallowed(caplog: pytest.LogCaptureFixture) -> None:
    async def broken(_topic: str, _payload: str) -> None:
        raise RuntimeError("db down")

    subscription = Subscription("frigate/+/reviews", broken, None, asyncio.get_running_loop())

    with caplog.at_level(logging.ERROR):
        dispatch([subscription], "frigate/demo/reviews", "{}")
        await asyncio.sleep(0.1)
    subscription.close()

    assert "frigate/demo/reviews" in caplog.text
    assert "db down" in caplog.text


async def test_a_flooded_topic_does_not_hold_up_another() -> None:
    """A device stuck sending telemetry mustn't delay the acks that settle commands."""
    loop = asyncio.get_running_loop()
    acked = asyncio.Event()

    async def slow(_topic: str, _payload: str) -> None:
        await asyncio.sleep(1)

    async def ack(_topic: str, _payload: str) -> None:
        acked.set()

    telemetry = Subscription("device/+/telemetry", slow, None, loop)
    acks = Subscription("device/+/ack", ack, None, loop)
    try:
        for _ in range(50):
            dispatch([telemetry, acks], "device/fan-1/telemetry", "{}")
        dispatch([telemetry, acks], "device/lamp-1/ack", "{}")

        await asyncio.wait_for(acked.wait(), timeout=0.5)
    finally:
        telemetry.close()
        acks.close()


async def test_handlers_of_one_topic_run_at_most_workers_at_once() -> None:
    running = peak = 0

    async def handler(_topic: str, _payload: str) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1

    subscription = Subscription("t", handler, None, asyncio.get_running_loop(), workers=2)
    try:
        for _ in range(20):
            dispatch([subscription], "t", "{}")
        await asyncio.sleep(0)
        await subscription.drain()
    finally:
        subscription.close()

    assert peak == 2


async def test_a_full_queue_drops_new_messages_and_says_so(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "QUEUE_SIZE", 3)
    gate = asyncio.Event()
    handled: list[str] = []

    async def blocked(_topic: str, payload: str) -> None:
        await gate.wait()
        handled.append(payload)

    subscription = Subscription("t", blocked, None, asyncio.get_running_loop(), workers=1)
    try:
        with caplog.at_level(logging.WARNING):
            for n in range(10):
                dispatch([subscription], "t", str(n))
            await asyncio.sleep(0.05)
        gate.set()
        await subscription.drain()
    finally:
        subscription.close()

    # The queue holds three; the rest were dropped, not queued without limit.
    assert handled == ["0", "1", "2"]
    assert "dropped" in caplog.text


def test_oversized_and_non_utf8_payloads_are_dropped(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert decode("t", b"\xff\xfe") is None
        assert decode("t", b"x" * (MAX_PAYLOAD_BYTES + 1)) is None
    assert decode("t", b'{"state": "ON"}') == '{"state": "ON"}'
    assert "\\xff" not in caplog.text, "the payload itself isn't logged"
