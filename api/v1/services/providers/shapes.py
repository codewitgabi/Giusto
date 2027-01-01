from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Reasoning(StrEnum):
    """How much a model thinks before it answers. Few models accept every level."""

    NONE = "none"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: Annotated[str, Field(min_length=1)]


class ModelSettings(BaseModel):
    """What to ask of the model. A setting left out keeps the provider's default."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Includes the tokens the model spends thinking.
    max_output_tokens: Annotated[int, Field(ge=1)] | None = None
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(gt=0, le=1)] | None = None
    reasoning: Reasoning | None = None


@dataclass(frozen=True, slots=True)
class RefusedSetting:
    setting: str
    # Follows "The model".
    reason: str


@dataclass(frozen=True, slots=True)
class AcceptedSettings:
    """What a model accepts, with each setting checked on its own."""

    temperature: bool
    top_p: bool
    # Whether those two work only with the level "none".
    sampling_needs_no_reasoning: bool
    # Whether they work when no level is given, which depends on the model's default.
    sampling_by_default: bool
    # Whether a call can have both.
    sampling_together: bool
    reasoning: tuple[Reasoning, ...]
    # None if only the provider knows.
    max_output_tokens: int | None

    def find_refused(self, settings: ModelSettings) -> RefusedSetting | None:
        """Return the first setting that a call would refuse, if there's one."""
        most = self.max_output_tokens
        if most and (settings.max_output_tokens or 0) > most:
            return RefusedSetting("max_output_tokens", f"accepts at most {most:,}")

        reasoning = settings.reasoning
        if reasoning is not None and reasoning not in self.reasoning:
            return RefusedSetting("reasoning", "doesn't accept this level")

        sampling = {"temperature": self.temperature, "top_p": self.top_p}
        given = [name for name in sampling if getattr(settings, name) is not None]
        for name in given:
            if not sampling[name]:
                return RefusedSetting(name, "doesn't accept this setting")
        if given and self.sampling_needs_no_reasoning:
            reasons = reasoning is not Reasoning.NONE
            if reasoning is None:
                reasons = not self.sampling_by_default
            if reasons:
                return RefusedSetting(
                    given[0], "accepts this only with the reasoning level none"
                )
        if len(given) == 2 and not self.sampling_together:
            return RefusedSetting(given[1], "doesn't accept this with temperature")
        return None


def check_order(roles: Sequence[str]) -> None:
    """Raises ``ValueError`` if messages can't be sent in this order."""
    # Providers disagree on where a later one goes, so a comparison would use
    # different prompts.
    if list(roles) != sorted(roles, key=lambda role: role != "system"):
        raise ValueError("System messages must come before the others")
    if roles[-1] != "user":
        raise ValueError("The last message must be from the user")
    if next(role for role in roles if role != "system") != "user":
        # Not every provider takes a conversation that the model starts.
        raise ValueError(
            "The first message after the system ones must be from the user"
        )


class ModelCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model: Annotated[str, Field(min_length=1, max_length=200)]
    messages: Annotated[tuple[Message, ...], Field(min_length=1)]
    settings: ModelSettings = ModelSettings()
    timeout_seconds: Annotated[float, Field(gt=0)] = 300

    @model_validator(mode="after")
    def messages_are_in_order(self) -> Self:
        check_order([message.role for message in self.messages])
        return self


class StopReason(StrEnum):
    FINISHED = "finished"
    # It reached a limit on its length, so the answer is cut short.
    LENGTH = "length"
    # The model or its provider refused. The call still costs money.
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Tokens:
    """What a call used. ``input`` and ``output`` are totals that include the rest."""

    input: int
    output: int
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0


@dataclass(frozen=True, slots=True)
class Answer:
    text: str
    stop_reason: StopReason
    # The exact version that answered, when the provider says.
    model: str
    latency_ms: int
    # None if the provider didn't say, so the cost is unknown and not zero.
    tokens: Tokens | None


class ErrorCode(StrEnum):
    KEY_REFUSED = "key_refused"
    OUT_OF_CREDIT = "out_of_credit"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    TIMED_OUT = "timed_out"
    MODEL_NOT_FOUND = "model_not_found"
    PROMPT_TOO_LONG = "prompt_too_long"
    UNSUPPORTED_SETTING = "unsupported_setting"
    ADDRESS_NOT_ALLOWED = "address_not_allowed"
    REJECTED = "rejected"
    UNREADABLE_ANSWER = "unreadable_answer"
    UNEXPECTED = "unexpected"


_MESSAGES = {
    ErrorCode.KEY_REFUSED: "The provider refused the key",
    ErrorCode.OUT_OF_CREDIT: "The provider account is out of credit or quota",
    ErrorCode.RATE_LIMITED: "The provider is limiting how often it can be called",
    ErrorCode.UNAVAILABLE: "The provider couldn't be reached or had a problem",
    ErrorCode.TIMED_OUT: "The provider took too long to answer",
    ErrorCode.MODEL_NOT_FOUND: "The provider has no such model for this key",
    ErrorCode.PROMPT_TOO_LONG: "The prompt is too long for the model",
    ErrorCode.UNSUPPORTED_SETTING: "The model doesn't support a setting",
    ErrorCode.ADDRESS_NOT_ALLOWED: "This server may not call that address",
    ErrorCode.REJECTED: "The provider rejected the request",
    ErrorCode.UNREADABLE_ANSWER: "The provider's answer couldn't be read",
    ErrorCode.UNEXPECTED: "The call failed unexpectedly",
}

_RETRYABLE = {
    ErrorCode.RATE_LIMITED,
    ErrorCode.UNAVAILABLE,
    ErrorCode.TIMED_OUT,
    ErrorCode.UNREADABLE_ANSWER,
}


class ProviderError(Exception):
    """
    A call that got no answer. Its text is always ours, because a provider's can
    repeat the key or the prompt.
    """

    def __init__(
        self,
        code: ErrorCode,
        *,
        status: int | None = None,
        retry_after_seconds: float | None = None,
        setting: str | None = None,
    ) -> None:
        super().__init__(f"{_MESSAGES[code]}{f': {setting}' if setting else ''}")
        self.code = code
        self.status = status
        self.retry_after_seconds = retry_after_seconds
        self.setting = setting

    @property
    def retryable(self) -> bool:
        return self.code in _RETRYABLE
