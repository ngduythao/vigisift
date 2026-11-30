import re
from typing import Any

from vigisift.domain.usage import LlmUsage


def usage_from_anthropic(model: str, usage: Any) -> tuple[LlmUsage, ...]:
    """Read `response.usage` from the Anthropic SDK, one entry per model that ran.

    With a server-side fallback, `usage.iterations` lists every attempt (the declined one
    included, billed at its own model's rate) and top-level usage covers only the attempt that
    produced the message, so the iterations are the bill. Without one, top-level usage is.
    """
    iterations = getattr(usage, "iterations", None) or []
    if iterations:
        return tuple(
            _one(canonical_model(getattr(hop, "model", None) or model), hop) for hop in iterations
        )
    return (_one(model, usage),)


def _one(model: str, usage: Any) -> LlmUsage:
    """One attempt's tokens. Cache fields can be None."""
    return LlmUsage(
        model=model,
        input_tokens=int(usage.input_tokens or 0),
        output_tokens=int(usage.output_tokens or 0),
        cache_read_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        cache_write_tokens=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
    )


def canonical_model(model: str) -> str:
    """`claude-opus-4-8-20260415` → `claude-opus-4-8`: prices are kept by family name."""
    return re.sub(r"-\d{8}$", "", str(model))
