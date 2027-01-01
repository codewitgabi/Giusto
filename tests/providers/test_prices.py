"""Costs are checked against prices worked out by hand, not a live price list."""

from decimal import Decimal

import pytest
from genai_prices import types as library

from api.v1.models import Provider
from api.v1.services.providers import Reasoning, Tokens, prices
from api.v1.services.providers.adapter import accepted_settings
from scripts.export_models import render_models


def _model(**rates) -> prices.PricedModel | None:
    return prices._priced(
        library.ModelInfo(
            id="m",
            match=library.ClauseEquals(equals="m"),
            prices=library.ModelPrice(
                **{
                    name: (
                        rate
                        if isinstance(rate, library.TieredPrices)
                        else Decimal(rate)
                    )
                    for name, rate in rates.items()
                }
            ),
        )
    )


def test_cached_tokens_have_their_own_prices():
    price = _model(
        input_mtok=2, output_mtok=10, cache_read_mtok="0.2", cache_write_mtok="2.5"
    ).price
    tokens = Tokens(
        input=1000, output=100, cache_read=400, cache_write=100, reasoning=60
    )
    # 500 × 2 + 400 × 0.2 + 100 × 2.5 + 100 × 10, for a million each. Reasoning is
    # already in the output.
    assert price.cost(tokens) == Decimal("0.00233")


def test_a_long_prompt_has_other_prices():
    def tiered(base: int, above: int) -> library.TieredPrices:
        return library.TieredPrices(
            base=Decimal(base), tiers=[library.Tier(start=1000, price=Decimal(above))]
        )

    price = _model(input_mtok=tiered(1, 2), output_mtok=tiered(4, 6)).price
    assert price.input_usd_per_million == 1
    assert price.changes_above_input_tokens == 1000
    assert price.cost(Tokens(input=1000, output=10)) == Decimal("0.00104")
    assert price.cost(Tokens(input=1001, output=10)) == Decimal("0.002062")


def test_a_model_without_a_full_price_has_none():
    assert _model() is None
    assert _model(input_mtok=1) is None
    assert _model(input_mtok=1, output_mtok=1, requests_kcount=5) is None


def test_odd_token_counts_never_cost_less_than_nothing():
    """A custom service can report anything."""
    price = prices.own_price(Decimal(1), Decimal(1))
    assert price.cost(Tokens(input=-5, output=-5)) == 0
    odd = Tokens(input=1000, output=0, cache_read=5000, cache_write=5000)
    assert price.cost(odd) == Decimal("0.001")


async def test_the_saved_models_are_up_to_date():
    saved = prices.MODELS_FILE.read_text(encoding="utf-8")
    assert (
        saved == await render_models()
    ), "Run `uv run python -m scripts.export_models` after updating the library"


@pytest.mark.parametrize(
    "provider", [Provider.OPENAI, Provider.GEMINI, Provider.ANTHROPIC]
)
def test_recent_models_are_listed_with_prices(provider):
    models = prices.all_models(provider, None)
    assert len(models) >= 5
    assert all(model.settings for model in models)


@pytest.mark.parametrize(
    "provider, model, sampling, needs_no_reasoning, levels",
    [
        (Provider.OPENAI, "gpt-4.1", True, False, ""),
        (Provider.OPENAI, "gpt-5", False, False, "minimal low medium high"),
        (Provider.OPENAI, "gpt-5.5", True, True, "none low medium high xhigh"),
        (
            Provider.GEMINI,
            "gemini-3-flash-preview",
            True,
            False,
            "minimal low medium high",
        ),
        (Provider.GEMINI, "gemini-3.8-flash", False, False, "low medium high"),
        (Provider.ANTHROPIC, "claude-opus-4-5", True, True, "none low medium high"),
        (
            Provider.ANTHROPIC,
            "claude-opus-5-6",
            False,
            False,
            "low medium high xhigh max",
        ),
    ],
)
async def test_what_each_model_accepts(
    provider, model, sampling, needs_no_reasoning, levels
):
    accepted = await accepted_settings(provider, model)
    assert accepted.temperature is accepted.top_p is sampling
    assert accepted.sampling_needs_no_reasoning is needs_no_reasoning
    assert accepted.reasoning == tuple(Reasoning(level) for level in levels.split())
