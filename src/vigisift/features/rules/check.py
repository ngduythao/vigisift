"""Re-check alerts from text, against the camera's rules.

Frigate's VLM describes scenes fairly well but scores very cautiously (see docs/03-eval.md).
VigiSift holds the rules, so it asks one easier question: "which indicator in the
rules does this description match?". The effective level is the higher of the two scores.
"""

import asyncio
import logging

from vigisift.domain.rules import (
    check_prompt,
    from_dict,
    indicator_choices,
    match_level,
    review_report,
)
from vigisift.features.alerts.service import alert_writer
from vigisift.ports.cache import EventBus
from vigisift.ports.llm import ChatUnavailableError, ModelUnreachableError
from vigisift.ports.rule_check import IndicatorPicker
from vigisift.runtime import SessionScope

log = logging.getLogger(__name__)

BATCH = 20
# An alert whose re-check keeps failing is retried after 1, 2, 4, 8, then every 15 minutes,
# and given up after this many tries: one prompt that always times out must neither block the
# alerts behind it nor keep the Ollama that writes Frigate's summaries busy all day.
MAX_ATTEMPTS = 8
_FIRST_RETRY_SEC = 60
_MAX_RETRY_SEC = 15 * 60
# The claim outlives the model's own timeout by this much, so no other instance takes it meanwhile.
_LEASE_MARGIN_SEC = 30


def retry_delay(attempts: int) -> float:
    return float(min(_FIRST_RETRY_SEC * 2 ** (attempts - 1), _MAX_RETRY_SEC))


async def check_pending(
    session: SessionScope,
    picker: IndicatorPicker,
    events: EventBus,
    *,
    limit: int = BATCH,
    model_timeout_sec: float = 60,
) -> int:
    """Re-check up to `limit` waiting alerts. Returns the number whose result was saved.

    Each alert is claimed in its own short transaction, the model is asked with no
    transaction open, and the result is saved only if the summary is still the one the model
    saw. If the model fails on this alert (a timeout, an unusable answer), the alert is put off
    (see `retry_delay`); if the model server is down, the claim is given back without using an
    attempt, so an outage doesn't use up every pending alert's tries. Either way the pass stops.
    """
    checked = 0
    for _ in range(limit):
        async with alert_writer(session, events) as writer:
            row = await writer.claim_check(
                lease_sec=model_timeout_sec + _LEASE_MARGIN_SEC, max_attempts=MAX_ATTEMPTS
            )
        if row is None:
            break
        rules = from_dict(row.rules)
        report = review_report(row.title, row.summary, row.scene, tuple(row.observations or ()))
        try:
            # Bounded here too: the HTTP timeout applies to each read, and a call outliving
            # the lease could be claimed again by another instance.
            async with asyncio.timeout(model_timeout_sec):
                choice = await picker.pick(check_prompt(rules, report), indicator_choices(rules))
        except (ChatUnavailableError, TimeoutError) as error:
            log.warning("can't re-check %s/%s yet: %r", row.site_id, row.review_id, error)
            async with alert_writer(session, events) as writer:
                if isinstance(error, ModelUnreachableError):
                    await writer.release_check(
                        row.site_id, row.review_id, claimed=row.summary_changed_at
                    )
                else:
                    await writer.retry_check_later(
                        row.site_id,
                        row.review_id,
                        claimed=row.summary_changed_at,
                        delay_sec=retry_delay(row.rule_attempts),
                    )
            break
        match = match_level(rules, choice)
        async with alert_writer(session, events) as writer:
            saved = await writer.save_check(
                row.site_id,
                row.review_id,
                level=match.level,
                match=match.indicator,
                sha=row.sha,
                claimed=row.summary_changed_at,
            )
        checked += saved
    return checked
