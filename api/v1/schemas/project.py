import uuid
from typing import Annotated

from pydantic import StringConstraints

from api.v1.schemas.common import CamelModel, UTCDateTime

ProjectName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class ProjectCreate(CamelModel):
    name: ProjectName


class ProjectUpdate(CamelModel):
    name: ProjectName


class ProjectOut(CamelModel):
    id: uuid.UUID
    name: str
    created_at: UTCDateTime
    updated_at: UTCDateTime
