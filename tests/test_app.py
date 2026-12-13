import base64
import hashlib
import re

from httpx import AsyncClient

from tests.fakes.ports import FakeMqttClient


async def test_status_goes_to_every_instance_but_telemetry_is_shared(
    client: AsyncClient, mqtt: FakeMqttClient
) -> None:
    groups = {s.topic: s.shared_group for s in mqtt.subscriptions}

    assert groups["device/+/status"] is None, (
        "the broker doesn't send retained to shared subscriptions"
    )
    assert groups["device/+/telemetry"] == "vigisift"
    assert groups["device/+/ack"] == "vigisift"


async def test_the_console_page_is_always_revalidated(anonymous: AsyncClient) -> None:
    """After each deploy, no operator may stay on a cached old UI."""
    response = await anonymous.get("/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"


async def test_the_font_is_public_because_the_sign_in_page_needs_it(anonymous: AsyncClient) -> None:
    response = await anonymous.get("/fonts/inter-latin-wght-normal.woff2")

    assert response.status_code == 200
    assert response.content.startswith(b"wOF2")


async def test_the_health_check_reports_mqtt_and_events(
    anonymous: AsyncClient, mqtt: FakeMqttClient
) -> None:
    healthy = await anonymous.get("/healthz")
    mqtt.connected = False
    broker_down = await anonymous.get("/healthz")

    assert healthy.status_code == 200 and healthy.json() == {"mqtt": True, "events": True}
    assert broker_down.status_code == 503 and broker_down.json()["mqtt"] is False


async def test_the_pipeline_check_is_off_without_a_monitor_token(anonymous: AsyncClient) -> None:
    response = await anonymous.get("/healthz/pipeline")

    assert response.status_code == 404


async def test_the_page_allows_only_its_own_inline_script_and_style(
    anonymous: AsyncClient,
) -> None:
    response = await anonymous.get("/")
    policy = dict(
        part.strip().split(" ", 1)
        for part in response.headers["content-security-policy"].split(";")
    )

    def hashed(tag: str) -> str:
        [block] = re.findall(rf"<{tag}>(.*?)</{tag}>", response.text, flags=re.DOTALL)
        digest = base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()
        return f"'sha256-{digest}'"

    assert policy["script-src"] == hashed("script")
    assert policy["style-src"] == hashed("style")
    assert policy["frame-ancestors"] == "'none'"
    assert "unsafe-inline" not in response.headers["content-security-policy"]
    assert ' style="' not in response.text, "a style attribute would be blocked by the policy"


async def test_an_unchanged_page_is_not_sent_again(anonymous: AsyncClient) -> None:
    first = await anonymous.get("/")
    again = await anonymous.get("/", headers={"If-None-Match": first.headers["etag"]})

    assert again.status_code == 304


async def test_every_response_says_nosniff_and_no_referrer(anonymous: AsyncClient) -> None:
    response = await anonymous.get("/auth/me")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"


async def test_the_api_docs_are_off_by_default(anonymous: AsyncClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await anonymous.get(path)).status_code == 404, path


async def test_a_refused_cross_origin_write_carries_the_headers_too(anonymous: AsyncClient) -> None:
    response = await anonymous.post(
        "/auth/login", json={}, headers={"Origin": "https://evil.example"}
    )

    assert response.status_code == 403
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_a_weak_or_listed_etag_still_gets_a_304(anonymous: AsyncClient) -> None:
    etag = (await anonymous.get("/")).headers["etag"]

    for header in (f"W/{etag}", f'"other", {etag}', "*"):
        assert (await anonymous.get("/", headers={"If-None-Match": header})).status_code == 304
