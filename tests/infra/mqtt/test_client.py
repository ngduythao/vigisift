"""PahoMqttClient against the dev broker (docker compose up mosquitto)."""

import asyncio
import uuid

import paho.mqtt.client as paho
from paho.mqtt.enums import CallbackAPIVersion

from vigisift.infra.mqtt.client import PahoMqttClient

HOST, PORT = "127.0.0.1", 1883


def _publish(topic: str, *payloads: bytes) -> None:
    sender = paho.Client(CallbackAPIVersion.VERSION2, client_id=f"test-{uuid.uuid4().hex[:8]}")
    sender.username_pw_set("vigisift", "vigisift")
    sender.connect(HOST, PORT)
    sender.loop_start()
    try:
        for payload in payloads:
            sender.publish(topic, payload, qos=1).wait_for_publish(5)
    finally:
        sender.disconnect()
        sender.loop_stop()


async def _connected(client: PahoMqttClient) -> None:
    async with asyncio.timeout(5):
        while not client.is_connected():
            await asyncio.sleep(0.05)


async def test_a_bad_message_does_not_stop_the_client_hearing_the_next() -> None:
    """One non-UTF-8 or oversized payload used to end paho's thread: deaf until a restart."""
    # Not a telemetry topic: a VigiSift running beside the tests mustn't receive these.
    topic = f"device/test-{uuid.uuid4().hex[:6]}/probe"
    received: asyncio.Queue[str] = asyncio.Queue()

    async def handler(_topic: str, payload: str) -> None:
        await received.put(payload)

    client = PahoMqttClient(HOST, PORT, "vigisift", "vigisift")
    try:
        await _connected(client)
        client.subscribe(topic, handler)
        await asyncio.sleep(0.3)  # the SUBACK
        await asyncio.to_thread(_publish, topic, b"\xff\xfe", b"x" * 100_000, b'{"ok": 1}')

        assert await asyncio.wait_for(received.get(), timeout=5) == '{"ok": 1}'
        assert client.is_connected()
    finally:
        client.close()
