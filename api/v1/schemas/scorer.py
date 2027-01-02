import uuid
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, StringConstraints

from api.v1.schemas.common import CamelModel, UTCDateTime, VersionNumber
from api.v1.services.checks import ScoringErrorCode

ScorerName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]

_IgnoreCase = Annotated[
    bool, Field(description="Treat capitals and small letters as the same.")
]


class _Config(CamelModel):
    # A misspelled option would otherwise be dropped without a word.
    model_config = ConfigDict(extra="forbid")


class _TextCheck(_Config):
    text: Annotated[
        str | None,
        Field(
            max_length=100_000,
            pattern=r"\S",
            description="Without it, each test case's expected value is used.",
        ),
    ] = None
    ignore_case: _IgnoreCase = False


class ExactCheck(_TextCheck):
    """
    Passes if the answer is the text. Spaces around it don't count. An expected value
    that isn't text is compared as JSON.
    """

    kind: Literal["exact"]


class ContainsCheck(_TextCheck):
    """Passes if the text, or an expected number, is somewhere in the answer."""

    kind: Literal["contains"]


class RegexCheck(_Config):
    kind: Literal["regex"]
    pattern: Annotated[
        str,
        Field(
            min_length=1,
            max_length=2000,
            description="Passes if it matches anywhere in the answer, which can have "
            "200,000 characters. Put it between "
            "`^` and `$` to match all of it.",
        ),
    ]
    ignore_case: _IgnoreCase = False


class JsonSchemaCheck(_Config):
    """Passes if the answer is JSON that fits a schema."""

    kind: Literal["json_schema"]
    json_schema: Annotated[
        dict[str, Any],
        Field(
            alias="schema",
            description="At most 50,000 characters, without `unevaluatedProperties` "
            "or `unevaluatedItems`. `format` isn't checked, and it can't refer to "
            "other schemas.",
        ),
    ]
    allow_code_block: Annotated[
        bool,
        Field(
            description="Accept JSON inside a Markdown code block, which an app that "
            "reads the answer directly wouldn't."
        ),
    ] = False


ScorerConfig = Annotated[
    ExactCheck | ContainsCheck | RegexCheck | JsonSchemaCheck,
    Field(discriminator="kind"),
]


class ScorerCreate(CamelModel):
    name: ScorerName
    config: ScorerConfig


class ScorerVersionSave(CamelModel):
    base_version: Annotated[
        VersionNumber, Field(description="The last version, which this one changes.")
    ]
    config: ScorerConfig


class ScorerUpdate(CamelModel):
    name: ScorerName


class ScorerTry(CamelModel):
    config: ScorerConfig
    answer: Annotated[str, Field(description="An example of a model's answer.")]
    expected: Annotated[
        Any, Field(description="What a test case would expect, if anything.")
    ] = None


class ScoreOut(CamelModel):
    """Either a value with its reason, or an error."""

    value: Annotated[
        float | None, Field(description="1 if the answer passes, and 0 if it fails.")
    ] = None
    reason: str | None = None
    error: Annotated[
        ScoringErrorCode | None,
        Field(description="Why there's no score. It isn't a fail."),
    ] = None


class ScorerOut(CamelModel):
    id: uuid.UUID
    name: str
    created_at: UTCDateTime


class ScorerVersionListed(CamelModel):
    id: uuid.UUID
    number: int
    kind: str
    created_at: UTCDateTime


class ScorerVersionOut(CamelModel):
    id: uuid.UUID
    number: int
    config: ScorerConfig
    created_at: UTCDateTime


class ScorerListed(ScorerOut):
    last_version: ScorerVersionListed


class ScorerCreated(CamelModel):
    scorer: ScorerOut
    version: ScorerVersionOut


class ScorerVersionSaved(CamelModel):
    version: ScorerVersionOut
    is_new: Annotated[
        bool,
        Field(description="False if the last version was the same, and is returned."),
    ]
