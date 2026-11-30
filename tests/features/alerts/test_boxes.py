import asyncio

import pytest
from httpx import AsyncClient

from tests.fakes.ports import FakeClipBoxer, FakeFrigateApi
from tests.features.alerts.frigate import lifecycle
from vigisift.features.alerts import repository
from vigisift.features.alerts.boxes import MAX_WAITING
from vigisift.features.alerts.payload import parse_review_message
from vigisift.runtime import Runtime


@pytest.fixture
def clip_boxer() -> FakeClipBoxer:
    return FakeClipBoxer()


async def _seed(runtime: Runtime, frigate: FakeFrigateApi, *, stage: str = "end") -> None:
    """An alert that ended an hour ago, unless `stage` says it's still open."""
    async with runtime.session() as session:
        await repository.record(
            session, parse_review_message("demo", lifecycle("1.0-quiet")[stage])
        )
    frigate.clips["1.0-quiet"] = [b"video-", b"bytes"]


async def test_boxes_come_from_the_whole_clip(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi, clip_boxer: FakeClipBoxer
) -> None:
    await _seed(runtime, frigate)

    response = await client.get("/alerts/demo/1.0-quiet/boxes")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert clip_boxer.clips == [b"video-bytes"]
    body = response.json()
    assert (body["width"], body["height"], body["step"]) == (640, 480, 0.1)
    assert body["frames"][0]["boxes"] == [[1, "person", 0.9, 0.25, 0.1, 0.5, 0.8]]


async def test_a_clip_is_worked_out_once(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi, clip_boxer: FakeClipBoxer
) -> None:
    await _seed(runtime, frigate)
    first = (await client.get("/alerts/demo/1.0-quiet/boxes")).json()
    frigate.failing.add("demo")

    second = await client.get("/alerts/demo/1.0-quiet/boxes")

    assert second.json() == first, "read from the cache, without asking Frigate again"
    assert len(clip_boxer.clips) == 1


async def test_operators_opening_the_same_alert_together_share_one_run(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi, clip_boxer: FakeClipBoxer
) -> None:
    await _seed(runtime, frigate)
    clip_boxer.delay_sec = 0.2

    responses = await asyncio.gather(
        *(client.get("/alerts/demo/1.0-quiet/boxes") for _ in range(3))
    )

    assert [r.status_code for r in responses] == [200, 200, 200]
    assert len(clip_boxer.clips) == 1


async def test_without_a_clip_there_are_no_boxes(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi
) -> None:
    await _seed(runtime, frigate)
    del frigate.clips["1.0-quiet"]

    response = await client.get("/alerts/demo/1.0-quiet/boxes")

    assert response.status_code == 404
    assert response.json()["detail"] == "clip_not_available"


async def test_with_frigate_down_it_says_so_and_tries_again_later(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi
) -> None:
    await _seed(runtime, frigate)
    frigate.failing.add("demo")
    assert (await client.get("/alerts/demo/1.0-quiet/boxes")).status_code == 503

    frigate.failing.clear()

    assert (await client.get("/alerts/demo/1.0-quiet/boxes")).status_code == 200


async def test_a_clip_the_decoder_cannot_read(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi
) -> None:
    await _seed(runtime, frigate)
    frigate.clips["1.0-quiet"] = [b"not a video"]

    response = await client.get("/alerts/demo/1.0-quiet/boxes")

    assert response.status_code == 404
    assert response.json()["detail"] == "clip_unreadable"


async def test_only_alerts_vigisift_knows(client: AsyncClient, frigate: FakeFrigateApi) -> None:
    frigate.clips["9.9-other"] = [b"secret"]

    response = await client.get("/alerts/demo/9.9-other/boxes")

    assert response.status_code == 404
    assert response.json()["detail"] == "alert_not_found"


async def test_boxes_need_a_signed_in_operator(
    anonymous: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi
) -> None:
    await _seed(runtime, frigate)

    assert (await anonymous.get("/alerts/demo/1.0-quiet/boxes")).status_code == 401


async def test_boxes_for_an_alert_still_open_are_not_kept(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi, clip_boxer: FakeClipBoxer
) -> None:
    """Frigate serves the clip so far; boxes for it would stop part way through the full one."""
    await _seed(runtime, frigate, stage="new")

    await client.get("/alerts/demo/1.0-quiet/boxes")
    await client.get("/alerts/demo/1.0-quiet/boxes")

    assert len(clip_boxer.clips) == 2


async def test_a_clip_over_the_size_limit_gets_no_boxes(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi, clip_boxer: FakeClipBoxer
) -> None:
    await _seed(runtime, frigate)
    frigate.clips["1.0-quiet"] = [b"x" * 1024 * 1024] * 101

    response = await client.get("/alerts/demo/1.0-quiet/boxes")

    assert response.status_code == 404
    assert response.json()["detail"] == "clip_too_large"
    assert clip_boxer.clips == []


async def test_too_many_clips_waiting_turns_new_ones_away(
    client: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi, clip_boxer: FakeClipBoxer
) -> None:
    """Better no boxes than a queue of clips nobody is looking at any more."""
    async with runtime.session() as session:
        for n in range(MAX_WAITING + 1):
            review = f"{n}.0-busy"
            await repository.record(session, parse_review_message("demo", lifecycle(review)["end"]))
            frigate.clips[review] = [b"video"]
    clip_boxer.delay_sec = 0.3

    responses = await asyncio.gather(
        *(client.get(f"/alerts/demo/{n}.0-busy/boxes") for n in range(MAX_WAITING + 1))
    )

    codes = sorted(r.status_code for r in responses)
    assert codes == [200] * MAX_WAITING + [503]
    assert [r.json()["detail"] for r in responses if r.status_code == 503] == ["boxes_busy"]
