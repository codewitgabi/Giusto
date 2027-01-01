import uuid
from typing import Annotated

from pydantic import StringConstraints

from api.v1.schemas.common import CamelModel, UTCDateTime


class ApiKeyCreate(CamelModel):
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]


class ApiKeyOut(CamelModel):
    id: uuid.UUID
    name: str
    # The key's first characters. The rest can't be shown again.
    prefix: str
    created_at: UTCDateTime
    last_used_at: UTCDateTime | None


class ApiKeyCreated(ApiKeyOut):
    # The whole key, which only this response ever holds.
    key: str
