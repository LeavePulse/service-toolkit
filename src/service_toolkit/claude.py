"""Claude model catalogue: aliases, prices, refusal fallbacks and the cost of a response.

Needs no SDK: a response from ``anthropic`` (``Message`` or ``BetaMessage``) is read
structurally, so a service that only stores token counts can price them too.

Prices are USD per million tokens, Claude API first-party rates, from
https://platform.claude.com/docs/en/about-claude/pricing as of 2026-12-15. Keep them in
step with that page. Bedrock and Vertex set their own prices.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

__all__ = [
    "ALIASES",
    "BATCH_FACTOR",
    "FALLBACK_BETA",
    "FAST_FACTOR",
    "MODELS",
    "US_GEO_FACTOR",
    "ClaudeModel",
    "Price",
    "Tokens",
    "cost_usd",
    "find",
    "message_cost",
    "resolve",
]

FALLBACK_BETA = "server-side-fallback-2026-07-01"
"""Beta header for server-side refusal fallback (``fallbacks: "default"`` or a model list)."""

MTOK = 1_000_000
BATCH_FACTOR = 0.5
FAST_FACTOR = 2.0
US_GEO_FACTOR = 1.1


@dataclass(frozen=True, slots=True)
class Price:
    """USD per million tokens for each kind of token a request is billed for."""

    input: float
    output: float
    cache_read: float
    cache_write_5m: float
    cache_write_1h: float


@dataclass(frozen=True, slots=True)
class ClaudeModel:
    """A model id with what it costs and whether it takes server-side refusal fallback.

    ``price`` is ``None`` for an id the catalogue does not know: it is passed to the API
    as is, but its cost cannot be computed. ``long_price`` applies to a request whose
    prompt (input, cache reads and cache writes together) is over ``long_above`` tokens.
    """

    id: str
    price: Price | None
    fallback: bool = False
    long_price: Price | None = None
    long_above: int = 0


def _price(input: float, output: float, cache_read: float) -> Price:
    return Price(input, output, cache_read, input * 1.25, input * 2)


_CATALOGUE = (
    ClaudeModel("claude-fable-5-2", _price(8, 40, 0.20), fallback=True),
    ClaudeModel("claude-mythos-5-2", _price(8, 40, 0.20)),
    ClaudeModel("claude-fable-5-1", _price(10, 50, 0.25), fallback=True),
    ClaudeModel("claude-mythos-5-1", _price(10, 50, 0.25)),
    ClaudeModel("claude-fable-5", _price(10, 50, 1.0), fallback=True),
    ClaudeModel("claude-mythos-5", _price(10, 50, 1.0)),
    ClaudeModel("claude-opus-5-5", _price(4, 20, 0.20), fallback=True),
    ClaudeModel("claude-opus-5", _price(5, 25, 0.50), fallback=True),
    ClaudeModel("claude-opus-4-8", _price(5, 25, 0.50)),
    ClaudeModel("claude-opus-4-7", _price(5, 25, 0.50)),
    ClaudeModel("claude-opus-4-6", _price(5, 25, 0.50)),
    ClaudeModel("claude-opus-4-5", _price(5, 25, 0.50)),
    ClaudeModel("claude-sonnet-5-5", _price(2, 10, 0.10), fallback=True),
    ClaudeModel("claude-sonnet-5", _price(2, 10, 0.20)),
    ClaudeModel("claude-sonnet-4-6", _price(3, 15, 0.30)),
    ClaudeModel(
        "claude-haiku-5-5",
        _price(0.10, 0.50, 0.01),
        long_price=_price(0.50, 2.50, 0.05),
        long_above=100_000,
    ),
    ClaudeModel("claude-haiku-4-5", _price(1, 5, 0.10)),
)

MODELS: Mapping[str, ClaudeModel] = {model.id: model for model in _CATALOGUE}
"""Known models by exact id."""

ALIASES: Mapping[str, str] = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
    "fable": "claude-fable-5-2",
}
"""Short names for the current model of each tier."""


def _known(model_id: str) -> ClaudeModel | None:
    # The longest catalogue id the given id starts with, so a dated or suffixed id
    # ("claude-opus-5-5-20261101") takes its family's price and "claude-opus-5-5"
    # is never mistaken for "claude-opus-5".
    found = MODELS.get(model_id)
    if found is not None:
        return found
    matches = [
        m
        for m in _CATALOGUE
        if model_id.startswith(m.id + "-") or model_id.startswith(m.id + "[")
    ]
    return max(matches, key=lambda m: len(m.id), default=None)


def find(name: str | None) -> ClaudeModel | None:
    """The model an alias or id names, or ``None`` when it names no Claude model.

    Aliases and ids are case-insensitive. An id the catalogue does not know but that
    starts with ``claude-`` passes through with no price; a known family's dated or
    suffixed id keeps its id and takes the family's price and fallback support.
    """
    wanted = (name or "").strip().lower()
    if not wanted:
        return None
    if wanted in ALIASES:
        return MODELS[ALIASES[wanted]]
    known = _known(wanted)
    if known is not None:
        return known if known.id == wanted else replace(known, id=wanted)
    if wanted.startswith("claude-"):
        return ClaudeModel(wanted, None)
    return None


def resolve(name: str | None, default: str = "sonnet") -> ClaudeModel:
    """Like :func:`find`, falling back to ``default``; an unusable default raises ``LookupError``."""
    found = find(name) or find(default)
    if found is None:
        raise LookupError(f"not a Claude model: {default!r}")
    return found


class CacheCreation(Protocol):
    @property
    def ephemeral_5m_input_tokens(self) -> int: ...

    @property
    def ephemeral_1h_input_tokens(self) -> int: ...


class Usage(Protocol):
    """The token counts of an SDK ``Usage``, ``BetaUsage`` or one of its iterations."""

    @property
    def input_tokens(self) -> int: ...

    @property
    def output_tokens(self) -> int: ...

    @property
    def cache_read_input_tokens(self) -> int | None: ...

    @property
    def cache_creation_input_tokens(self) -> int | None: ...

    @property
    def cache_creation(self) -> CacheCreation | None: ...


class Message(Protocol):
    @property
    def model(self) -> str: ...

    @property
    def usage(self) -> Usage: ...


@dataclass(frozen=True, slots=True)
class Tokens:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0

    @property
    def cache_write(self) -> int:
        return self.cache_write_5m + self.cache_write_1h

    @property
    def prompt(self) -> int:
        return self.input + self.cache_read + self.cache_write

    @classmethod
    def of(cls, usage: Usage) -> Tokens:
        """Token counts of one usage object; cache writes without a TTL breakdown count as 5-minute."""
        written = usage.cache_creation_input_tokens or 0
        breakdown = usage.cache_creation
        hour = (
            min(written, breakdown.ephemeral_1h_input_tokens)
            if breakdown is not None
            else 0
        )
        return cls(
            input=usage.input_tokens,
            output=usage.output_tokens,
            cache_read=usage.cache_read_input_tokens or 0,
            cache_write_5m=written - hour,
            cache_write_1h=hour,
        )


def cost_usd(
    tokens: Tokens, model: str | ClaudeModel, factor: float = 1.0
) -> float | None:
    """USD for ``tokens`` at ``model``'s prices times ``factor``; ``None`` for an unpriced model."""
    found = find(model) if isinstance(model, str) else model
    if found is None or found.price is None:
        return None
    price = found.price
    if found.long_price is not None and tokens.prompt > found.long_above:
        price = found.long_price
    total = (
        tokens.input * price.input
        + tokens.output * price.output
        + tokens.cache_read * price.cache_read
        + tokens.cache_write_5m * price.cache_write_5m
        + tokens.cache_write_1h * price.cache_write_1h
    )
    return round(total * factor / MTOK, 6)


def _factor(usage: Usage) -> float:
    factor = 1.0
    if getattr(usage, "service_tier", None) == "batch":
        factor *= BATCH_FACTOR
    if getattr(usage, "speed", None) == "fast":
        factor *= FAST_FACTOR
    if getattr(usage, "inference_geo", None) == "us":
        factor *= US_GEO_FACTOR
    return factor


_OUTSIDE_TOP_LEVEL = frozenset({"compaction", "advisor_message"})


def message_cost(message: Message) -> float | None:
    """USD a response was billed, or ``None`` when one of its models has no price.

    With server-side fallback, ``usage.iterations`` holds every attempt, each billed at
    its own model's rates, and the top-level counts cover only the serving attempt, so
    the attempts are summed. Without fallback the top-level counts are priced at the
    response's model and compaction and advisor iterations, which the top level leaves
    out, are added. A refusal before any output is billed only in some categories; it
    is counted here either way, so the result never undercounts a budget.
    """
    usage = message.usage
    entries: Sequence[Usage] = getattr(usage, "iterations", None) or ()
    if any(getattr(entry, "type", None) == "fallback_message" for entry in entries):
        parts = list(entries)
    else:
        parts = [
            usage,
            *(e for e in entries if getattr(e, "type", None) in _OUTSIDE_TOP_LEVEL),
        ]
    factor = _factor(usage)
    total = 0.0
    for part in parts:
        model = getattr(part, "model", None) if part is not usage else None
        cost = cost_usd(Tokens.of(part), model or message.model, factor)
        if cost is None:
            return None
        total += cost
    return round(total, 6)
