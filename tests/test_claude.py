"""The Claude catalogue names models, prices their tokens and costs a whole response."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from service_toolkit.claude import (
    ALIASES,
    FALLBACK_BETA,
    MODELS,
    Tokens,
    cost_usd,
    find,
    message_cost,
    resolve,
)


@dataclass
class _Breakdown:
    ephemeral_5m_input_tokens: int = 0
    ephemeral_1h_input_tokens: int = 0


@dataclass
class _Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_creation: _Breakdown | None = None
    iterations: list[_Iteration] | None = None
    service_tier: str | None = None
    speed: str | None = None
    inference_geo: str | None = None


@dataclass
class _Iteration:
    type: str
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_creation: _Breakdown | None = None


@dataclass
class _Message:
    model: str
    usage: _Usage = field(default_factory=_Usage)


M = 1_000_000


def test_aliases_name_the_current_model_of_each_tier() -> None:
    assert ALIASES["haiku"] == "claude-haiku-5-5"
    assert ALIASES["sonnet"] == "claude-sonnet-5-5"
    assert ALIASES["opus"] == "claude-opus-5-5"
    assert all(target in MODELS for target in ALIASES.values())


def test_find_reads_aliases_and_ids_case_insensitively() -> None:
    assert find(" Sonnet ") is MODELS["claude-sonnet-5-5"]
    assert find("CLAUDE-OPUS-5-5") is MODELS["claude-opus-5-5"]


def test_a_suffixed_id_keeps_its_id_and_takes_its_family_not_a_shorter_one() -> None:
    found = find("claude-opus-5-5-20261101")
    assert found is not None
    assert found.id == "claude-opus-5-5-20261101"
    assert found.price == MODELS["claude-opus-5-5"].price
    assert find("claude-opus-5") is MODELS["claude-opus-5"]


def test_an_unknown_claude_id_passes_through_without_a_price() -> None:
    found = find("claude-sonnet-9")
    assert found is not None
    assert found.id == "claude-sonnet-9"
    assert found.price is None
    assert not found.fallback


def test_find_rejects_what_is_not_a_claude_model() -> None:
    assert find(None) is None
    assert find("") is None
    assert find("llama3.2:3b") is None


def test_resolve_falls_back_to_the_default_and_refuses_an_unusable_one() -> None:
    assert resolve(None).id == "claude-sonnet-5-5"
    assert resolve("gpt", "haiku").id == "claude-haiku-5-5"
    with pytest.raises(LookupError):
        resolve(None, "llama")


def test_server_side_fallback_is_offered_only_where_the_api_accepts_it() -> None:
    assert FALLBACK_BETA == "server-side-fallback-2026-07-01"
    assert MODELS["claude-sonnet-5-5"].fallback
    assert MODELS["claude-opus-5-5"].fallback
    assert MODELS["claude-fable-5-2"].fallback
    assert not MODELS["claude-haiku-5-5"].fallback
    assert not MODELS["claude-sonnet-5"].fallback


def test_cost_prices_each_kind_of_token() -> None:
    assert cost_usd(Tokens(input=M, output=M), "claude-sonnet-5-5") == 12.0
    assert cost_usd(Tokens(input=M, cache_read=M), "opus") == 4.2
    assert (
        cost_usd(Tokens(cache_write_5m=M, cache_write_1h=M), "claude-sonnet-5-5") == 6.5
    )
    assert cost_usd(Tokens(output=M), "claude-haiku-5-5") == 0.5


def test_haiku_charges_its_long_prompt_rate_over_100k_prompt_tokens() -> None:
    short = Tokens(input=60_000, cache_read=40_000, output=1_000)
    long = Tokens(input=60_000, cache_read=40_001, output=1_000)
    assert cost_usd(short, "haiku") == pytest.approx(
        (60_000 * 0.10 + 40_000 * 0.01 + 1_000 * 0.50) / M, abs=1e-6
    )
    assert cost_usd(long, "haiku") == pytest.approx(
        (60_000 * 0.50 + 40_001 * 0.05 + 1_000 * 2.50) / M, abs=1e-6
    )


def test_cost_of_an_unpriced_model_is_unknown() -> None:
    assert cost_usd(Tokens(input=M), "claude-sonnet-9") is None
    assert cost_usd(Tokens(input=M), "llama") is None


def test_tokens_split_cache_writes_by_ttl() -> None:
    usage = _Usage(
        input_tokens=10,
        output_tokens=5,
        cache_read_input_tokens=None,
        cache_creation_input_tokens=30,
        cache_creation=_Breakdown(
            ephemeral_5m_input_tokens=10, ephemeral_1h_input_tokens=20
        ),
    )
    assert Tokens.of(usage) == Tokens(
        input=10, output=5, cache_read=0, cache_write_5m=10, cache_write_1h=20
    )
    assert Tokens.of(_Usage(cache_creation_input_tokens=7)).cache_write_5m == 7


def test_message_cost_without_fallback_prices_the_top_level_counts() -> None:
    message = _Message("claude-sonnet-5-5", _Usage(input_tokens=M, output_tokens=M))
    assert message_cost(message) == 12.0


def test_message_cost_adds_compaction_which_the_top_level_leaves_out() -> None:
    usage = _Usage(
        input_tokens=M,
        iterations=[
            _Iteration("compaction", input_tokens=M),
            _Iteration("message", "claude-sonnet-5-5", input_tokens=M),
        ],
    )
    assert message_cost(_Message("claude-sonnet-5-5", usage)) == 4.0


def test_message_cost_with_fallback_bills_every_attempt_at_its_own_model() -> None:
    usage = _Usage(
        input_tokens=M,
        output_tokens=M,
        iterations=[
            _Iteration("message", "claude-opus-5-5", input_tokens=M),
            _Iteration(
                "fallback_message", "claude-opus-5", input_tokens=M, output_tokens=M
            ),
        ],
    )
    assert message_cost(_Message("claude-opus-5", usage)) == 4.0 + 30.0


def test_message_cost_applies_batch_fast_and_us_geo_pricing() -> None:
    assert (
        message_cost(_Message("opus", _Usage(input_tokens=M, service_tier="batch")))
        == 2.0
    )
    assert message_cost(_Message("opus", _Usage(input_tokens=M, speed="fast"))) == 8.0
    assert (
        message_cost(_Message("opus", _Usage(input_tokens=M, inference_geo="us")))
        == 4.4
    )


def test_message_cost_is_unknown_when_any_attempt_is_unpriced() -> None:
    usage = _Usage(
        iterations=[_Iteration("fallback_message", "claude-new-1", input_tokens=1)]
    )
    assert message_cost(_Message("claude-sonnet-5-5", usage)) is None
