import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import Row, TextClause, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vigisift.domain.device import CommandStatus, DeviceState, validate_transition
from vigisift.domain.events import EventType
from vigisift.features.devices import repository
from vigisift.features.shared import rows_affected
from vigisift.features.topics import command_topic
from vigisift.ports.messaging import MqttClient


class DeviceNotFoundError(Exception):
    pass


class CommandNotFoundError(Exception):
    pass


class BrokerUnavailableError(Exception):
    """Not connected to MQTT: a command now would only wait in a queue, and could reach the
    device long after the console reported it missed."""


class IdempotencyKeyReusedError(Exception):
    """The key already names a command for another device or action: a client bug. Answering
    with the old command would report it as this one."""


@dataclass(frozen=True)
class Command:
    command_id: str
    device_id: str
    action: DeviceState
    status: CommandStatus
    duplicate: bool = False

    def event(self) -> dict[str, object]:
        return {
            "type": EventType.COMMAND,
            "command_id": self.command_id,
            "device_id": self.device_id,
            "status": self.status,
        }


class Ack(BaseModel):
    """The device reports it carried out a command (or didn't), on `device/<id>/ack`."""

    model_config = ConfigDict(frozen=True)

    command_id: str = Field(min_length=1)
    ok: StrictBool


_COLUMNS = "id, device_id, action, status"
# Seconds between a command's `expires_at` and the sweep's deadline, for the ack to travel.
_ACK_MARGIN_SEC = 5
_BY_KEY = text(f"SELECT {_COLUMNS} FROM commands WHERE idempotency_key = :key")
_BY_ID = text(f"SELECT {_COLUMNS} FROM commands WHERE id = :id")


class CommandService:
    """A command's lifecycle: send it (QoS 1), settle on ack, expire on silence."""

    def __init__(self, session: AsyncSession, mqtt: MqttClient, timeout_sec: int = 30) -> None:
        self._session = session
        self._mqtt = mqtt
        self._timeout_sec = timeout_sec

    async def send(self, device_id: str, action: DeviceState, idempotency_key: str) -> Command:
        """Record the command, COMMIT, then publish it.

        Committed first because the device can ack within milliseconds, and the ack handler
        runs in another transaction: a row it can't see yet would leave the command PENDING
        until the sweep calls it TIMED_OUT, although the device carried it out.
        """
        existing = await self._find(_BY_KEY, {"key": idempotency_key})
        if existing is not None:
            return _same_request(existing, device_id, action)
        if not self._mqtt.is_connected():
            raise BrokerUnavailableError

        state = await repository.lock_state(self._session, device_id)
        if state is None:
            raise DeviceNotFoundError(device_id)
        validate_transition(state, action)

        command_id = str(uuid4())
        try:
            created_at = (
                await self._session.execute(
                    text(
                        "INSERT INTO commands"
                        " (id, device_id, idempotency_key, action, created_at)"
                        " VALUES (:id, :device, :key, :action, now()) RETURNING created_at"
                    ),
                    {
                        "id": command_id,
                        "device": device_id,
                        "key": idempotency_key,
                        "action": action,
                    },
                )
            ).scalar_one()
            await self._session.commit()
        except IntegrityError:
            # Two requests with the same key at the same moment: the DB's UNIQUE constraint
            # is the referee, and the loser reads back the winner's record.
            await self._session.rollback()
            winner = await self._find(_BY_KEY, {"key": idempotency_key})
            if winner is None:
                raise
            return _same_request(winner, device_id, action)

        # QoS 1: the broker holds and redelivers until the device gets it. In exchange it
        # can deliver twice, so the payload carries command_id for the device to skip the
        # second. QoS 2 (exactly once) costs more and still says nothing about whether
        # the device CARRIED OUT the command; that's the ack's job.
        # `expires_at`: a device must not act on a command that arrives after the console
        # gave up on it (a broker that was down, a queue), a few seconds before the sweep
        # so the ack still makes it.
        expires_at = created_at.timestamp() + max(self._timeout_sec - _ACK_MARGIN_SEC, 1)
        self._mqtt.publish(
            command_topic(device_id),
            json.dumps(
                {"command_id": command_id, "action": action.value, "expires_at": int(expires_at)}
            ),
            qos=1,
        )
        return Command(command_id, device_id, action, CommandStatus.PENDING)

    async def get(self, command_id: str) -> Command:
        found = await self._find(_BY_ID, {"id": command_id}, duplicate=False)
        if found is None:
            raise CommandNotFoundError(command_id)
        return found

    async def resolve(self, device_id: str, ack: Ack) -> Command | None:
        """Settle a command by ack. Only a command still PENDING, of that same device.

        QoS 1 can deliver an ack twice; the `status = 'PENDING'` condition makes the
        second a no-op. The `device_id` condition stops one device acking another
        device's command.
        """
        rows = await self._session.execute(
            text(
                "UPDATE commands SET status = :status, resolved_at = now()"
                " WHERE id = :id AND device_id = :device AND status = 'PENDING'"
                f" RETURNING {_COLUMNS}"
            ),
            {
                "status": CommandStatus.ACKED if ack.ok else CommandStatus.FAILED,
                "id": ack.command_id,
                "device": device_id,
            },
        )
        return next((_command(row) for row in rows), None)

    async def expire(self) -> list[Command]:
        """Mark overdue commands with no ack as TIMED_OUT.

        Every instance runs this sweep; the conditional UPDATE means each command changes
        state exactly once even if two instances sweep together.
        """
        rows = await self._session.execute(
            text(
                "UPDATE commands SET status = 'TIMED_OUT', resolved_at = now()"
                " WHERE status = 'PENDING'"
                " AND created_at < now() - make_interval(secs => :timeout)"
                f" RETURNING {_COLUMNS}"
            ),
            {"timeout": self._timeout_sec},
        )
        return [_command(row) for row in rows]

    async def _find(
        self, query: TextClause, params: dict[str, str], duplicate: bool = True
    ) -> Command | None:
        rows = await self._session.execute(query, params)
        return next((_command(row, duplicate) for row in rows), None)


def _same_request(command: Command, device_id: str, action: DeviceState) -> Command:
    if (command.device_id, command.action) != (device_id, action):
        raise IdempotencyKeyReusedError
    return command


def _command(row: Row[Any], duplicate: bool = False) -> Command:
    return Command(
        str(row.id),
        str(row.device_id),
        DeviceState(row.action),
        CommandStatus(row.status),
        duplicate,
    )


async def delete_finished_before(session: AsyncSession, cutoff: datetime, limit: int) -> int:
    """Delete finished commands older than `cutoff`. A PENDING one is left to the sweep."""
    result = await session.execute(
        text(
            "DELETE FROM commands WHERE id IN (SELECT id FROM commands"
            " WHERE status <> 'PENDING' AND created_at < :cutoff LIMIT :limit)"
        ),
        {"cutoff": cutoff, "limit": limit},
    )
    return rows_affected(result)
