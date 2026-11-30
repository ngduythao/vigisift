import logging
from datetime import datetime
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vigisift.domain.usage import PRICES_PER_MTOK, LlmUsage, cost_usd

log = logging.getLogger(__name__)
_unpriced: set[str] = set()


async def record_call(session: AsyncSession, purpose: str, usage: LlmUsage) -> Decimal:
    cost = cost_usd(usage)
    local = usage.model.startswith("ollama:")
    if usage.model not in PRICES_PER_MTOK and not local and usage.model not in _unpriced:
        _unpriced.add(usage.model)
        log.warning("no price for %s: its calls are recorded at $0", usage.model)
    if usage.estimated:
        purpose = f"{purpose}-estimate"
    await session.execute(
        text(
            "INSERT INTO llm_calls (purpose, model, input_tokens, output_tokens,"
            " cache_read_tokens, cache_write_tokens, cost_usd)"
            " VALUES (:purpose, :model, :input, :output, :read, :write, :cost)"
        ),
        {
            "purpose": purpose,
            "model": usage.model,
            "input": usage.input_tokens,
            "output": usage.output_tokens,
            "read": usage.cache_read_tokens,
            "write": usage.cache_write_tokens,
            "cost": cost,
        },
    )
    return cost


async def delete_older_than(session: AsyncSession, cutoff: datetime, limit: int) -> int:
    result = await session.execute(
        text(
            "DELETE FROM llm_calls WHERE id IN"
            " (SELECT id FROM llm_calls WHERE created_at < :cutoff LIMIT :limit)"
        ),
        {"cutoff": cutoff, "limit": limit},
    )
    return int(result.rowcount)  # type: ignore[attr-defined]
