from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import text

from vigisift.config import Settings
from vigisift.runtime import Runtime

TOKEN = "a-test-monitor-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"monitor_token": SecretStr(TOKEN)})


@pytest.fixture
async def synced(runtime: Runtime) -> AsyncIterator[None]:
    """The demo site's Frigate was read a moment ago."""
    async with runtime.session() as session:
        await session.execute(text("UPDATE sites SET synced_until = now()"))
    yield


async def _alert(
    runtime: Runtime,
    review_id: str,
    *,
    ended_min_ago: float,
    summary: str | None,
    severity: str = "alert",
) -> None:
    async with runtime.session() as session:
        await session.execute(
            text(
                "INSERT INTO camera_alerts"
                " (site_id, review_id, camera, severity, started_at, ended_at, summary)"
                " VALUES ('demo', :id, 'shop_aisle', :severity,"
                " now() - make_interval(mins => :ended + 1), now() - make_interval(mins => :ended),"
                " :summary)"
            ),
            {"id": review_id, "severity": severity, "ended": ended_min_ago, "summary": summary},
        )


async def test_it_needs_the_token(anonymous: AsyncClient) -> None:
    missing = await anonymous.get("/healthz/pipeline")
    wrong = await anonymous.get("/healthz/pipeline", headers={"Authorization": "Bearer nope"})

    assert missing.status_code == 401 and wrong.status_code == 401


@pytest.mark.usefixtures("synced")
async def test_a_working_pipeline_reports_nothing_wrong(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    await _alert(runtime, "r1", ended_min_ago=20, summary="A person browses")

    response = await anonymous.get("/healthz/pipeline", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {
        "database": True,
        "stale_sites": [],
        "summaries": {"ended": 1, "missing": 0, "ok": True},
    }


async def test_a_site_never_read_or_read_long_ago_is_stale(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    never = await anonymous.get("/healthz/pipeline", headers=AUTH)
    async with runtime.session() as session:
        await session.execute(text("UPDATE sites SET synced_until = now() - interval '16 minutes'"))
    long_ago = await anonymous.get("/healthz/pipeline", headers=AUTH)

    assert never.json()["stale_sites"] == ["demo"]
    assert long_ago.json()["stale_sites"] == ["demo"]


@pytest.mark.usefixtures("synced")
async def test_summaries_fail_when_most_recent_alerts_have_none(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    await _alert(runtime, "r1", ended_min_ago=20, summary="A person browses")
    await _alert(runtime, "r2", ended_min_ago=30, summary=None)
    half = (await anonymous.get("/healthz/pipeline", headers=AUTH)).json()["summaries"]
    await _alert(runtime, "r3", ended_min_ago=40, summary=None)
    most = (await anonymous.get("/healthz/pipeline", headers=AUTH)).json()["summaries"]

    assert half == {"ended": 2, "missing": 1, "ok": True}
    assert most == {"ended": 3, "missing": 2, "ok": False}


@pytest.mark.usefixtures("synced")
async def test_only_alerts_that_ended_in_the_window_count(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    await _alert(runtime, "just-ended", ended_min_ago=2, summary=None)
    await _alert(runtime, "too-old", ended_min_ago=90, summary=None)
    await _alert(runtime, "detection", ended_min_ago=20, summary=None, severity="detection")

    response = await anonymous.get("/healthz/pipeline", headers=AUTH)

    assert response.json()["summaries"] == {"ended": 0, "missing": 0, "ok": True}
