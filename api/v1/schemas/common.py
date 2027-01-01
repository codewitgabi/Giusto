from datetime import datetime, timezone
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, PlainSerializer
from pydantic.alias_generators import to_camel


def _iso_utc(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


# Use for every timestamp in a response: 2027-01-04T09:30:00.000Z
UTCDateTime = Annotated[datetime, PlainSerializer(_iso_utc, return_type=str)]


class CamelModel(BaseModel):
    """
    Base for request and response schemas: snake_case in Python, camelCase in
    JSON. Serialise with ``to_data()``.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )

    def to_data(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, mode="json")
