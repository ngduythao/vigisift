from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import text

from tests.fakes.ports import FakeFrigateApi
from vigisift.config import Settings
from vigisift.features.alerts.repository import upsert_site
from vigisift.runtime import Runtime

TOKEN = "a-test-monitor-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"monitor_token": SecretStr(TOKEN)})


@pytest.fixture
def frigate(frigate: FakeFrigateApi) -> FakeFrigateApi:
    """Reconcile can't read the demo site, so only the tests move its mark."""
    frigate.failing = {"demo"}
    return frigate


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
    ended_min_ago: int | None,
    summary: str | None,
    site: str = "demo",
    camera: str = "shop_aisle",
    severity: str = "alert",
) -> None:
    async with runtime.session() as session:
        await session.execute(
            text(
                "INSERT INTO camera_alerts"
                " (site_id, review_id, camera, severity, started_at, ended_at, summary)"
                " VALUES (:site, :id, :camera, :severity,"
                " now() - make_interval(mins => coalesce(:ended, 0) + 1),"
                " now() - make_interval(mins => :ended), :summary)"
            ),
            {
                "site": site,
                "id": review_id,
                "camera": camera,
                "severity": severity,
                "ended": ended_min_ago,
                "summary": summary,
            },
        )


async def _check(anonymous: AsyncClient) -> dict[str, object]:
    response = await anonymous.get("/healthz/pipeline", headers=AUTH)
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


async def test_it_needs_the_token(anonymous: AsyncClient) -> None:
    missing = await anonymous.get("/healthz/pipeline")
    wrong = await anonymous.get("/healthz/pipeline", headers={"Authorization": "Bearer nope"})

    assert missing.status_code == 401 and wrong.status_code == 401


async def test_the_check_failing_reports_the_database(
    anonymous: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreachable(*_: object) -> None:
        raise OSError("connection refused")

    monkeypatch.setattr("vigisift.app.pipeline_status", unreachable)

    response = await anonymous.get("/healthz/pipeline", headers=AUTH)

    assert response.status_code == 503
    assert response.json() == {"database": False, "stale_sites": [], "sites_without_summaries": []}


@pytest.mark.usefixtures("synced")
async def test_a_working_pipeline_reports_nothing_wrong(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    await _alert(runtime, "r1", ended_min_ago=20, summary="A person browses")

    assert await _check(anonymous) == {
        "database": True,
        "stale_sites": [],
        "sites_without_summaries": [],
        "summaries": {"demo": {"ended": 1, "missing": 0}},
    }


async def test_a_site_unread_for_three_cycles_is_stale(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    just_added = await _check(anonymous)
    async with runtime.session() as session:
        await session.execute(text("UPDATE sites SET created_at = now() - interval '16 minutes'"))
    never_read = await _check(anonymous)
    async with runtime.session() as session:
        await session.execute(text("UPDATE sites SET synced_until = now() - interval '16 minutes'"))
    read_long_ago = await _check(anonymous)

    assert just_added["stale_sites"] == []
    assert never_read["stale_sites"] == ["demo"]
    assert read_long_ago["stale_sites"] == ["demo"]


@pytest.mark.usefixtures("synced")
async def test_a_site_fails_when_most_of_its_alerts_have_no_summary(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    await _alert(runtime, "r1", ended_min_ago=20, summary="A person browses")
    await _alert(runtime, "r2", ended_min_ago=25, summary="A person pays")
    await _alert(runtime, "r3", ended_min_ago=30, summary=None)
    await _alert(runtime, "r4", ended_min_ago=35, summary=None)
    half = await _check(anonymous)
    await _alert(runtime, "r5", ended_min_ago=40, summary=None)
    most = await _check(anonymous)

    assert half["sites_without_summaries"] == []
    assert most["sites_without_summaries"] == ["demo"]
    assert most["summaries"] == {"demo": {"ended": 5, "missing": 3}}


@pytest.mark.usefixtures("synced")
async def test_one_lost_summary_in_a_quiet_hour_is_noise(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    await _alert(runtime, "earlier", ended_min_ago=180, summary="A person browses")
    await _alert(runtime, "r1", ended_min_ago=20, summary=None)

    body = await _check(anonymous)

    assert body["sites_without_summaries"] == []
    assert body["summaries"] == {"demo": {"ended": 1, "missing": 1}}


@pytest.mark.usefixtures("synced")
async def test_each_site_is_judged_alone(anonymous: AsyncClient, runtime: Runtime) -> None:
    async with runtime.session() as session:
        await upsert_site(
            session, "other", "Other store", "http://o.test:8971", "http://o.test:5000"
        )
    for n in range(6):
        await _alert(runtime, f"busy-{n}", ended_min_ago=15 + n, summary="A person browses")
    await _alert(runtime, "other-ok", ended_min_ago=200, summary="Earlier", site="other")
    await _alert(runtime, "other-1", ended_min_ago=20, summary=None, site="other")
    await _alert(runtime, "other-2", ended_min_ago=25, summary=None, site="other")

    body = await _check(anonymous)

    assert body["sites_without_summaries"] == ["other"]


@pytest.mark.usefixtures("synced")
async def test_only_summarised_cameras_and_alerts_that_ended_in_the_window_count(
    anonymous: AsyncClient, runtime: Runtime
) -> None:
    await _alert(runtime, "earlier", ended_min_ago=180, summary="A person browses")
    await _alert(runtime, "just-ended", ended_min_ago=2, summary=None)
    await _alert(runtime, "too-old", ended_min_ago=90, summary=None)
    await _alert(runtime, "ongoing", ended_min_ago=None, summary=None)
    await _alert(runtime, "detection", ended_min_ago=20, summary=None, severity="detection")
    for n in range(3):
        await _alert(runtime, f"off-{n}", ended_min_ago=20 + n, summary=None, camera="no_genai")

    body = await _check(anonymous)

    assert body["sites_without_summaries"] == []
    assert body["summaries"] == {}
