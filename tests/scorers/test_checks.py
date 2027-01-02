"""What each check makes of an answer."""

import json
import threading
import time

import pytest

from api.v1.services import checks
from api.v1.services.checks import (
    ScoringError,
    ScoringErrorCode,
    check_contains,
    check_exact,
    check_json_schema,
    check_regex,
    verify_schema,
)

# Each makes an unlimited check take for ever.
SLOW_PATTERN = "(a|aa)+$"
SLOW_TEXT = "a" * 60 + "b"


def _fits(schema, answer: str, **options):
    verify_schema(schema)
    options.setdefault("allow_code_block", False)
    return check_json_schema(answer, schema, **options)


@pytest.mark.parametrize(
    "answer, expected, passed",
    [
        (" yes\n", "yes", True),
        ("Yes", "yes", False),
        ("yes!", "yes", False),
        ("42", "42", True),
        ("42.0", "42", False),
        # An expected value that isn't text is compared as JSON.
        ("42.0", 42, True),
        ("1", True, False),
        ("true", True, True),
        ('{"b": [1], "a": null}', {"a": None, "b": [1]}, True),
        ("[1, 2]", [2, 1], False),
        ("yes", 42, False),
        ("NaN", 42, False),
    ],
)
def test_exact(answer, expected, passed):
    assert check_exact(answer, None, expected, ignore_case=False).value == passed


def test_a_fixed_text_comes_before_the_expected_value():
    assert check_exact("a", "a", "b", ignore_case=False).value == 1
    assert check_contains("xax", "a", "b", ignore_case=False).value == 1


@pytest.mark.parametrize("check", [check_exact, check_contains])
def test_capitals_can_be_ignored(check):
    assert check("STRASSE", "straße", None, ignore_case=True).value == 1
    assert check("STRASSE", "straße", None, ignore_case=False).value == 0


@pytest.mark.parametrize(
    "expected, passed",
    [("order 42 ", True), (42, True), (42.0, True), (42.5, False), ("43", False)],
)
def test_contains(expected, passed):
    scored = check_contains("Your order 42.", None, expected, ignore_case=False)
    assert scored.value == passed


@pytest.mark.parametrize("expected", ["", " ", True, ["a"], {"a": 1}])
def test_an_expected_value_that_cant_be_looked_for_gives_no_score(expected):
    with pytest.raises(ScoringError) as caught:
        check_contains("a", None, expected, ignore_case=False)
    assert caught.value.code is ScoringErrorCode.EXPECTED_UNUSABLE


@pytest.mark.parametrize("check", [check_exact, check_contains])
def test_a_missing_expected_value_gives_no_score(check):
    with pytest.raises(ScoringError) as caught:
        check("a", None, None, ignore_case=False)
    assert caught.value.code is ScoringErrorCode.EXPECTED_MISSING


@pytest.mark.parametrize(
    "pattern, ignore_case, passed",
    [
        (r"\d+", False, True),
        (r"^\d+$", False, False),
        ("ORDER", True, True),
        (r"42\.$", False, True),
    ],
)
def test_regex(pattern, ignore_case, passed):
    scored = check_regex("Your order 42.", pattern, ignore_case=ignore_case)
    assert scored.value == passed


def test_a_schema_failure_says_where():
    schema = {"properties": {"items": {"items": {"type": "number"}}}}
    assert _fits(schema, '{"items": [1, 2]}').value == 1
    failed = _fits(schema, '{"items": [1, "x"]}')
    assert (failed.value, failed.reason) == (
        0,
        "At items[1]: 'x' is not of type 'number'",
    )


@pytest.mark.parametrize("answer", ["", "Sure: {}", "{'a': 1}", "NaN", "1" * 5000])
def test_an_answer_that_isnt_json_fails(answer):
    scored = _fits({}, answer)
    assert (scored.value, scored.reason) == (0, "The answer isn't valid JSON")


def test_a_code_block_passes_only_if_allowed():
    answer = '```json\n{"a": 1}\n```\n'
    refused = _fits({"type": "object"}, answer)
    assert (refused.value, refused.reason) == (0, "The answer is in a code block")
    assert _fits({"type": "object"}, answer, allow_code_block=True).value == 1
    assert _fits({"type": "object"}, "{}", allow_code_block=True).value == 1


@pytest.mark.parametrize(
    "schema, good, bad",
    [
        ({"pattern": "^a"}, '"ab"', '"b"'),
        ({"patternProperties": {"^n": {"type": "number"}}}, '{"n1": 1}', '{"n1": ""}'),
        (
            {
                "properties": {"a": True},
                "patternProperties": {"^n": True},
                "additionalProperties": False,
            },
            '{"a": 1, "n1": 1}',
            '{"b": 1}',
        ),
        ({"additionalProperties": {"type": "number"}}, '{"a": 1}', '{"a": ""}'),
        ({"multipleOf": 0.01}, "19.99", "19.995"),
        ({"multipleOf": 0.1}, "0.3", "0.35"),
        ({"multipleOf": 7}, "14.0", "1e300"),
        ({"uniqueItems": True}, '[1, true, "1"]', '[{"a": 1}, {"a": 1.0}]'),
    ],
)
def test_the_replaced_keywords_work_as_json_schema_says(schema, good, bad):
    for dialect in checks._VALIDATORS:
        dated = {"$schema": dialect, **schema}
        if "draft-04" in dialect and True in schema.get("properties", {}).values():
            # That one has no true or false schemas.
            continue
        assert _fits(dated, good).value == 1
        assert _fits(dated, bad).value == 0


def test_a_schema_can_refer_to_itself():
    tree = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {"kids": {"items": {"$ref": "#"}}},
        "additionalProperties": False,
    }
    assert _fits(tree, '{"kids": [{"kids": []}]}').value == 1
    assert _fits(tree, '{"kids": [{"kids": [{"x": 1}]}]}').value == 0


def _doubling() -> dict:
    """Looks at the answer 2 to the power of 40 times."""
    parts = {f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}] * 2} for i in range(40)}
    return {"$ref": "#/$defs/d0", "$defs": {**parts, "d40": {"type": "number"}}}


@pytest.mark.parametrize(
    "check",
    [
        lambda: check_regex(SLOW_TEXT, SLOW_PATTERN, ignore_case=False),
        lambda: _fits({"pattern": SLOW_PATTERN}, json.dumps(SLOW_TEXT)),
        lambda: _fits(
            {"patternProperties": {SLOW_PATTERN: False}}, json.dumps({SLOW_TEXT: 1})
        ),
        lambda: _fits(
            {"patternProperties": {SLOW_PATTERN: True}, "additionalProperties": False},
            json.dumps({SLOW_TEXT: 1}),
        ),
        lambda: _fits(_doubling(), "1"),
    ],
)
def test_a_check_that_takes_too_long_is_an_error(check):
    started = time.monotonic()
    with pytest.raises(ScoringError) as caught:
        check()
    assert caught.value.code is ScoringErrorCode.TIMED_OUT
    assert time.monotonic() - started < 10


def test_a_slow_pattern_lets_other_work_go_on():
    turns = 0
    search = threading.Thread(
        target=lambda: pytest.raises(
            ScoringError, check_regex, SLOW_TEXT, SLOW_PATTERN, ignore_case=False
        )
    )
    search.start()
    while search.is_alive():
        turns += 1
        time.sleep(0.01)
    assert turns > 10


@pytest.mark.parametrize(
    "check",
    [
        lambda: _fits({}, "[" * 100_000),
        lambda: _fits({"$ref": "#"}, "1"),
        lambda: check_exact("[" * 100_000, None, [1], ignore_case=False),
    ],
)
def test_what_is_nested_too_deep_is_an_error(check):
    with pytest.raises(ScoringError) as caught:
        check()
    assert caught.value.code is ScoringErrorCode.TOO_COMPLEX


@pytest.mark.parametrize(
    "schema, message",
    [
        ({"type": "nope"}, "$.type"),
        ({"properties": {"a": {"pattern": "("}}}, "$.properties.a.pattern"),
        ({"$ref": "http://127.0.0.1/schema"}, "can't refer to others"),
        ({"$ref": "#/$defs/missing"}, "can't refer to others"),
        ({"extra": {"pattern": "("}, "$ref": "#/extra"}, "isn't valid"),
        ({"$schema": "https://example.com"}, "version of JSON Schema"),
        ({"items": {"$schema": "https://example.com"}}, "Only the whole schema"),
        ({"unevaluatedProperties": False}, "can't have unevaluatedProperties"),
        ({"items": {"unevaluatedItems": False}}, "can't have unevaluatedItems"),
        ({"minimum": 1, "$ref": "#/minimum/x"}, "can't refer to others"),
        ({"enum": [1], "$ref": "#/enum/x"}, "can't refer to others"),
        ({"enum": [1], "$ref": "#/enum/0"}, "isn't a schema"),
    ],
)
def test_a_schema_that_cant_be_used_is_refused(schema, message):
    with pytest.raises(ValueError) as caught:
        verify_schema(schema)
    assert message in str(caught.value)


@pytest.mark.parametrize(
    "pattern, text, passed",
    [
        (r"^\d+$", "42\n", False),
        (r"^\d+$", "42", True),
        (r"^\d+\s*$", "42\n", True),
        # Here it's a dollar sign.
        (r"\$", "5$ ", True),
        (r"^[$]5", "$5", True),
        (r"^[]$]5", "$5", True),
        (r"^[[:alpha:]$]5", "$5", True),
        # A backslash, and then the end.
        (r"\\$", "a\\", True),
        # Here each line has an end.
        (r"(?m)^42$", "42\n43", True),
    ],
)
def test_a_dollar_is_the_very_end(pattern, text, passed):
    assert check_regex(text, pattern, ignore_case=False).value == passed
    assert _fits({"pattern": pattern}, json.dumps(text)).value == passed


def test_a_pattern_doesnt_look_at_a_huge_answer():
    """It would take too much memory."""
    with pytest.raises(ScoringError) as caught:
        check_regex("a" * 200_001, "a", ignore_case=False)
    assert caught.value.code is ScoringErrorCode.ANSWER_TOO_LONG


def test_keywords_of_another_dialect_are_left_alone():
    old = {"$schema": "http://json-schema.org/draft-07/schema#"}
    for extra in ({"$dynamicRef": 5}, {"$dynamicRef": "#a"}, {"unevaluatedItems": 1}):
        assert _fits({**old, **extra}, "1").value == 1


def _mixed_enum() -> dict:
    """Compared in pairs, this takes the package 18 seconds."""
    values = [value for n in range(4000) for value in (n, str(n))]
    return {"$schema": "http://json-schema.org/draft-04/schema#", "enum": values}


def _chain() -> dict:
    parts = {f"d{i}": {"$anchor": f"a{i}", "$ref": f"#a{i + 1}"} for i in range(700)}
    return {"$ref": "#a0", "$defs": {**parts, "d700": {"$anchor": "a700"}}}


@pytest.mark.parametrize("make", [_mixed_enum, _chain])
def test_verifying_a_schema_has_a_time_limit(monkeypatch, make):
    monkeypatch.setattr(checks, "VERIFY_SECONDS", 1)
    started = time.monotonic()
    try:
        verify_schema(make())
    except ValueError as error:
        assert str(error) == "The schema is too complex"
    assert time.monotonic() - started < 4


def test_a_property_can_be_named_like_a_keyword():
    schema = {
        "properties": {"$ref": {"type": "string"}, "pattern": {"const": {"$ref": 5}}}
    }
    assert _fits(schema, '{"$ref": "a", "pattern": {"$ref": 5}}').value == 1


def test_a_reason_is_short_and_can_be_saved():
    scored = _fits({"type": "number"}, json.dumps({"a": "x" * 5000}))
    assert len(scored.reason) == 500
    odd = _fits({"additionalProperties": {"type": "number"}}, r'{"\ud800\u0000": ""}')
    assert "\x00" not in odd.reason
    odd.reason.encode()
