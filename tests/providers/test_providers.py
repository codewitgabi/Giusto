import asyncio
import json
import logging
import re
import subprocess
import sys
import traceback

import httpx2
import pytest
from pydantic import ValidationError

from api.v1.models import Provider
from api.v1.services.providers import (
    Access,
    ErrorCode,
    Message,
    ModelCall,
    ModelSettings,
    ProviderError,
    StopReason,
    Tokens,
)
from api.v1.services.providers.service import ProviderService

from tests.conftest import ROOT_DIR

KEY = "sk-test-77b1"
CUSTOM_ADDRESS = "https://models.example.com/v1"
PROMPT = "a private prompt"
MODELS = {
    Provider.OPENAI: "gpt-6-luna",
    Provider.GEMINI: "gemini-3.8-flash",
    Provider.ANTHROPIC: "claude-opus-5-6",
    Provider.CUSTOM: "a-new-model",
}
ADDRESSES = {
    Provider.OPENAI: "https://api.openai.com/v1/responses",
    Provider.GEMINI: "https://generativelanguage.googleapis.com/v1beta/interactions",
    Provider.ANTHROPIC: "https://api.anthropic.com/v1/messages",
    Provider.CUSTOM: f"{CUSTOM_ADDRESS}/chat/completions",
}
each_provider = pytest.mark.parametrize("provider", list(Provider))


def _openai(**changes) -> dict:
    return {
        "id": "r",
        "object": "response",
        "created_at": 1,
        "model": "exact-version",
        "status": "completed",
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "output": [
            {
                "type": "message",
                "id": "m",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "hi", "annotations": []}],
            }
        ],
        "usage": {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 10},
            "output_tokens": 50,
            "output_tokens_details": {"reasoning_tokens": 30},
            "total_tokens": 150,
        },
        **changes,
    }


def _gemini(**changes) -> dict:
    return {
        "id": "i",
        "object": "interaction",
        "model": "exact-version",
        "status": "completed",
        "created": "2026-12-01T00:00:00Z",
        "updated": "2026-12-01T00:00:00Z",
        "steps": [
            {"type": "model_output", "content": [{"type": "text", "text": "hi"}]}
        ],
        # Google counts the thinking apart from the output, though both cost money.
        "usage": {
            "total_input_tokens": 100,
            "total_cached_tokens": 40,
            "total_output_tokens": 20,
            "total_thought_tokens": 30,
            "total_tokens": 150,
        },
        **changes,
    }


def _anthropic(**changes) -> dict:
    return {
        "id": "m",
        "type": "message",
        "role": "assistant",
        "model": "exact-version",
        "content": [{"type": "text", "text": "hi"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        # Anthropic counts cached tokens apart from the input.
        "usage": {
            "input_tokens": 50,
            "cache_read_input_tokens": 40,
            "cache_creation_input_tokens": 10,
            "output_tokens": 50,
            "output_tokens_details": {"thinking_tokens": 30},
        },
        **changes,
    }


def _custom(**changes) -> dict:
    return {
        "id": "c",
        "object": "chat.completion",
        "created": 1,
        "model": "exact-version",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "hi"},
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "prompt_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 10},
            "completion_tokens_details": {"reasoning_tokens": 30},
        },
        **changes,
    }


def _streamed(answer: dict) -> str:
    """An answer from Anthropic as it's sent when it may be long."""
    usage = answer["usage"]
    events = [
        {
            "type": "message_start",
            "message": {
                **answer,
                "content": [],
                "stop_reason": None,
                "usage": {**usage, "output_tokens": 1, "output_tokens_details": None},
            },
        }
    ]
    for index, block in enumerate(answer["content"]):
        events += [
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "text_delta", "text": block["text"]},
            },
            {"type": "content_block_stop", "index": index},
        ]
    events += [
        {
            "type": "message_delta",
            "delta": {"stop_reason": answer["stop_reason"], "stop_sequence": None},
            "usage": usage,
        },
        {"type": "message_stop"},
    ]
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )


ANSWERS = {
    Provider.OPENAI: _openai,
    Provider.GEMINI: _gemini,
    Provider.ANTHROPIC: _anthropic,
    Provider.CUSTOM: _custom,
}


class FakeProviders(ProviderService):
    """The real service, with the network replaced by one chosen reply."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[httpx2.Request] = []
        self.reply = None

    def _custom_transport(self):
        return self._transport()

    def _transport(self):
        async def handle(request: httpx2.Request) -> httpx2.Response:
            self.requests.append(request)
            reply = self.reply
            if callable(reply):
                reply = await reply(request)
            status, body, headers = reply
            if status == 200 and json.loads(request.content).get("stream"):
                return httpx2.Response(
                    200,
                    text=_streamed(body),
                    headers={"Content-Type": "text/event-stream"},
                )
            return httpx2.Response(status, json=body, headers=headers)

        return httpx2.MockTransport(handle)

    def answer(self, body: dict) -> None:
        self.reply = (200, body, {})

    def fail(self, status: int, error: dict | None = None, **headers: str) -> None:
        body = {"error": {"message": f"Bad key {KEY}, {PROMPT}", **(error or {})}}
        names = {name.replace("_", "-"): value for name, value in headers.items()}
        self.reply = (status, body, names)

    @property
    def sent(self) -> dict:
        return json.loads(self.requests[-1].content)


@pytest.fixture
async def providers():
    fake = FakeProviders()
    yield fake
    await fake.close()


def _access(provider: Provider, key: str | None = KEY) -> Access:
    address = CUSTOM_ADDRESS if provider is Provider.CUSTOM else None
    return Access(provider, key, address)


def _call(
    provider: Provider, model: str | None = None, **settings
) -> tuple[ModelCall, Access]:
    call = ModelCall(
        model=model or MODELS[provider],
        messages=[Message(role="user", content=PROMPT)],
        settings=ModelSettings(**settings),
        timeout_seconds=40,
    )
    return call, _access(provider)


async def _error(providers, call: tuple[ModelCall, Access]) -> ProviderError:
    with pytest.raises(ProviderError) as caught:
        await providers.call(*call)
    return caught.value


@each_provider
async def test_every_provider_answers_in_the_same_shape(providers, provider):
    providers.answer(ANSWERS[provider]())
    answer = await providers.call(*_call(provider))
    assert answer.text == "hi"
    assert answer.stop_reason is StopReason.FINISHED
    assert answer.model == "exact-version"
    assert answer.latency_ms >= 0
    assert answer.tokens == Tokens(
        input=100,
        output=50,
        cache_read=40,
        cache_write=0 if provider is Provider.GEMINI else 10,
        reasoning=30,
    )


@each_provider
async def test_the_conversation_is_sent_in_order(providers, provider):
    providers.answer(ANSWERS[provider]())
    call = ModelCall(
        model=MODELS[provider],
        messages=[
            {"role": "system", "content": "part-0"},
            {"role": "system", "content": "part-1"},
            {"role": "user", "content": "part-2"},
            {"role": "assistant", "content": "part-3"},
            {"role": "user", "content": "part-4"},
        ],
    )
    await providers.call(call, _access(provider))
    sent = providers.sent
    # Some providers take the system messages apart from the conversation.
    system = json.dumps(sent.get("system") or sent.get("system_instruction") or "")
    conversation = json.dumps(sent.get("messages") or sent.get("input"))
    whole = system + conversation
    assert re.findall(r"part-\d", whole) == [f"part-{n}" for n in range(5)]


@each_provider
async def test_calls_go_to_the_provider_whatever_the_environment_says(
    providers, provider, monkeypatch
):
    for name in (
        "OPENAI_BASE_URL",
        "ANTHROPIC_BASE_URL",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_VERTEX_BASE_URL",
    ):
        monkeypatch.setenv(name, "https://elsewhere.example")
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setenv(name, "the-servers-own-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "the-servers-own-key")
    monkeypatch.setenv("OPENAI_ORG_ID", "the-servers-own-account")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "the-servers-own-account")
    for name in ("OPENAI_CUSTOM_HEADERS", "ANTHROPIC_CUSTOM_HEADERS"):
        monkeypatch.setenv(
            name, "Authorization: Bearer the-servers-own-key\nX-Other: the-servers-own"
        )
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_GENAI_USE_ENTERPRISE", "true")
    providers.answer(ANSWERS[provider]())
    await providers.call(*_call(provider))
    request = providers.requests[-1]
    assert str(request.url) == ADDRESSES[provider]
    headers = str(request.headers.raw)
    assert KEY in headers
    assert "the-servers-own" not in headers


@pytest.mark.parametrize("provider", [Provider.OPENAI, Provider.GEMINI])
async def test_providers_are_asked_not_to_store_calls(providers, provider):
    providers.answer(ANSWERS[provider]())
    await providers.call(*_call(provider))
    assert providers.sent["store"] is False


def _custom_says(text: str, finish_reason: str | None = "stop") -> dict:
    message = {"role": "assistant", "content": text}
    choice = {"index": 0, "finish_reason": finish_reason, "message": message}
    return _custom(choices=[choice])


@pytest.mark.parametrize(
    "said, text",
    [
        ("Use the <think>x</think> tag", "Use the <think>x</think> tag"),
        ("<think>plan</think>\n\nDone", "Done"),
        ("<think>plan</think>Use <think>", "Use <think>"),
        # It was cut off before it answered.
        ("\n<think>plan", ""),
        ("  Spaces stay ", "  Spaces stay "),
    ],
)
async def test_only_reasoning_is_taken_out_of_a_custom_answer(providers, said, text):
    providers.answer(_custom_says(said))
    assert (await providers.call(*_call(Provider.CUSTOM))).text == text


async def test_a_custom_answer_may_not_say_why_it_stopped(providers):
    providers.answer(_custom_says("perhaps cut", finish_reason=None))
    answer = await providers.call(*_call(Provider.CUSTOM))
    assert answer.stop_reason is StopReason.UNKNOWN


async def test_a_service_without_a_key_is_sent_none(providers):
    providers.answer(_custom())
    call, _ = _call(Provider.CUSTOM)
    await providers.call(call, _access(Provider.CUSTOM, key=None))
    assert "authorization" not in providers.requests[-1].headers


@each_provider
async def test_the_time_limit_reaches_the_connection(providers, provider):
    providers.answer(ANSWERS[provider]())
    await providers.call(*_call(provider))
    assert providers.requests[-1].extensions["timeout"]["read"] == 40


@pytest.mark.parametrize(
    "provider, model, settings",
    [
        (Provider.OPENAI, "gpt-6-luna", {"reasoning": "low"}),
        (Provider.OPENAI, "gpt-6-luna", {"reasoning": "none"}),
        (Provider.OPENAI, "a-new-model", {"temperature": 0, "top_p": 0.5}),
        (Provider.GEMINI, "gemini-3.8-flash", {"reasoning": "high"}),
        (Provider.GEMINI, "a-new-model", {"temperature": 0.3, "top_p": 0.5}),
        (Provider.ANTHROPIC, "claude-opus-5-6", {"reasoning": "max"}),
        (Provider.ANTHROPIC, "claude-haiku-5-5", {"reasoning": "none"}),
        (Provider.ANTHROPIC, "claude-sonnet-5-5", {"reasoning": "none"}),
        # Only the service knows what its models accept, so all of it is sent.
        (Provider.CUSTOM, "any-model", {"temperature": 0.3, "top_p": 0.5}),
        (Provider.CUSTOM, "openai/gpt-5", {"temperature": 0.3, "reasoning": "low"}),
        (Provider.CUSTOM, "o3", {"temperature": 0.3}),
        (Provider.CUSTOM, "any-model", {"reasoning": "low"}),
        (Provider.CUSTOM, "any-model", {"reasoning": "max"}),
        (Provider.CUSTOM, "any-model", {"reasoning": "none"}),
        # These don't think unless asked to.
        (Provider.ANTHROPIC, "claude-sonnet-4-6", {"reasoning": "none"}),
        (Provider.ANTHROPIC, "claude-haiku-4-5", {"reasoning": "none"}),
        (Provider.ANTHROPIC, "claude-haiku-4-5", {"temperature": 0}),
        (Provider.ANTHROPIC, "claude-sonnet-4-6", {"top_p": 0.5}),
    ],
)
async def test_a_supported_setting_is_sent(providers, provider, model, settings):
    providers.answer(ANSWERS[provider]())
    await providers.call(*_call(provider, model, max_output_tokens=60, **settings))
    assert len(providers.requests) == 1


@pytest.mark.parametrize(
    "provider, model, settings",
    [
        # The library drops these without saying so.
        (Provider.OPENAI, "gpt-6-luna", {"temperature": 0.3}),
        (Provider.GEMINI, "gemini-3.8-flash", {"temperature": 0.3}),
        (Provider.ANTHROPIC, "claude-opus-5-6", {"temperature": 0.3}),
        (Provider.OPENAI, "gpt-4.1", {"reasoning": "low"}),
        # And it replaces these with the nearest level.
        (Provider.OPENAI, "gpt-6.3-astra", {"reasoning": "none"}),
        (Provider.GEMINI, "gemini-3.8-flash", {"reasoning": "max"}),
        (Provider.GEMINI, "gemini-3.8-flash", {"reasoning": "none"}),
        (Provider.ANTHROPIC, "claude-opus-5-6", {"reasoning": "none"}),
        (Provider.ANTHROPIC, "claude-opus-5-6", {"max_output_tokens": 10_000_000}),
        # Anthropic's highest is 1.
        (Provider.ANTHROPIC, "claude-haiku-4-5", {"temperature": 1.5}),
    ],
)
async def test_a_setting_the_model_would_ignore_is_refused_before_sending(
    providers, provider, model, settings
):
    error = await _error(providers, _call(provider, model, **settings))
    assert error.code is ErrorCode.UNSUPPORTED_SETTING
    assert error.setting == next(iter(settings))
    assert not error.retryable
    assert providers.requests == []


@pytest.mark.parametrize(
    "provider, changes, reason",
    [
        (
            Provider.OPENAI,
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
            },
            StopReason.LENGTH,
        ),
        (
            Provider.OPENAI,
            {
                "output": [
                    {
                        "type": "message",
                        "id": "m",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "refusal", "refusal": "no"}],
                    }
                ]
            },
            StopReason.BLOCKED,
        ),
        (Provider.GEMINI, {"status": "incomplete"}, StopReason.LENGTH),
        (Provider.ANTHROPIC, {"stop_reason": "max_tokens"}, StopReason.LENGTH),
        (
            Provider.GEMINI,
            {
                "status": "failed",
                "errors": [{"code": "errors/SAFETY", "message": "x"}],
            },
            StopReason.BLOCKED,
        ),
        # Its package would ask for the rest in further requests.
        (
            Provider.GEMINI,
            {"status": "requires_continuation", "continuation_token": "t"},
            StopReason.LENGTH,
        ),
        (
            Provider.ANTHROPIC,
            {"stop_reason": "refusal", "content": []},
            StopReason.BLOCKED,
        ),
    ],
)
async def test_an_answer_says_why_it_stopped_and_what_it_used(
    providers, provider, changes, reason
):
    providers.answer(ANSWERS[provider](**changes))
    answer = await providers.call(*_call(provider))
    assert answer.stop_reason is reason
    assert len(providers.requests) == 1
    assert answer.tokens.output == 50


@pytest.mark.parametrize("provider", [Provider.OPENAI, Provider.GEMINI])
async def test_missing_token_counts_are_unknown_and_not_zero(providers, provider):
    providers.answer(ANSWERS[provider](usage=None))
    assert (await providers.call(*_call(provider))).tokens is None


@each_provider
@pytest.mark.parametrize(
    "status, code, retryable",
    [
        (400, ErrorCode.REJECTED, False),
        (401, ErrorCode.KEY_REFUSED, False),
        (402, ErrorCode.OUT_OF_CREDIT, False),
        (403, ErrorCode.KEY_REFUSED, False),
        (404, ErrorCode.MODEL_NOT_FOUND, False),
        (409, ErrorCode.UNAVAILABLE, True),
        (408, ErrorCode.TIMED_OUT, True),
        (429, ErrorCode.RATE_LIMITED, True),
        (500, ErrorCode.UNAVAILABLE, True),
        (503, ErrorCode.UNAVAILABLE, True),
    ],
)
async def test_errors_are_the_same_for_every_provider_and_tried_once(
    providers, provider, status, code, retryable
):
    providers.fail(status, retry_after="7")
    error = await _error(providers, _call(provider))
    assert (error.code, error.status, error.retryable) == (code, status, retryable)
    if code is ErrorCode.RATE_LIMITED:
        assert error.retry_after_seconds == 7
    assert len(providers.requests) == 1


@pytest.mark.parametrize(
    "provider, details",
    [
        (
            Provider.OPENAI,
            {"type": "insufficient_quota", "code": "credit_balance_exhausted"},
        ),
        (Provider.GEMINI, {"code": "quota_exceeded"}),
    ],
)
async def test_used_up_credit_isnt_taken_for_a_rate_limit(providers, provider, details):
    providers.fail(429, details)
    error = await _error(providers, _call(provider))
    assert error.code is ErrorCode.OUT_OF_CREDIT
    assert not error.retryable


async def test_a_long_prompt_is_told_apart_for_gemini(providers):
    providers.fail(
        400,
        {
            "code": "invalid_request",
            "message": "The input token count (9) exceeds the maximum number of "
            "tokens allowed (1)",
        },
    )
    error = await _error(providers, _call(Provider.GEMINI))
    assert error.code is ErrorCode.PROMPT_TOO_LONG


@pytest.mark.parametrize(
    "code, expected",
    [
        ("invalid_prompt", ErrorCode.REJECTED),
        ("server_error", ErrorCode.UNAVAILABLE),
    ],
)
async def test_a_failure_inside_an_answer_is_sorted_too(providers, code, expected):
    failure = {"status": "failed", "error": {"code": code, "message": "x"}}
    providers.answer(_openai(**failure))
    error = await _error(providers, _call(Provider.OPENAI))
    assert error.code is expected


async def test_a_failed_gemini_answer_can_be_tried_again(providers):
    providers.answer(_gemini(status="failed"))
    error = await _error(providers, _call(Provider.GEMINI))
    assert error.code is ErrorCode.UNAVAILABLE


@each_provider
async def test_a_redirect_isnt_followed(providers, provider):
    providers.fail(307, location="https://elsewhere.example/")
    error = await _error(providers, _call(provider))
    assert not error.retryable
    assert len(providers.requests) == 1


@each_provider
async def test_cookies_dont_link_one_persons_calls_to_anothers(providers, provider):
    cookie = {"Set-Cookie": "visitor=first; Path=/"}
    providers.reply = (200, ANSWERS[provider](), cookie)
    call, _ = _call(provider, max_output_tokens=60)
    await providers.call(call, _access(provider, "first-key"))
    await providers.call(call, _access(provider, "second-key"))
    headers = str(providers.requests[-1].headers.raw)
    assert "visitor" not in headers
    assert "first-key" not in headers


@each_provider
async def test_errors_never_repeat_the_key_or_the_prompt(providers, provider, caplog):
    caplog.set_level(logging.DEBUG, logger="app")
    providers.fail(401)
    error = await _error(providers, _call(provider))
    told = "".join(traceback.format_exception(error)) + caplog.text
    assert KEY not in told
    assert PROMPT not in told


@each_provider
async def test_a_failed_connection_can_be_tried_again(providers, provider):
    async def refuse(request):
        raise httpx2.ConnectError("refused", request=request)

    providers.reply = refuse
    error = await _error(providers, _call(provider))
    assert error.code is ErrorCode.UNAVAILABLE
    assert error.retryable
    assert len(providers.requests) == 1


@each_provider
async def test_a_slow_provider_times_out(providers, provider):
    async def wait(request):
        await asyncio.sleep(30)

    providers.reply = wait
    call, access = _call(provider)
    call = call.model_copy(update={"timeout_seconds": 0.2})
    assert (await _error(providers, (call, access))).code is ErrorCode.TIMED_OUT


@each_provider
async def test_an_answer_that_isnt_json_is_unreadable(providers, provider):
    async def page(request):
        return 200, "<html>", {}

    providers.reply = page
    # Short enough for Anthropic not to stream it.
    error = await _error(providers, _call(provider, max_output_tokens=60))
    assert error.code is ErrorCode.UNREADABLE_ANSWER


@pytest.mark.parametrize("ending", ["", "error"])
async def test_an_answer_cut_off_midway_is_an_error(providers, monkeypatch, ending):
    whole = _streamed(_anthropic())
    cut = whole[: whole.index("event: content_block_stop")]
    if ending:
        event = {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}
        cut += f"event: error\ndata: {json.dumps(event)}\n\n"
    monkeypatch.setattr(f"{__name__}._streamed", lambda answer: cut)
    providers.answer(_anthropic())
    error = await _error(providers, _call(Provider.ANTHROPIC))
    assert error.retryable


async def test_calls_at_the_same_time_dont_mix_up_their_settings(providers):
    async def slowly(request):
        await asyncio.sleep(0.02)
        return 200, _openai(), {}

    providers.reply = slowly
    fine = [
        _call(Provider.OPENAI, max_output_tokens=size, reasoning="low")
        for size in range(20, 30)
    ]
    refused = [_call(Provider.OPENAI, temperature=0.5) for _ in range(10)]
    results = await asyncio.gather(
        *(providers.call(*call) for pair in zip(fine, refused) for call in pair),
        return_exceptions=True,
    )
    assert all(result.text == "hi" for result in results[::2])
    assert all(result.code is ErrorCode.UNSUPPORTED_SETTING for result in results[1::2])
    assert len(providers.requests) == 10


@pytest.mark.parametrize(
    "changes",
    [
        {"messages": []},
        {"messages": [{"role": "assistant", "content": "hi"}]},
        {
            "messages": [
                {"role": "system", "content": "hi"},
                {"role": "assistant", "content": "hi"},
                {"role": "user", "content": "hi"},
            ]
        },
        {
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "hi"},
            ]
        },
        {"messages": [{"role": "user", "content": ""}]},
        {"settings": {"temprature": 0.3}},
        {"settings": {"temperature": 3}},
        {"model": ""},
    ],
)
def test_a_call_that_makes_no_sense_is_refused(changes):
    valid = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
    }
    ModelCall(**valid)
    with pytest.raises(ValidationError):
        ModelCall(**{**valid, **changes})


def test_starting_up_doesnt_load_the_providers_packages():
    code = (
        "import sys, main, worker;"
        "print([n for n in ('pydantic_ai', 'openai', 'anthropic', 'google.genai',"
        " 'genai_prices')"
        " if n in sys.modules])"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT_DIR, capture_output=True, text=True
    )
    assert result.stdout.strip() == "[]", result.stderr
