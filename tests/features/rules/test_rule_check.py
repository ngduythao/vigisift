import asyncio
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text

from tests.fakes.ports import FakeFrigateApi, FakeIndicatorPicker
from tests.features.alerts.frigate import START, SUMMARY, message, segment
from vigisift.features.alerts import repository
from vigisift.features.alerts.payload import parse_review_message
from vigisift.features.rules.check import MAX_ATTEMPTS, check_pending, retry_delay
from vigisift.features.rules.sync import RuleSync
from vigisift.ports.llm import ChatUnavailableError, ModelUnreachableError
from vigisift.runtime import Runtime

POCKET = "A person putting a product into their own pocket or bag"
RULES: dict[str, Any] = {
    "scene": "an aisle of a small shop",
    "normal": ["A person looking at products and putting them back"],
    "suspicious": [POCKET],
    "critical": ["Weapons visible"],
    "concerns": [],
}
# Frigate describes the goods-in-pocket scene correctly but scores it 0: exactly what the eval saw.
CALM = SUMMARY | {"potential_threat_level": 0}
# A really normal summary: nothing matches a level 1 rule.
BROWSING = CALM | {
    "shortSummary": "A person looks at an item and puts it back on the shelf, taking nothing.",
    "scene": "A person looks at goods in the aisle and returns the item to the shelf as before. "
    * 3,
    "observations": ["The person looks at an item.", "The person puts it back on the shelf."],
}


async def _summarised(
    runtime: Runtime,
    review_id: str,
    summary: dict[str, Any] = CALM,
    *,
    start_offset: float = 0,
) -> None:
    raw = message(
        "genai",
        segment(
            review_id,
            severity="alert",
            start=START + start_offset,
            end=START + start_offset + 12,
            metadata=summary,
        ),
    )
    async with runtime.session() as session:
        await repository.record(session, parse_review_message("demo", raw))


async def _alert(client: AsyncClient, review_id: str) -> dict[str, Any]:
    rows = (await client.get("/alerts", params={"since_minutes": 10080})).json()
    [alert] = [a for a in rows if a["review_id"] == review_id]
    return dict(alert)


def _picker() -> FakeIndicatorPicker:
    return FakeIndicatorPicker({"jacket pocket": POCKET})


async def _set(runtime: Runtime, review_id: str, assignments: str) -> None:
    async with runtime.session() as session:
        await session.execute(
            text(f"UPDATE camera_alerts SET {assignments} WHERE review_id = :id"),
            {"id": review_id},
        )


class FailingOn(FakeIndicatorPicker):
    """Fails on every prompt containing `word`, like one report that always times out."""

    def __init__(self, word: str) -> None:
        super().__init__()
        self.word = word

    async def pick(self, prompt: str, choices: list[str]) -> str:
        if self.word in prompt:
            raise ChatUnavailableError("timed out")
        return await super().pick(prompt, choices)


class Gated:
    """A model that waits to answer until the test lets it."""

    def __init__(self, inner: FakeIndicatorPicker) -> None:
        self.inner = inner
        self.asked = asyncio.Event()
        self.release = asyncio.Event()

    async def pick(self, prompt: str, choices: list[str]) -> str:
        self.asked.set()
        await self.release.wait()
        return await self.inner.pick(prompt, choices)

    async def aclose(self) -> None:
        pass


async def test_a_calm_summary_that_matches_a_rule_is_raised_to_that_level(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-pocket")

    with runtime.hub.subscribe() as browser:
        assert await check_pending(runtime.session, _picker(), runtime.events) == 1
        await asyncio.sleep(0.3)
        pushed = browser.qsize()

    alert = await _alert(admin, "1.0-pocket")
    assert (alert["threat_level"], alert["rule_level"], alert["level"]) == (0, 1, 1)
    assert alert["rule_match"] == POCKET
    assert alert["observations"] == SUMMARY["observations"]
    assert pushed == 1, "operators must see the new level right away"
    suspicious = (
        await admin.get("/alerts", params={"since_minutes": 10080, "min_threat_level": 1})
    ).json()
    assert [a["review_id"] for a in suspicious] == ["1.0-pocket"]


async def test_the_model_never_lowers_what_frigate_already_flagged(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-flagged", SUMMARY)

    await check_pending(runtime.session, FakeIndicatorPicker(), runtime.events)

    alert = await _alert(admin, "1.0-flagged")
    assert (alert["threat_level"], alert["rule_level"], alert["level"]) == (1, 0, 1)
    assert alert["rule_match"] is None


async def test_cameras_without_rules_are_left_alone(runtime: Runtime) -> None:
    await _summarised(runtime, "1.0-no-rules")
    picker = _picker()

    assert await check_pending(runtime.session, picker, runtime.events) == 0
    assert picker.prompts == []


async def test_a_model_outage_puts_the_alert_off_for_a_later_pass(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-later")
    picker = _picker()
    picker.failing = True

    assert await check_pending(runtime.session, picker, runtime.events) == 0
    assert (await _alert(admin, "1.0-later"))["rule_level"] is None
    picker.failing = False
    assert await check_pending(runtime.session, picker, runtime.events) == 0, "put off a minute"

    await _set(runtime, "1.0-later", "rule_next_try_at = now()")
    assert await check_pending(runtime.session, picker, runtime.events) == 1
    assert (await _alert(admin, "1.0-later"))["rule_level"] == 1


async def test_an_alert_that_keeps_failing_does_not_block_the_next(
    admin: AsyncClient, runtime: Runtime
) -> None:
    """One prompt that always fails used to stop every alert behind it for a day."""
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-stuck")
    await _summarised(runtime, "2.0-behind", BROWSING)
    picker = FailingOn("jacket pocket")

    assert await check_pending(runtime.session, picker, runtime.events) == 0
    assert await check_pending(runtime.session, picker, runtime.events) == 1

    assert (await _alert(admin, "2.0-behind"))["rule_level"] == 0
    assert (await _alert(admin, "1.0-stuck"))["rule_level"] is None


async def test_an_alert_is_given_up_after_its_last_attempt(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-tried")
    await _set(runtime, "1.0-tried", f"rule_attempts = {MAX_ATTEMPTS}")

    assert await check_pending(runtime.session, _picker(), runtime.events) == 0


async def test_a_verdict_and_a_merge_do_not_wait_for_the_model(
    admin: AsyncClient, runtime: Runtime
) -> None:
    """The re-check used to hold the alert's row lock while the model thought (up to 60 s)."""
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-busy")
    picker = Gated(_picker())
    checking = asyncio.create_task(check_pending(runtime.session, picker, runtime.events))
    try:
        await asyncio.wait_for(picker.asked.wait(), timeout=2)

        verdict = await asyncio.wait_for(
            admin.put("/alerts/demo/1.0-busy/verdict", json={"verdict": "suspicious"}), 1
        )
        await asyncio.wait_for(_summarised(runtime, "1.0-busy"), 1)
    finally:
        picker.release.set()
        await checking

    assert verdict.status_code == 200


async def test_a_summary_that_changes_while_the_model_thinks_voids_its_answer(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-moved")
    picker = Gated(_picker())
    checking = asyncio.create_task(check_pending(runtime.session, picker, runtime.events))
    try:
        await asyncio.wait_for(picker.asked.wait(), timeout=2)
        await asyncio.wait_for(_summarised(runtime, "1.0-moved", BROWSING), 1)
    finally:
        picker.release.set()
        await checking

    # The first answer (level 1, for the old summary) was dropped; the same pass then checked
    # the new summary, which matches nothing.
    assert len(picker.inner.prompts) == 2
    assert "puts it back on the shelf" in picker.inner.prompts[1]
    assert (await _alert(admin, "1.0-moved"))["rule_level"] == 0


async def test_a_new_summary_more_than_a_day_later_is_checked_again(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-old")
    await check_pending(runtime.session, _picker(), runtime.events)
    await _set(
        runtime,
        "1.0-old",
        "summarised_at = now() - interval '2 days', summary_changed_at = now() - interval '2 days'",
    )

    await _summarised(runtime, "1.0-old", BROWSING)

    assert await check_pending(runtime.session, _picker(), runtime.events) == 1
    assert (await _alert(admin, "1.0-old"))["rule_level"] == 0


async def test_two_instances_never_check_the_same_alert_twice(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    for index in range(3):
        await _summarised(runtime, f"{index}.0-shared")
    picker = _picker()
    picker.delay_sec = 0.1

    done = await asyncio.gather(
        check_pending(runtime.session, picker, runtime.events),
        check_pending(runtime.session, picker, runtime.events),
    )

    assert sum(done) == 3
    assert len(picker.prompts) == 3


async def test_a_new_summary_is_checked_again_but_a_replay_is_not(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-resummarised")
    picker = _picker()
    await check_pending(runtime.session, picker, runtime.events)

    await _summarised(runtime, "1.0-resummarised")
    assert await check_pending(runtime.session, picker, runtime.events) == 0, "same summary"

    await _summarised(runtime, "1.0-resummarised", BROWSING)
    assert (await _alert(admin, "1.0-resummarised"))["rule_level"] is None
    assert await check_pending(runtime.session, picker, runtime.events) == 1
    assert (await _alert(admin, "1.0-resummarised"))["level"] == 0


async def test_the_review_queue_orders_by_time_when_a_rule_raises_a_flag(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "2.0-newer-calm", BROWSING, start_offset=20)
    await _summarised(runtime, "1.0-pocket")
    await check_pending(runtime.session, _picker(), runtime.events)

    queue = (await admin.get("/queue", params={"since_minutes": 10080})).json()

    assert [a["review_id"] for a in queue] == ["2.0-newer-calm", "1.0-pocket"]
    assert queue[1]["level"] == 1, "the rule flag still raises the alert's effective level"


async def test_rules_written_under_old_system_guidance_are_rebuilt_and_pushed(
    admin: AsyncClient, runtime: Runtime, frigate: FakeFrigateApi
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    async with runtime.session() as session:
        # As after a release that changes the system's fixed prompt part.
        await session.execute(text("UPDATE camera_rules SET prompt = 'old prompt', sha = 'old'"))

    await RuleSync(runtime.session, frigate, runtime.cooldown, 300).run_once(force=True)

    [rules] = (await admin.get("/rules")).json()
    assert rules["prompt"] != "old prompt" and rules["applied"] is True
    assert frigate.rules[("demo", "shop_aisle")][0] == rules["prompt"]


async def test_an_alert_raised_by_its_rules_stays_flagged_and_counts_in_metrics(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-raised")
    await _summarised(runtime, "2.0-browsing", BROWSING, start_offset=20)
    await check_pending(runtime.session, _picker(), runtime.events)

    queue = [a["review_id"] for a in (await admin.get("/queue")).json()]
    assert queue == ["2.0-browsing", "1.0-raised"], "the queue orders by event time"
    await admin.put("/alerts/demo/1.0-raised/verdict", json={"verdict": "suspicious"})
    [site] = (await admin.get("/review-metrics")).json()
    assert (site["ai_flagged"], site["recall"]) == (1, 1.0)


def test_retries_back_off_up_to_a_quarter_hour() -> None:
    assert [retry_delay(n) for n in range(1, 7)] == [60, 120, 240, 480, 900, 900]


async def _next_try_in(runtime: Runtime, review_id: str) -> tuple[float | None, int]:
    async with runtime.session() as session:
        row = (
            await session.execute(
                text(
                    "SELECT EXTRACT(EPOCH FROM rule_next_try_at - now()) AS wait, rule_attempts"
                    " FROM camera_alerts WHERE review_id = :id"
                ),
                {"id": review_id},
            )
        ).one()
    return (None if row.wait is None else float(row.wait)), row.rule_attempts


async def test_a_failure_on_one_alert_puts_it_off(admin: AsyncClient, runtime: Runtime) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-off")
    picker = _picker()
    picker.failing = True

    await check_pending(runtime.session, picker, runtime.events)

    wait, attempts = await _next_try_in(runtime, "1.0-off")
    assert attempts == 1 and wait is not None and 50 < wait <= 60


async def test_a_model_server_outage_uses_up_no_tries(admin: AsyncClient, runtime: Runtime) -> None:
    """An hour without Ollama used to spend all 8 tries of every pending alert."""
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-outage")
    picker = Unreachable()

    for _ in range(MAX_ATTEMPTS + 2):
        assert await check_pending(runtime.session, picker, runtime.events) == 0

    assert await _next_try_in(runtime, "1.0-outage") == (None, 0)
    assert await check_pending(runtime.session, _picker(), runtime.events) == 1


async def test_an_alert_given_up_is_checked_again_after_a_new_summary(
    admin: AsyncClient, runtime: Runtime
) -> None:
    await admin.put("/sites/demo/cameras/shop_aisle/rules", json=RULES)
    await _summarised(runtime, "1.0-retry")
    await _set(runtime, "1.0-retry", f"rule_attempts = {MAX_ATTEMPTS}")

    await _summarised(runtime, "1.0-retry", BROWSING)

    assert await check_pending(runtime.session, _picker(), runtime.events) == 1


class Unreachable(FakeIndicatorPicker):
    async def pick(self, prompt: str, choices: list[str]) -> str:
        raise ModelUnreachableError("connection refused")
