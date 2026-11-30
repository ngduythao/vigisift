import re
from typing import Any

from vigisift.domain.usage import LlmUsage

# Refusal categories billed even when the model declined before any output (Anthropic's
# "Refusals and fallback" docs, "How refusals are billed"); the others aren't.
_BILLED_REFUSALS = frozenset({"bio", "frontier_llm", "reasoning_extraction"})


def usage_from_anthropic(
    requested: str, served: str, usage: Any, refusals: list[str | None] | None = None
) -> tuple[LlmUsage, ...]:
    """Read `response.usage` from the Anthropic SDK, one entry per model that ran.

    With a server-side fallback, `usage.iterations` lists every attempt and top-level usage
    covers only the attempt that produced the message, so the iterations are the bill: each at
    its own model's price (a declined `message` entry without a model is the requested one),
    and a decline before any output only when its category is billed. `refusals` are the
    categories of the turn's `fallback` blocks, in order.
    """
    iterations = getattr(usage, "iterations", None) or []
    if not iterations:
        return (_one(served, usage),)
    categories = iter(refusals or [])
    hops = []
    for hop in iterations:
        declined = hop.type == "message" and not int(hop.output_tokens or 0)
        if declined and next(categories, None) not in _BILLED_REFUSALS:
            continue
        default = requested if hop.type == "message" else served
        hops.append(_one(canonical_model(getattr(hop, "model", None) or default), hop))
    return tuple(hops)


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
