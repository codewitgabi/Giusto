from typing import Annotated

from pydantic import AfterValidator, Field, SecretStr

from api.v1.models import Provider
from api.v1.schemas.common import CamelModel, UTCDateTime


def _clean(key: SecretStr) -> SecretStr:
    """Drop the spaces around a pasted key, and refuse what a header can't hold."""
    value = key.get_secret_value().strip()
    if not value:
        raise ValueError("Enter a key")
    if not all("!" <= character <= "~" for character in value):
        raise ValueError("The key has a space or an invalid character")
    return SecretStr(value)


class ProviderKeySave(CamelModel):
    key: Annotated[SecretStr, Field(max_length=500), AfterValidator(_clean)]


class ProviderKeyOut(CamelModel):
    """Says that a key is saved. No response ever holds any part of it."""

    provider: Provider
    saved_at: UTCDateTime
