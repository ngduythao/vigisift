import asyncio
import json

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import text

from tests.fakes.ports import FakeMqttClient
from vigisift.config import Settings
from vigisift.features.telemetry.ingest import Telemetry
from vigisift.infra.db.database import create_engine


def test_an_unknown_state_is_refused() -> None:
    with pytest.raises(ValidationError):
        Telemetry.model_validate_json('{"state": "EXPLODED"}')


async def test_telemetry_updates_the_device_state(
    client: AsyncClient, mqtt: FakeMqttClient, settings: Settings
) -> None:
    mqtt.deliver("device/fan-1/telemetry", json.dumps({"state": "ON"}))
    await asyncio.sleep(0.3)

    engine = create_engine(settings)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SELECT state FROM devices WHERE id = 'fan-1'"))
            assert result.scalar_one() == "ON"
            rows = await connection.execute(
                text("SELECT count(*) FROM telemetry WHERE device_id = 'fan-1'")
            )
            assert rows.scalar_one() == 1
    finally:
        await engine.dispose()


async def test_telemetry_from_an_unknown_device_is_dropped(
    client: AsyncClient, mqtt: FakeMqttClient, settings: Settings
) -> None:
    mqtt.deliver("device/ghost-9/telemetry", json.dumps({"state": "ON"}))
    await asyncio.sleep(0.3)

    engine = create_engine(settings)
    try:
        async with engine.connect() as connection:
            rows = await connection.execute(text("SELECT count(*) FROM telemetry"))
            assert rows.scalar_one() == 0, "an unknown device must not create a record"
    finally:
        await engine.dispose()


def test_a_device_cannot_report_itself_offline() -> None:
    """OFFLINE is the broker's word for a device (its Last Will)."""
    with pytest.raises(ValidationError):
        Telemetry.model_validate_json('{"state": "OFFLINE"}')


def test_too_many_readings_are_refused() -> None:
    with pytest.raises(ValidationError):
        Telemetry.model_validate({"state": "ON", **{f"r{n}": n for n in range(40)}})
    with pytest.raises(ValidationError):
        Telemetry.model_validate({"state": "ON", "blob": "x" * 5000})
    assert Telemetry.model_validate({"state": "ON", "lux": 12}).model_extra == {"lux": 12}


async def test_late_telemetry_does_not_bring_an_offline_device_back(
    client: AsyncClient, mqtt: FakeMqttClient, settings: Settings
) -> None:
    """Telemetry sent just before a device died can arrive after the broker's "offline"."""
    mqtt.deliver("device/plug-1/telemetry", json.dumps({"state": "ON"}))
    await asyncio.sleep(0.3)

    engine = create_engine(settings)
    try:
        async with engine.connect() as connection:
            state = await connection.execute(text("SELECT state FROM devices WHERE id = 'plug-1'"))
            assert state.scalar_one() == "OFFLINE"
            rows = await connection.execute(
                text("SELECT count(*) FROM telemetry WHERE device_id = 'plug-1'")
            )
            assert rows.scalar_one() == 1, "the reading itself is still kept"
    finally:
        await engine.dispose()
