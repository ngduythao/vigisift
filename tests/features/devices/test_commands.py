import asyncio
import json
import time
from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from tests.fakes.ports import FakeMqttClient
from vigisift.config import Settings
from vigisift.domain.device import CommandStatus, DeviceState
from vigisift.features.devices.commands import Ack, CommandService
from vigisift.features.devices.handlers import expire_commands
from vigisift.infra.db.database import create_engine
from vigisift.runtime import Runtime


@pytest.fixture
async def command_id(client: AsyncClient) -> AsyncIterator[str]:
    response = await client.post(
        "/devices/lamp-1/commands", json={"action": "ON"}, headers={"Idempotency-Key": "k-ack"}
    )
    yield response.json()["command_id"]


async def test_a_command_reaches_the_device_over_mqtt(
    client: AsyncClient, mqtt: FakeMqttClient
) -> None:
    response = await client.post(
        "/devices/lamp-1/commands", json={"action": "ON"}, headers={"Idempotency-Key": "k1"}
    )

    assert response.status_code == 200
    assert response.json()["duplicate"] is False
    topics = [topic for topic, _ in mqtt.published]
    assert topics == ["device/lamp-1/command"]


async def test_the_same_key_twice_sends_one_command(
    client: AsyncClient, mqtt: FakeMqttClient
) -> None:
    headers = {"Idempotency-Key": "double-tap"}
    first = await client.post("/devices/lamp-1/commands", json={"action": "ON"}, headers=headers)
    second = await client.post("/devices/lamp-1/commands", json={"action": "ON"}, headers=headers)

    assert second.json()["command_id"] == first.json()["command_id"]
    assert second.json()["duplicate"] is True
    assert len(mqtt.published) == 1, "a double click must not send the device two commands"


async def test_an_offline_device_refuses_to_turn_on(client: AsyncClient) -> None:
    response = await client.post(
        "/devices/plug-1/commands", json={"action": "ON"}, headers={"Idempotency-Key": "k2"}
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "cannot_go_from_offline_to_on"


async def test_an_unknown_device_is_not_found(client: AsyncClient) -> None:
    response = await client.post(
        "/devices/ghost/commands", json={"action": "ON"}, headers={"Idempotency-Key": "k3"}
    )

    assert response.status_code == 404


async def test_a_command_goes_out_with_qos_1(
    client: AsyncClient, mqtt: FakeMqttClient, command_id: str
) -> None:
    assert mqtt.options[-1] == (1, False)
    assert (await client.get(f"/commands/{command_id}")).json()["status"] == "PENDING"


async def test_an_ack_settles_the_command(
    client: AsyncClient, mqtt: FakeMqttClient, command_id: str
) -> None:
    mqtt.deliver("device/lamp-1/ack", json.dumps({"command_id": command_id, "ok": True}))
    await asyncio.sleep(0.2)

    assert (await client.get(f"/commands/{command_id}")).json()["status"] == "ACKED"


async def test_a_failed_ack_is_recorded(
    client: AsyncClient, mqtt: FakeMqttClient, command_id: str
) -> None:
    mqtt.deliver("device/lamp-1/ack", json.dumps({"command_id": command_id, "ok": False}))
    await asyncio.sleep(0.2)

    assert (await client.get(f"/commands/{command_id}")).json()["status"] == "FAILED"


async def test_one_device_cannot_ack_for_another(
    client: AsyncClient, mqtt: FakeMqttClient, command_id: str
) -> None:
    mqtt.deliver("device/fan-1/ack", json.dumps({"command_id": command_id, "ok": True}))
    await asyncio.sleep(0.2)

    assert (await client.get(f"/commands/{command_id}")).json()["status"] == "PENDING"


async def test_a_late_ack_cannot_revive_a_timed_out_command(
    client: AsyncClient,
    runtime: Runtime,
    mqtt: FakeMqttClient,
    command_id: str,
    settings: Settings,
) -> None:
    engine = create_engine(settings)
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE commands SET created_at = now() - interval '1 hour' WHERE id = :id"),
            {"id": command_id},
        )
    await engine.dispose()

    expired = await expire_commands(runtime)
    mqtt.deliver("device/lamp-1/ack", json.dumps({"command_id": command_id, "ok": True}))
    await asyncio.sleep(0.2)

    assert expired == 1
    assert (await client.get(f"/commands/{command_id}")).json()["status"] == "TIMED_OUT"


async def test_an_unknown_command_is_404(client: AsyncClient) -> None:
    response = await client.get("/commands/00000000-0000-0000-0000-000000000000")

    assert response.status_code == 404


async def test_a_command_is_committed_before_the_device_can_ack_it(
    runtime: Runtime, mqtt: FakeMqttClient
) -> None:
    """A device can ack within milliseconds, from a handler in another transaction."""
    acks: list[str | None] = []

    async def device_acks_at_once(payload: str) -> None:
        command_id = json.loads(payload)["command_id"]
        async with runtime.session() as other:
            resolved = await CommandService(other, mqtt, timeout_sec=30).resolve(
                "lamp-1", Ack(command_id=command_id, ok=True)
            )
        acks.append(None if resolved is None else resolved.status)

    sent: list[str] = []
    mqtt.on_publish = lambda _topic, payload: sent.append(payload)
    async with runtime.session() as session:
        await CommandService(session, mqtt, timeout_sec=30).send(
            "lamp-1", DeviceState.ON, "k-fast-ack"
        )
        # Still inside the request's transaction, as the route's would be.
        await device_acks_at_once(sent[0])

    assert acks == [CommandStatus.ACKED]


async def test_no_command_is_recorded_while_the_broker_is_down(
    client: AsyncClient, mqtt: FakeMqttClient
) -> None:
    mqtt.connected = False
    refused = await client.post(
        "/devices/lamp-1/commands", json={"action": "ON"}, headers={"Idempotency-Key": "k-down"}
    )
    mqtt.connected = True
    retried = await client.post(
        "/devices/lamp-1/commands", json={"action": "ON"}, headers={"Idempotency-Key": "k-down"}
    )

    assert refused.status_code == 503 and refused.json()["detail"] == "broker_unavailable"
    assert retried.status_code == 200 and retried.json()["duplicate"] is False
    assert len(mqtt.published) == 1


async def test_a_resent_command_is_returned_even_while_the_broker_is_down(
    client: AsyncClient, mqtt: FakeMqttClient, command_id: str
) -> None:
    mqtt.connected = False
    again = await client.post(
        "/devices/lamp-1/commands", json={"action": "ON"}, headers={"Idempotency-Key": "k-ack"}
    )

    assert again.status_code == 200 and again.json()["command_id"] == command_id


async def test_a_command_says_when_it_expires(
    client: AsyncClient, mqtt: FakeMqttClient, settings: Settings, command_id: str
) -> None:
    payload = json.loads(mqtt.published[-1][1])

    margin = payload["expires_at"] - time.time()
    # A few seconds before the sweep gives up, so the ack still arrives in time.
    assert settings.command_timeout_sec - 10 < margin < settings.command_timeout_sec


async def test_presence_states_are_not_commands(client: AsyncClient) -> None:
    """ONLINE/OFFLINE passed the transition check and then broke a database CHECK (a 500)."""
    response = await client.post(
        "/devices/lamp-1/commands", json={"action": "OFFLINE"}, headers={"Idempotency-Key": "k-x"}
    )

    assert response.status_code == 422


async def test_reusing_a_key_for_another_command_is_refused(
    client: AsyncClient, mqtt: FakeMqttClient, command_id: str
) -> None:
    """Answering with the old command would report it as this one."""
    response = await client.post(
        "/devices/lamp-1/commands", json={"action": "OFF"}, headers={"Idempotency-Key": "k-ack"}
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "idempotency_key_reused"
    assert len(mqtt.published) == 1
