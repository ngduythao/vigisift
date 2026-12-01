import json
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vigisift.domain.device import DeviceState
from vigisift.features.devices import repository
from vigisift.features.shared import rows_affected

# Readings beyond `state` are stored and sent to every console as they are, so a bound on
# them: a device can't fill the database or the browsers' sockets.
MAX_EXTRA_FIELDS = 32
MAX_EXTRA_BYTES = 4096


class Telemetry(BaseModel):
    """Only `state` is required; other readings (lux, temperature...) are kept as they are."""

    model_config = ConfigDict(extra="allow", frozen=True)

    state: DeviceState

    @model_validator(mode="after")
    def _plausible(self) -> Telemetry:
        # OFFLINE is the broker's word for a device (its Last Will), never the device's own.
        if self.state == DeviceState.OFFLINE:
            raise ValueError("a device can't report itself OFFLINE")
        extra = self.model_extra or {}
        if len(extra) > MAX_EXTRA_FIELDS or len(json.dumps(extra)) > MAX_EXTRA_BYTES:
            raise ValueError("too many readings")
        return self


class Stored(Enum):
    UNKNOWN_DEVICE = "unknown_device"
    # Kept, but the device is OFFLINE: not a sign of life (see `store_telemetry`).
    WHILE_OFFLINE = "while_offline"
    LIVE = "live"


async def store_telemetry(session: AsyncSession, device_id: str, telemetry: Telemetry) -> Stored:
    """Record telemetry and update the device state (unless the device is OFFLINE).

    Unknown devices are **ignored, not created**: a mistyped topic would spawn a
    ghost device, and later nobody would know where it came from.

    Only the status topic brings a device back from OFFLINE. Telemetry sent just before a
    device died can be handled after the broker's "offline" (another instance, a queue);
    letting it through would show a dead device as ON for good. It is still stored: when the
    device's `online` arrives (a device reconnecting often reports before announcing itself),
    the status handler takes the state from it (`presence.apply_status`).
    """
    current = await repository.lock_state(session, device_id)
    if current is None:
        return Stored.UNKNOWN_DEVICE
    if current != DeviceState.OFFLINE:
        await repository.set_state(session, device_id, telemetry.state)
    await session.execute(
        text(
            "INSERT INTO telemetry (device_id, payload_json, received_at)"
            " VALUES (:id, CAST(:payload AS jsonb), now())"
        ),
        {"id": device_id, "payload": telemetry.model_dump_json()},
    )
    return Stored.WHILE_OFFLINE if current == DeviceState.OFFLINE else Stored.LIVE


async def delete_older_than(session: AsyncSession, cutoff: datetime, limit: int) -> int:
    result = await session.execute(
        text(
            "DELETE FROM telemetry WHERE id IN"
            " (SELECT id FROM telemetry WHERE received_at < :cutoff LIMIT :limit)"
        ),
        {"cutoff": cutoff, "limit": limit},
    )
    return rows_affected(result)
