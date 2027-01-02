import asyncio
import json
import time
import warnings
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, get_args

import httpx2
from pydantic_ai import exceptions as library
from pydantic_ai.direct import model_request
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models import KnownModelName, Model

from api.v1.models import Provider
from api.v1.services.providers.access import BASE_URLS, MAX_TEMPERATURES, Access
from api.v1.services.providers.network import CONNECTION_LIMITS, AddressNotAllowed
from api.v1.services.providers.shapes import (
    AcceptedSettings,
    Answer,
    ErrorCode,
    Message,
    ModelCall,
    ModelSettings,
    ProviderError,
    Reasoning,
    StopReason,
    Tokens,
)
from api.v1.utils.logger import get_logger

logger = get_logger("providers")

# The library warns when it drops a setting, and Google's package when an answer is cut
# off. Here the first is refused, and the second is the answer's stop reason. Pytest has
# filters of its own, so pyproject.toml lists these too.
for _message in (
    "Sampling parameters .* These settings will be ignored",
    "Interaction stopped before completion",
):
    warnings.filterwarnings("ignore", message=_message, category=UserWarning)


@dataclass(frozen=True)
class _Connector:
    """How to reach a provider, and where its requests hold each setting."""

    build: Callable[[str, Access, httpx2.AsyncClient], Model]
    places: dict[str, str]
    # Gives the library's own settings for a call.
    options: Callable[[Model, ModelSettings], dict[str, Any]]
    # Where a request turns reasoning off, and the values that do, if it isn't done
    # with the level "none".
    no_reasoning: tuple[str, set[str]] | None = None


# Each provider's package is imported when it's first called, because some take
# seconds. Addresses are given in full, or the packages would take them from the
# environment and send people's keys there.


def _build_openai(model: str, access: Access, http: httpx2.AsyncClient) -> Model:
    from pydantic_ai.models.openai import OpenAIResponsesModel
    from pydantic_ai.providers.openai import OpenAIProvider

    return OpenAIResponsesModel(
        model,
        provider=OpenAIProvider(
            base_url=BASE_URLS[access.provider], api_key=access.key, http_client=http
        ),
    )


def _build_gemini(model: str, access: Access, http: httpx2.AsyncClient) -> Model:
    from google.genai.types import HttpRetryOptions
    from pydantic_ai.models.google_interactions import GoogleInteractionsModel
    from pydantic_ai.providers.google import GoogleProvider

    class OneRequestModel(GoogleInteractionsModel):
        def _http_options(self, *args: Any) -> Any:
            # Otherwise Google's package follows a long answer with more requests,
            # each with its own limit, and loses them all if one fails.
            return {**super()._http_options(*args), "automatic_continuation": False}

    return OneRequestModel(
        model,
        provider=GoogleProvider(
            base_url=BASE_URLS[access.provider],
            api_key=access.key,
            http_client=http,
            retry_options=HttpRetryOptions(attempts=1),
        ),
    )


def _build_anthropic(model: str, access: Access, http: httpx2.AsyncClient) -> Model:
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    return AnthropicModel(
        model,
        provider=AnthropicProvider(
            base_url=BASE_URLS[access.provider], api_key=access.key, http_client=http
        ),
    )


def _build_custom(model: str, access: Access, http: httpx2.AsyncClient) -> Model:
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.profiles import DEFAULT_PROFILE
    from pydantic_ai.profiles.openai import OpenAIModelProfile
    from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

    return OpenAIChatModel(
        model,
        provider=OpenAICompatibleProvider(
            "custom",
            base_url=access.base_url,
            # The library needs a key, but this one is never sent.
            api_key=access.key or "none",
            http_client=http,
        ),
        # Instead of what the library guesses from the model's name, as only the
        # service knows what its models accept.
        profile=lambda guess: OpenAIModelProfile(
            **{
                **DEFAULT_PROFILE,
                # Many services know only the older "max_tokens".
                "openai_chat_supports_max_completion_tokens": False,
                # Tags that never appear, so the library leaves the answer as it is.
                "thinking_tags": ("\0think", "\0/think"),
            }
        ),
    )


def _openai_options(model: Model, settings: ModelSettings) -> dict[str, Any]:
    return {"max_retries": 0, "openai_store": False}


def _custom_options(model: Model, settings: ModelSettings) -> dict[str, Any]:
    options: dict[str, Any] = {"max_retries": 0}
    if settings.reasoning is not None:
        # Sent as it is, because only the service knows what its models accept.
        options["openai_reasoning_effort"] = settings.reasoning.value
    return options


def _gemini_options(model: Model, settings: ModelSettings) -> dict[str, Any]:
    # The library already asks Google not to store calls.
    return {}


def _anthropic_options(model: Model, settings: ModelSettings) -> dict[str, Any]:
    version = "2026-10-21"
    if (settings.temperature is not None or settings.top_p is not None) and (
        not model.profile.get("anthropic_disallows_sampling_settings")
    ):
        # Newer versions refuse these for every model. Nothing else we use differs.
        version = "2023-06-01"
    options: dict[str, Any] = {
        "max_retries": 0,
        "extra_headers": {"anthropic-version": version},
    }
    if settings.reasoning == Reasoning.NONE and not model.profile.get(
        "thinking_enabled_by_default"
    ):
        # The library would leave this out, which for a model it doesn't know yet
        # could mean that it thinks.
        options["anthropic_thinking"] = {"type": "disabled"}
    return options


# Retries are off, as whoever makes the call owns them.
_CONNECTORS = {
    Provider.OPENAI: _Connector(
        build=_build_openai,
        places={
            "max_output_tokens": "max_output_tokens",
            "temperature": "temperature",
            "top_p": "top_p",
            "reasoning": "reasoning.effort",
        },
        options=_openai_options,
    ),
    Provider.GEMINI: _Connector(
        build=_build_gemini,
        places={
            "max_output_tokens": "generation_config.max_output_tokens",
            "temperature": "generation_config.temperature",
            "top_p": "generation_config.top_p",
            "reasoning": "generation_config.thinking_level",
        },
        options=_gemini_options,
    ),
    Provider.ANTHROPIC: _Connector(
        build=_build_anthropic,
        places={
            "max_output_tokens": "max_tokens",
            "temperature": "temperature",
            "top_p": "top_p",
            "reasoning": "output_config.effort",
        },
        options=_anthropic_options,
        # Without tools, as here, there's nothing to think between.
        no_reasoning=("thinking.type", {"disabled", "between_tools"}),
    ),
    Provider.CUSTOM: _Connector(
        build=_build_custom,
        places={
            "max_output_tokens": "max_tokens",
            "temperature": "temperature",
            "top_p": "top_p",
            "reasoning": "reasoning_effort",
        },
        options=_custom_options,
    ),
}

# The first match counts, so a class comes before the ones it inherits from.
_ERRORS: list[tuple[type[Exception], ErrorCode]] = [
    (library.ModelAuthenticationError, ErrorCode.KEY_REFUSED),
    (library.ModelQuotaExceededError, ErrorCode.OUT_OF_CREDIT),
    (library.ModelRateLimitError, ErrorCode.RATE_LIMITED),
    (library.ModelTimeoutError, ErrorCode.TIMED_OUT),
    (library.ModelConnectionError, ErrorCode.UNAVAILABLE),
    (library.ModelUnavailableError, ErrorCode.UNAVAILABLE),
    (library.ModelServerError, ErrorCode.UNAVAILABLE),
    (library.ModelNotFoundError, ErrorCode.MODEL_NOT_FOUND),
    (library.ModelContextWindowExceededError, ErrorCode.PROMPT_TOO_LONG),
    (library.ModelRequestRejectedError, ErrorCode.REJECTED),
    (library.UserError, ErrorCode.REJECTED),
    (library.UnexpectedModelBehavior, ErrorCode.UNREADABLE_ANSWER),
]

_STOP_REASONS = {
    "stop": StopReason.FINISHED,
    "length": StopReason.LENGTH,
    "content_filter": StopReason.BLOCKED,
}


@dataclass
class _Check:
    """What the one request of a call must contain, and why it was stopped."""

    # A place and the values allowed there, for each setting.
    expected: dict[str, tuple[str, set[Any]]]
    # None if the service needs no key.
    key_header: tuple[str, str] | None = field(repr=False)
    sent: bool = False
    # Of the response, as the library doesn't always pass it on.
    status: int | None = None
    refusal: ProviderError | None = None


# The packages add headers from the environment, such as the server's own account.
_HEADERS = {
    "accept",
    "accept-encoding",
    "anthropic-version",
    "connection",
    "content-length",
    "content-type",
    "host",
    "user-agent",
    "x-server-timeout",
}

_check: ContextVar[_Check] = ContextVar("provider_request_check")


class Adapter:
    """Makes calls through the library, over connections kept open between them."""

    def __init__(
        self,
        transport: httpx2.AsyncBaseTransport | None,
        custom_transport: httpx2.AsyncBaseTransport,
    ) -> None:
        self._http = self._client(transport)
        self._custom_http = self._client(custom_transport)

    @staticmethod
    def _client(transport: httpx2.AsyncBaseTransport | None) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=transport,
            limits=CONNECTION_LIMITS,
            # Each call sets its own.
            timeout=None,
            # Keeps no cookies, which would link one person's calls to another's.
            cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
            event_hooks={"request": [_check_request], "response": [_note_status]},
        )

    async def call(self, call: ModelCall, access: Access) -> Answer:
        connector = _CONNECTORS[access.provider]
        custom = access.provider is Provider.CUSTOM
        highest = MAX_TEMPERATURES.get(access.provider)
        if highest and (call.settings.temperature or 0) > highest:
            raise ProviderError(ErrorCode.UNSUPPORTED_SETTING, setting="temperature")
        check = _Check(
            expected=_expected(call.settings, connector),
            key_header=access.header(),
        )
        try:
            # In a thread, because importing and loading certificates take a while.
            model = await asyncio.to_thread(
                connector.build,
                call.model,
                access,
                self._custom_http if custom else self._http,
            )
            started = time.perf_counter()
            response = await _request(model, connector, call, check)
            latency_ms = round((time.perf_counter() - started) * 1000)
        except Exception as error:
            # Without "from None", a log of this error would include the provider's.
            raise _error(error, check) from None
        return _answer(response, latency_ms, custom=custom)

    async def close(self) -> None:
        await self._http.aclose()
        await self._custom_http.aclose()


async def _request(
    model: Model, connector: _Connector, call: ModelCall, check: _Check
) -> ModelResponse:
    _check.set(check)
    async with asyncio.timeout(call.timeout_seconds):
        return await model_request(
            model,
            _messages(call),
            model_settings={
                **_settings(call.settings),
                **connector.options(model, call.settings),
                "timeout": call.timeout_seconds,
            },
        )


def current_models(provider: Provider) -> list[str]:
    """Return the names of a provider's recent models, which the library lists."""
    prefix = {
        Provider.OPENAI: "openai:",
        Provider.GEMINI: "google:",
        Provider.ANTHROPIC: "anthropic:",
    }[provider]
    names = get_args(KnownModelName.__value__)
    return [name.removeprefix(prefix) for name in names if name.startswith(prefix)]


async def accepted_settings(provider: Provider, name: str) -> AcceptedSettings | None:
    """
    Find what a model accepts by making each request up to the point of sending it.
    A real call is checked in the same way, so the two can't disagree.
    """

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("Not sent")

    connector = _CONNECTORS[provider]
    access = Access(provider, "none")
    async with Adapter._client(httpx2.MockTransport(stop)) as http:
        model = await asyncio.to_thread(connector.build, name, access, http)

        async def accepts(**values: Any) -> bool:
            call = ModelCall(
                model=name,
                messages=(Message(role="user", content="-"),),
                settings=ModelSettings(**values),
            )
            check = _Check(_expected(call.settings, connector), access.header())
            try:
                await _request(model, connector, call, check)
            except Exception:
                # Always, as nothing answers. Only how far it got matters.
                pass
            return check.sent

        if not await accepts():
            return None
        reasoning = tuple([r for r in Reasoning if await accepts(reasoning=r)])
        can_turn_off = Reasoning.NONE in reasoning

        async def samples(**value: float) -> bool:
            return await accepts(**value) or (
                can_turn_off and await accepts(**value, reasoning=Reasoning.NONE)
            )

        temperature, top_p = await samples(temperature=0.5), await samples(top_p=0.5)
        highest = reasoning[-1] if reasoning else Reasoning.NONE
        return AcceptedSettings(
            temperature=temperature,
            top_p=top_p,
            sampling_needs_no_reasoning=(
                temperature
                and highest is not Reasoning.NONE
                and not await accepts(temperature=0.5, reasoning=highest)
            ),
            sampling_by_default=await accepts(temperature=0.5),
            sampling_together=await samples(temperature=0.5, top_p=0.5),
            reasoning=reasoning,
            # The library lowers a higher number to this.
            max_output_tokens=model.profile.get("anthropic_max_output_tokens"),
        )


async def _check_request(request: httpx2.Request) -> None:
    """
    Stop a request that lacks a setting, or has another value for it. The library
    drops and adjusts what a model doesn't support without saying so, and a
    comparison of that setting would then measure only noise.

    Also stop a second request, such as a redirect, and send only the caller's key.
    """
    check = _check.get()
    if check.sent:
        check.refusal = ProviderError(ErrorCode.UNEXPECTED)
        raise check.refusal
    body = json.loads(request.content)
    for name, (place, allowed) in check.expected.items():
        sent: Any = body
        for part in place.split("."):
            sent = sent.get(part) if isinstance(sent, dict) else None
        if sent not in allowed:
            check.refusal = ProviderError(ErrorCode.UNSUPPORTED_SETTING, setting=name)
            raise check.refusal
    for name in set(request.headers) - _HEADERS:
        del request.headers[name]
    if check.key_header:
        name, value = check.key_header
        request.headers[name] = value
    check.sent = True


async def _note_status(response: httpx2.Response) -> None:
    _check.get().status = response.status_code


def _expected(
    settings: ModelSettings, connector: _Connector
) -> dict[str, tuple[str, set[Any]]]:
    values = settings.model_dump(mode="json", exclude_none=True)
    expected = {
        name: (connector.places[name], {value}) for name, value in values.items()
    }
    if settings.reasoning == Reasoning.NONE and connector.no_reasoning:
        expected["reasoning"] = connector.no_reasoning
    return expected


def _messages(call: ModelCall) -> list[ModelMessage]:
    messages: list[ModelMessage] = []
    # These go with the message after them, or the library moves them about.
    system: list[SystemPromptPart] = []
    for message in call.messages:
        match message.role:
            case "system":
                system.append(SystemPromptPart(message.content))
            case "user":
                user = UserPromptPart(message.content)
                messages.append(ModelRequest(parts=[*system, user]))
                system = []
            case "assistant":
                messages.append(ModelResponse(parts=[TextPart(message.content)]))
    return messages


def _settings(settings: ModelSettings) -> dict[str, Any]:
    values = settings.model_dump(mode="json", exclude_none=True)
    if "max_output_tokens" in values:
        values["max_tokens"] = values.pop("max_output_tokens")
    if "reasoning" in values:
        reasoning = values.pop("reasoning")
        values["thinking"] = False if reasoning == Reasoning.NONE else reasoning
        # Only the answer is kept.
        values["thinking_summary"] = False
    return values


def _answer(response: ModelResponse, latency_ms: int, *, custom: bool) -> Answer:
    details = response.provider_details or {}
    stop_reason = _STOP_REASONS.get(response.finish_reason, StopReason.UNKNOWN)
    if response.finish_reason == "error":
        if not _is_blocked(details.get("errors") or []):
            raise ProviderError(ErrorCode.UNAVAILABLE)
        stop_reason = StopReason.BLOCKED
    if response.finish_reason is None and not details.get("finish_reason"):
        # The connection closed before the end, so the text and tokens are partial.
        raise ProviderError(ErrorCode.UNREADABLE_ANSWER)
    text = response.text or ""
    if custom:
        text = _without_reasoning(text)
        if response.finish_reason == "stop" and not details.get("finish_reason"):
            # The library assumes this when the service doesn't say.
            stop_reason = StopReason.UNKNOWN
    usage = response.usage
    return Answer(
        text=text,
        stop_reason=stop_reason,
        model=response.model_name or "",
        latency_ms=latency_ms,
        tokens=(
            None
            if usage.unmeasured_requests
            else Tokens(
                input=usage.input_tokens,
                output=usage.output_tokens,
                cache_read=usage.cache_read_tokens,
                cache_write=usage.cache_write_tokens,
                reasoning=usage.output_reasoning_tokens,
            )
        ),
    )


def _without_reasoning(text: str) -> str:
    """
    Drop the reasoning that some services leave at the start of an answer. Without
    its end, the model was cut off before it answered. Later tags are the answer's.
    """
    start, end = "<think>", "</think>"
    if not text.lstrip().startswith(start):
        return text
    return text.partition(end)[2].lstrip()


def _is_blocked(errors: list[dict[str, Any]]) -> bool:
    """
    Whether Google failed a call because of what it says. Its docs don't list the
    codes, so this looks for the words its older API uses.
    """
    codes = " ".join(str(error.get("code")) for error in errors).lower()
    words = ("safety", "blocked", "blocklist", "prohibited", "recitation", "spii")
    return any(word in codes for word in words)


def _error(error: Exception, check: _Check) -> ProviderError:
    if check.refusal:
        return check.refusal
    if isinstance(error, TimeoutError):
        return ProviderError(ErrorCode.TIMED_OUT)
    if _came_from(error, AddressNotAllowed):
        return ProviderError(ErrorCode.ADDRESS_NOT_ALLOWED)
    code = _code(error, check.status)
    if code is ErrorCode.UNEXPECTED:
        # Only its type, as its text could hold the key or the prompt.
        logger.error(
            "Unexpected error from a provider call",
            extra={"error_type": type(error).__name__},
        )
    return ProviderError(
        code,
        status=check.status,
        retry_after_seconds=getattr(error, "retry_after", None),
    )


def _came_from(error: BaseException | None, kind: type[Exception]) -> bool:
    """Whether an error, or one that led to it, is of a kind."""
    while error is not None and not isinstance(error, kind):
        error = error.__cause__ or error.__context__
    return error is not None


def _code(error: Exception, status: int | None) -> ErrorCode:
    body = getattr(error, "body", None)
    details = body.get("error", body) if isinstance(body, dict) else None
    if isinstance(details, dict):
        # The library knows these two only by the names Google's older API uses.
        if details.get("code") == "quota_exceeded":
            return ErrorCode.OUT_OF_CREDIT
        message = str(details.get("message")).lower()
        if "input token count" in message and "number of tokens allowed" in message:
            return ErrorCode.PROMPT_TOO_LONG
    for kind, code in _ERRORS:
        if isinstance(error, kind):
            return code
    if isinstance(error, library.ModelAPIError):
        # The library has no category for it.
        if status == 409:
            return ErrorCode.UNAVAILABLE
        if (status and status >= 300) or error.provider_error_code:
            return ErrorCode.REJECTED
        return ErrorCode.UNREADABLE_ANSWER
    return ErrorCode.UNEXPECTED
