"""Where each provider is, and whether it accepts a key."""

import asyncio
import json
from dataclasses import dataclass, field

import httpx2

from api.v1.models import Provider
from api.v1.services.providers.network import AddressNotAllowed
from api.v1.services.providers.shapes import ErrorCode, ProviderError

# Where it's lower than the highest that our own settings allow.
MAX_TEMPERATURES = {Provider.ANTHROPIC: 1}

BASE_URLS = {
    Provider.OPENAI: "https://api.openai.com/v1",
    Provider.GEMINI: "https://generativelanguage.googleapis.com",
    Provider.ANTHROPIC: "https://api.anthropic.com",
}

CHECK_SECONDS = 10
# Enough for an error. A list of models can be far longer.
CHECK_BYTES = 20_000


@dataclass(frozen=True, slots=True)
class Access:
    """What's needed to call a provider. Made for one call, and never saved."""

    provider: Provider
    key: str | None = field(repr=False)
    # Only for a custom provider.
    base_url: str | None = None

    def header(self) -> tuple[str, str] | None:
        """The header that holds the key, and its value."""
        if self.key is None:
            return None
        if self.provider is Provider.GEMINI:
            return "x-goog-api-key", self.key
        return "authorization", f"Bearer {self.key}"


_MODEL_LISTS = {
    Provider.OPENAI: "/models",
    Provider.GEMINI: "/v1beta/models?pageSize=1",
    Provider.ANTHROPIC: "/v1/models?limit=1",
    Provider.CUSTOM: "/models",
}


async def check_key(access: Access, http: httpx2.AsyncClient) -> None:
    """
    Ask for the provider's list of models, which is free. Raises ``ProviderError``
    if the key is wrong or the address isn't allowed, and not for other problems,
    which may pass or say nothing about the key.
    """
    url = (access.base_url or BASE_URLS[access.provider]) + _MODEL_LISTS[
        access.provider
    ]
    headers = dict([access.header()] if access.header() else [])
    if access.provider is Provider.ANTHROPIC:
        headers["anthropic-version"] = "2023-06-01"
    body = b""
    try:
        async with (
            asyncio.timeout(CHECK_SECONDS),
            http.stream("GET", url, headers=headers) as response,
        ):
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > CHECK_BYTES:
                    break
    except AddressNotAllowed:
        raise ProviderError(ErrorCode.ADDRESS_NOT_ALLOWED) from None
    except (httpx2.HTTPError, TimeoutError):
        return
    if _refuses_key(access.provider, response.status_code, body):
        raise ProviderError(ErrorCode.KEY_REFUSED, status=response.status_code)


def _refuses_key(provider: Provider, status: int, body: bytes) -> bool:
    match provider:
        case Provider.OPENAI:
            # A key that may only call some models also gets a 401 here.
            return status == 401 and _error(body).get("code") == "invalid_api_key"
        case Provider.GEMINI:
            return status == 401 or (status == 400 and b"API_KEY_INVALID" in body)
        case _:
            return status == 401


def _error(body: bytes) -> dict:
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return {}
    return error if isinstance(error, dict) else {}
