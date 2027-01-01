"""
Makes one real call to a model, which costs a little. It asks for the key, and
neither shows nor saves it::

    uv run python -m scripts.try_model openai gpt-6-luna
    uv run python -m scripts.try_model gemini gemini-3.8-flash --reasoning low
"""

import argparse
import asyncio
import sys
from getpass import getpass

from api.v1.models import Provider
from api.v1.services.providers import (
    Message,
    ModelCall,
    ModelSettings,
    ProviderError,
    Reasoning,
    provider_service,
)


async def main(call: ModelCall, key: str) -> None:
    try:
        answer = await provider_service.call(call, key)
    except ProviderError as error:
        status = f", status {error.status}" if error.status else ""
        sys.exit(f"{error} ({error.code}{status})")
    finally:
        await provider_service.close()
    print(answer.text)
    print(f"\nModel:   {answer.model}")
    print(f"Stopped: {answer.stop_reason}")
    print(f"Time:    {answer.latency_ms} ms")
    print(f"Tokens:  {answer.tokens or 'not reported'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Make one real call to a model.")
    parser.add_argument("provider", type=Provider, choices=list(Provider))
    parser.add_argument("model")
    parser.add_argument("--prompt", default="Say hello in five words.")
    parser.add_argument("--max-output-tokens", type=int, default=1000)
    parser.add_argument("--temperature", type=float)
    parser.add_argument("--reasoning", type=Reasoning, choices=list(Reasoning))
    args = parser.parse_args()
    model_call = ModelCall(
        provider=args.provider,
        model=args.model,
        messages=[Message(role="user", content=args.prompt)],
        settings=ModelSettings(
            max_output_tokens=args.max_output_tokens,
            temperature=args.temperature,
            reasoning=args.reasoning,
        ),
    )
    api_key = getpass("Key: ").strip()
    if not api_key:
        sys.exit("No key given")
    asyncio.run(main(model_call, api_key))
