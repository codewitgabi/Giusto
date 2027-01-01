import uuid
from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict, Field, StringConstraints

from api.v1.schemas.common import CamelModel, UTCDateTime, VersionNumber
from api.v1.schemas.connection import ConnectionName
from api.v1.services.prompt_template import find_variables
from api.v1.services.providers import Reasoning, check_order

PromptName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]

# Setting up a run looks for each of them in every test case.
MAX_VARIABLES = 100


def _check_template(text: str) -> str:
    if not text.strip():
        raise ValueError("The message is blank")
    find_variables([text])
    return text


class PromptMessage(CamelModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: Annotated[
        str,
        Field(
            min_length=1,
            description="`{{question}}` is filled in with the test case's input of "
            "that name. Write `\\{{` for the braces themselves, and `\\\\{{` for a "
            "backslash before a variable.",
        ),
        AfterValidator(_check_template),
    ]


def _check_messages(messages: list[PromptMessage]) -> list[PromptMessage]:
    check_order([message.role for message in messages])
    if len(find_variables(message.content for message in messages)) > MAX_VARIABLES:
        raise ValueError(f"A prompt can have at most {MAX_VARIABLES} variables")
    return messages


class PromptSettings(CamelModel):
    """A setting left out keeps the provider's default."""

    # A misspelled setting would otherwise be dropped without a word.
    model_config = ConfigDict(extra="forbid")

    max_output_tokens: (
        Annotated[
            int,
            Field(
                ge=1,
                le=10_000_000,
                description="Includes the tokens the model spends thinking.",
            ),
        ]
        | None
    ) = None
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(gt=0, le=1)] | None = None
    reasoning: Reasoning | None = None


class PromptContentIn(CamelModel):
    model_config = ConfigDict(extra="forbid")

    messages: Annotated[
        list[PromptMessage],
        Field(
            min_length=1,
            max_length=200,
            description="System messages come first. Of the others, the first and the "
            "last are from the user. Together they can have 100 variables.",
        ),
        AfterValidator(_check_messages),
    ]
    connection: Annotated[
        ConnectionName, Field(description="The name of a project's connection.")
    ]
    model: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
        Field(description="Its name as the provider writes it."),
    ]
    settings: PromptSettings = PromptSettings()


class PromptCreate(PromptContentIn):
    name: PromptName


class PromptVersionSave(PromptContentIn):
    base_version: Annotated[
        VersionNumber, Field(description="The last version, which this one changes.")
    ]


class PromptUpdate(CamelModel):
    name: PromptName


class PromptOut(CamelModel):
    id: uuid.UUID
    name: str
    created_at: UTCDateTime


class PromptVersionListed(CamelModel):
    id: uuid.UUID
    number: int
    connection: str
    model: str
    created_at: UTCDateTime


class PromptVersionOut(PromptVersionListed):
    messages: list[PromptMessage]
    settings: PromptSettings
    variables: Annotated[
        list[str],
        Field(description="The inputs it needs, in the order they first appear."),
    ]


class PromptListed(PromptOut):
    last_version: PromptVersionListed


class PromptCreated(CamelModel):
    prompt: PromptOut
    version: PromptVersionOut


class PromptVersionSaved(CamelModel):
    version: PromptVersionOut
    is_new: Annotated[
        bool,
        Field(description="False if the last version was the same, and is returned."),
    ]
