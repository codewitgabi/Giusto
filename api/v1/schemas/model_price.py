import uuid
from decimal import Decimal
from typing import Annotated

from pydantic import Field, StringConstraints

from api.v1.schemas.common import CamelModel, Money, UTCDateTime
from api.v1.schemas.connection import ConnectionName
from api.v1.services.providers import Reasoning

UsdPerMillion = Annotated[
    Decimal,
    Field(
        ge=0,
        le=1_000_000,
        decimal_places=6,
        description="US dollars for a million tokens. 0 if it's free.",
        examples=["0.25"],
    ),
]


class ModelPriceSave(CamelModel):
    connection: ConnectionName
    model: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
        Field(description="Its name as the provider writes it."),
    ]
    input_usd_per_million: UsdPerMillion
    output_usd_per_million: UsdPerMillion


class ModelPriceOut(CamelModel):
    id: uuid.UUID
    connection: str
    model: str
    input_usd_per_million: Money
    output_usd_per_million: Money
    saved_at: UTCDateTime


class AcceptedSettingsOut(CamelModel):
    """Each is checked on its own, so a call can still refuse two together."""

    temperature: bool
    top_p: bool
    sampling_needs_no_reasoning: Annotated[
        bool,
        Field(
            description="Whether temperature and topP work only with the reasoning "
            "level `none`."
        ),
    ]
    reasoning: Annotated[
        list[Reasoning], Field(description="The levels it accepts, lowest first.")
    ]


class ModelOut(CamelModel):
    connection: str
    model: str
    name: str | None
    context_window: int | None
    input_usd_per_million: Money
    output_usd_per_million: Money
    changes_above_input_tokens: Annotated[
        int | None,
        Field(description="A call with more input tokens than this has other prices."),
    ]
    is_own_price: Annotated[
        bool, Field(description="Whether the project entered the price.")
    ]
    settings: Annotated[
        AcceptedSettingsOut | None,
        Field(description="Null if only the provider knows what the model accepts."),
    ]
