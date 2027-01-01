"""
Writes the providers' recent models, and the settings each accepts, to the file the
API lists them from. Calls no provider. Run it after updating ``pydantic-ai-slim``::

    uv run python -m scripts.export_models
"""

import asyncio
import json
import warnings
from dataclasses import asdict

from api.v1.models import Provider
from api.v1.services.providers.prices import MODELS_FILE, is_for_text


async def render_models() -> str:
    from api.v1.services.providers.adapter import accepted_settings, current_models

    found = {}
    for provider in (Provider.OPENAI, Provider.GEMINI, Provider.ANTHROPIC):
        found[provider.value] = {
            name: asdict(settings)
            for name in filter(is_for_text, current_models(provider))
            if (settings := await accepted_settings(provider, name))
        }
    return json.dumps(found, indent=2) + "\n"


if __name__ == "__main__":
    # The library warns about each setting that a model doesn't accept.
    warnings.simplefilter("ignore")
    MODELS_FILE.write_text(asyncio.run(render_models()), encoding="utf-8", newline="\n")
    print(f"Wrote {MODELS_FILE.name}")
