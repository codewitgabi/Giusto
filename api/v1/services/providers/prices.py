"""
What models cost, and the ones to suggest. Known prices come with the ``genai-prices`` package, and change
only when it's updated. It takes a while to load, so call these in a thread.
"""

import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from api.v1.models import Provider
from api.v1.services.providers.access import MAX_TEMPERATURES
from api.v1.services.providers.shapes import (
    AcceptedSettings,
    ModelSettings,
    Reasoning,
    RefusedSetting,
    Tokens,
)

if TYPE_CHECKING:
    from genai_prices import types as library

_NAMES = {
    Provider.OPENAI: "openai",
    Provider.GEMINI: "google",
    Provider.ANTHROPIC: "anthropic",
}

# The providers' recent models and what each accepts, from
# ``scripts.export_models``. Finding it out takes many seconds.
MODELS_FILE = Path(__file__).with_name("models.json")

# Models that don't answer a prompt with text, which the price list doesn't say.
_OTHER_KINDS = re.compile(
    r"(?<![a-z])(audio|banana|embed|image|live|realtime|transcribe|tts|whisper)"
    r"(?![a-z])"
)

# As results save it.
_SMALLEST_COST = Decimal("0.000000001")


@dataclass(frozen=True, slots=True)
class Price:
    """A model's price now. Some change with the date, so don't keep it for long."""

    input_usd_per_million: Decimal
    output_usd_per_million: Decimal
    # A call with more input tokens than this has other prices, for all its tokens.
    changes_above_input_tokens: int | None
    _rates: "library.ModelPrice" = field(repr=False)

    def cost(self, tokens: Tokens) -> Decimal:
        """Return what a call cost, in US dollars."""
        from genai_prices import Usage

        # A custom service can report anything, such as more cached than sent.
        sent = max(tokens.input, 0)
        cache_read = min(max(tokens.cache_read, 0), sent)
        usage = Usage(
            input_tokens=sent,
            cache_read_tokens=cache_read,
            cache_write_tokens=min(max(tokens.cache_write, 0), sent - cache_read),
            output_tokens=max(tokens.output, 0),
        )
        total = self._rates.calc_price(usage)["total_price"]
        return total.quantize(_SMALLEST_COST)


@dataclass(frozen=True, slots=True)
class PricedModel:
    id: str
    name: str | None
    context_window: int | None
    price: Price
    # None if only the provider knows.
    settings: AcceptedSettings | None = None


def own_price(input_usd_per_million: Decimal, output_usd_per_million: Decimal) -> Price:
    """A price that a project entered. Cached tokens cost the same as the others."""
    from genai_prices import types as library

    rates = library.ModelPrice(
        input_mtok=input_usd_per_million, output_mtok=output_usd_per_million
    )
    return Price(input_usd_per_million, output_usd_per_million, None, rates)


def find_model(
    provider: Provider, base_url: str | None, model: str
) -> PricedModel | None:
    """Return a model with its known price, or None if the price isn't known."""
    from genai_prices import data_snapshot

    seller = _seller(provider, base_url)
    if seller is None:
        return None
    found = seller.find_model(
        model.lower(), all_providers=data_snapshot.get_snapshot().providers
    )
    return _priced(found) if found else None


def is_for_text(name: str) -> bool:
    """Whether to suggest a model. Any other can still be called by its name."""
    return not _OTHER_KINDS.search(name.lower())


def all_models(provider: Provider, base_url: str | None) -> list[PricedModel]:
    """Return the models that a provider sells by the token, for text."""
    if provider is not Provider.CUSTOM:
        return _recent_models(provider)
    seller = _seller(provider, base_url)
    if seller is None:
        return []
    priced = [
        _priced(model)
        for model in seller.models
        if not model.deprecated and is_for_text(model.id)
    ]
    return sorted((model for model in priced if model), key=lambda model: model.id)


def find_refused(
    provider: Provider, model: str, settings: ModelSettings
) -> RefusedSetting | None:
    """
    Return a setting that a call would refuse, if there's one. For a model that
    isn't known, its provider decides when it's called.
    """
    accepted = _accepted_settings().get(provider, {}).get(model)
    refused = accepted.find_refused(settings) if accepted else None
    highest = MAX_TEMPERATURES.get(provider)
    if not refused and highest and (settings.temperature or 0) > highest:
        return RefusedSetting("temperature", f"accepts at most {highest}")
    return refused


def _recent_models(provider: Provider) -> list[PricedModel]:
    models = []
    for name, settings in _accepted_settings()[provider].items():
        model = find_model(provider, None, name)
        if model:
            models.append(replace(model, id=name, settings=settings))
    return models


@cache
def _accepted_settings() -> dict[str, dict[str, AcceptedSettings]]:
    saved = json.loads(MODELS_FILE.read_text(encoding="utf-8"))
    return {
        provider: {
            name: AcceptedSettings(
                **{
                    **settings,
                    "reasoning": tuple(Reasoning(r) for r in settings["reasoning"]),
                }
            )
            for name, settings in models.items()
        }
        for provider, models in saved.items()
    }


def _seller(provider: Provider, base_url: str | None) -> "library.Provider | None":
    from genai_prices import data_snapshot

    try:
        # A custom service is known by its address.
        return data_snapshot.get_snapshot().find_provider(
            None, _NAMES.get(provider), base_url
        )
    except LookupError:
        return None


def _priced(model: "library.ModelInfo") -> PricedModel | None:
    from genai_prices import types as library

    if not model.prices:
        return None
    rates = model.get_prices(datetime.now(timezone.utc))
    # The library would count what has no price as free, and we don't count requests.
    if rates.input_mtok is None or rates.output_mtok is None or rates.requests_kcount:
        return None
    if rates.output_image_mtok is not None or rates.output_audio_mtok is not None:
        return None
    limits = [
        tier.start
        for rate in (rates.input_mtok, rates.output_mtok)
        if isinstance(rate, library.TieredPrices)
        for tier in rate.tiers
    ]

    def base(rate: "Decimal | library.TieredPrices") -> Decimal:
        return rate.base if isinstance(rate, library.TieredPrices) else rate

    price = Price(
        base(rates.input_mtok),
        base(rates.output_mtok),
        min(limits, default=None),
        rates,
    )
    return PricedModel(model.id, model.name, model.context_window, price)
