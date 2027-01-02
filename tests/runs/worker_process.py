"""A worker whose provider is a fake, run as its own process so it can be killed."""

import asyncio

import httpx2

import worker
from api.v1.services.providers.service import ProviderService
from tests.providers.replies import openai_reply


async def _reply(request: httpx2.Request) -> httpx2.Response:
    await asyncio.sleep(0.2)
    return httpx2.Response(200, json=openai_reply())


if __name__ == "__main__":
    ProviderService._transport = lambda self: httpx2.MockTransport(_reply)
    asyncio.run(worker.main())
