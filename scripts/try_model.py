"""
Makes one real call to a model, which costs a little. It asks for the key, and
neither shows nor saves it::

    uv run python -m scripts.try_model openai gpt-6-luna
    uv run python -m scripts.try_model gemini gemini-3.8-flash --reasoning low
    uv run python -m scripts.try_model custom llama4 --address http://localhost:11434/v1

A custom address on your own machine needs ``ALLOW_PRIVATE_ADDRESSES=true``.
"""

import argparse
import asyncio
import sys
from getpass import getpass

from api.v1.models import Provider
from api.v1.services.providers import (
    Access,
    Message,
    ModelCall,
    ModelSettings,
    ProviderError,
    Reasoning,
    prices,
    provider_service,
)


async def main(call: ModelCall, access: Access) -> None:
    try:
        answer = await provider_service.call(call, access)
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
    known = prices.find_model(access.provider, access.base_url, call.model)
    if known and answer.tokens:
        print(f"Cost:    ${known.price.cost(answer.tokens):f}")
    else:
        print("Cost:    unknown")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Make one real call to a model.")
    parser.add_argument("provider", type=Provider, choices=list(Provider))
    parser.add_argument("model")
    parser.add_argument("--address", help="only for a custom provider")
    parser.add_argument("--prompt", default="Say hello in five words.")
    parser.add_argument("--max-output-tokens", type=int, default=1000)
    parser.add_argument("--temperature", type=float)
    parser.add_argument("--reasoning", type=Reasoning, choices=list(Reasoning))
    args = parser.parse_args()
    custom = args.provider is Provider.CUSTOM
    if custom != bool(args.address):
        parser.error("--address goes with the custom provider, which needs it")
    model_call = ModelCall(
        model=args.model,
        messages=[Message(role="user", content=args.prompt)],
        settings=ModelSettings(
            max_output_tokens=args.max_output_tokens,
            temperature=args.temperature,
            reasoning=args.reasoning,
        ),
    )
    api_key = getpass("Key, or nothing if it needs none: " if custom else "Key: ")
    if not api_key.strip() and not custom:
        sys.exit("No key given")
    asyncio.run(
        main(model_call, Access(args.provider, api_key.strip() or None, args.address))
    )
