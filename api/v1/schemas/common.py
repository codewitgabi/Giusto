from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer
from pydantic.alias_generators import to_camel


def _iso_utc(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


# Use for every timestamp in a response: 2027-01-04T09:30:00.000Z
UTCDateTime = Annotated[datetime, PlainSerializer(_iso_utc, return_type=str)]


def _plain_decimal(value: Decimal) -> str:
    return format(value, "f")


# Use for every amount of money in a response. It's sent as text, which keeps
# every digit, and never as 0E-9.
Money = Annotated[Decimal, PlainSerializer(_plain_decimal, return_type=str)]


# The largest number the database's columns hold.
MAX_INTEGER = 2_147_483_647

VersionNumber = Annotated[int, Field(ge=1, le=MAX_INTEGER)]


class CamelModel(BaseModel):
    """
    Base for request and response schemas: snake_case in Python, camelCase in
    JSON. Serialise with ``to_data()``.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
        # Errors are logged, and the input can be a prompt or a model answer.
        hide_input_in_errors=True,
        # Responses always include fields that have a default, so say so.
        json_schema_serialization_defaults_required=True,
    )

    def to_data(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, mode="json")
