import re
from typing import Annotated, Self
from urllib.parse import urlsplit

import httpx2
from pydantic import (
    AfterValidator,
    Field,
    SecretStr,
    StringConstraints,
    model_validator,
)

from api.v1.models import Provider
from api.v1.schemas.common import CamelModel, UTCDateTime

ConnectionName = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=50)
]


def _clean_key(key: SecretStr) -> SecretStr:
    """Drop the spaces around a pasted key, and refuse what a header can't hold."""
    value = key.get_secret_value().strip()
    if not value:
        raise ValueError("Enter a key")
    if not all("!" <= character <= "~" for character in value):
        raise ValueError("The key has a space or an invalid character")
    return SecretStr(value)


def _clean_address(address: str) -> str:
    """Return the address without a final slash, if it's only an address."""
    address = address.strip().rstrip("/")
    if not re.fullmatch(r"[!-~]+", address):
        raise ValueError("The address has a space or an invalid character")
    try:
        parts = urlsplit(address)
        valid = parts.scheme in ("http", "https") and parts.hostname
        # Reading the port checks it.
        valid = valid and parts.port != 0
        # Names with parts that are empty or too long fail here, and not later on.
        valid = valid and parts.hostname.encode("idna") and httpx2.URL(address)
    except (ValueError, httpx2.InvalidURL):
        valid = False
    if not valid:
        raise ValueError("Enter an address such as https://api.example.com/v1")
    # These would be saved and shown, and could hold a password or a key.
    if "@" in parts.netloc or "?" in address or "#" in address:
        raise ValueError("The address can't have a password, a query, or a fragment")
    return address


class ConnectionSave(CamelModel):
    provider: Provider
    base_url: (
        Annotated[
            str,
            Field(
                max_length=500,
                description="Only for a custom provider: where its OpenAI-compatible "
                "API is, without /chat/completions.",
                examples=["https://openrouter.ai/api/v1"],
            ),
            AfterValidator(_clean_address),
        ]
        | None
    ) = None
    key: (
        Annotated[SecretStr, Field(max_length=500), AfterValidator(_clean_key)] | None
    ) = None

    @model_validator(mode="after")
    def has_what_its_provider_needs(self) -> Self:
        if self.provider is Provider.CUSTOM:
            if self.base_url is None:
                raise ValueError("A custom provider needs its address in baseUrl")
        elif self.base_url is not None:
            raise ValueError("Only a custom provider can have a baseUrl")
        elif self.key is None:
            raise ValueError("This provider needs a key")
        return self


class ConnectionOut(CamelModel):
    """Says whether a key is saved. No response ever holds any part of it."""

    name: str
    provider: Provider
    base_url: str | None
    has_key: bool
    saved_at: UTCDateTime
