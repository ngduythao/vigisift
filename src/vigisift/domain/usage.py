from dataclasses import dataclass
from decimal import Decimal

# USD per 1 million tokens, Anthropic's direct API price: input, output, cache read. Cache
# writes (5-minute TTL) cost 1.25 times the input price. Change prices here.
PRICES_PER_MTOK: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    "claude-opus-5-5": (Decimal("4"), Decimal("20"), Decimal("0.20")),
    "claude-opus-5": (Decimal("5"), Decimal("25"), Decimal("0.50")),
    "claude-fable-5-2": (Decimal("8"), Decimal("40"), Decimal("0.20")),
    "claude-fable-5-1": (Decimal("10"), Decimal("50"), Decimal("1")),
    # Server-side fallback targets (a declined request is re-run on one of these).
    "claude-opus-4-8": (Decimal("5"), Decimal("25"), Decimal("0.50")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10"), Decimal("0.10")),
    "claude-sonnet-5": (Decimal("2"), Decimal("10"), Decimal("0.20")),
    "claude-haiku-4-5": (Decimal("1"), Decimal("5"), Decimal("0.10")),
}
_CACHE_WRITE = Decimal("1.25")
_MTOK = Decimal(1_000_000)


@dataclass(frozen=True)
class LlmUsage:
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Worked out by VigiSift (an answer cut off before the provider reported usage).
    estimated: bool = False

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )

    def __add__(self, other: "LlmUsage") -> "LlmUsage":
        return LlmUsage(
            model=self.model if self.model == other.model else f"{self.model}+{other.model}",
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
        )


def cost_usd(usage: LlmUsage) -> Decimal:
    """One call's cost. An unknown model costs 0: tokens stay right, only the price is missing."""
    price = PRICES_PER_MTOK.get(usage.model)
    if price is None:
        return Decimal(0)
    input_price, output_price, cache_read_price = price
    return (
        (usage.input_tokens + usage.cache_write_tokens * _CACHE_WRITE) * input_price
        + usage.cache_read_tokens * cache_read_price
        + usage.output_tokens * output_price
    ) / _MTOK
