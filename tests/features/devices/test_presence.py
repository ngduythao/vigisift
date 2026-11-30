import asyncio
import json

from httpx import AsyncClient
from sqlalchemy import text

from tests.fakes.ports import FakeMqttClient
from vigisift.config import Settings
from vigisift.infra.db.database import create_engine
from vigisift.runtime import Runtime


async def _scalar(settings: Settings, sql: str, **params: object) -> object:
    engine = create_engine(settings)
    try:
        async with engine.connect() as connection:
            return (await connection.execute(text(sql), params)).scalar_one_or_none()
    finally:
        await engine.dispose()


async def _state(settings: Settings, device_id: str) -> object:
    return await _scalar(settings, "SELECT state FROM devices WHERE id = :id", id=device_id)


async def _state_becomes(
    settings: Settings, device_id: str, expected: str, timeout: float = 5.0
) -> object:
    """The state once it reaches `expected`, or the last one seen after `timeout`.

    A fixed sleep was flaky on slow CI runners: the handler had not written yet.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (state := await _state(settings, device_id)) != expected and loop.time() < deadline:
        await asyncio.sleep(0.05)
    return state


async def test_last_will_marks_a_device_offline(
    client: AsyncClient, mqtt: FakeMqttClient, settings: Settings
) -> None:
    mqtt.deliver("device/lamp-1/status", "offline")

    assert await _state_becomes(settings, "lamp-1", "OFFLINE") == "OFFLINE"


async def test_coming_online_only_leaves_offline(
    client: AsyncClient, mqtt: FakeMqttClient, settings: Settings
) -> None:
    mqtt.deliver("device/fan-1/status", "online")
    mqtt.deliver("device/plug-1/status", "online")

    assert await _state_becomes(settings, "plug-1", "ONLINE") == "ONLINE", "OFFLINE → ONLINE"
    assert await _state(settings, "fan-1") == "OFF", "online must not overwrite OFF"


async def test_the_same_retained_status_twice_changes_nothing(
    runtime: Runtime, mqtt: FakeMqttClient, settings: Settings
) -> None:
    events: list[str] = []
    with runtime.hub.subscribe() as queue:
        mqtt.deliver("device/lamp-1/status", "offline")
        mqtt.deliver("device/lamp-1/status", "offline")
        await asyncio.sleep(0.3)
        while not queue.empty():
            events.append(queue.get_nowait())

    presence = [e for e in events if json.loads(e).get("type") == "presence"]
    assert len(presence) == 1, "retained is resent on every subscribe; report only real changes"


async def test_devices_report_whether_they_are_still_talking(
    client: AsyncClient, mqtt: FakeMqttClient
) -> None:
    mqtt.deliver("device/fan-1/telemetry", json.dumps({"state": "ON"}))
    await asyncio.sleep(0.3)

    devices = {d["id"]: d for d in (await client.get("/devices")).json()}

    assert devices["fan-1"]["online"] is True
    assert devices["lamp-1"]["online"] is False, "never sent a heartbeat"


async def test_a_device_that_reports_before_announcing_itself_comes_back_in_that_state(
    client: AsyncClient, mqtt: FakeMqttClient, settings: Settings
) -> None:
    """scripts/simulate_device.py publishes telemetry before its `online`, as real devices do."""
    mqtt.deliver("device/plug-1/telemetry", json.dumps({"state": "ON"}))
    await asyncio.sleep(0.3)
    mqtt.deliver("device/plug-1/status", "online")

    assert await _state_becomes(settings, "plug-1", "ON") == "ON"


async def test_late_telemetry_from_an_offline_device_is_no_heartbeat(
    client: AsyncClient, mqtt: FakeMqttClient
) -> None:
    mqtt.deliver("device/plug-1/telemetry", json.dumps({"state": "ON"}))
    await asyncio.sleep(0.3)

    devices = {d["id"]: d for d in (await client.get("/devices")).json()}

    assert devices["plug-1"]["state"] == "OFFLINE"
    assert devices["plug-1"]["online"] is False, "a dead device must not show green"
