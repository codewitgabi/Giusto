"""
The checks that score an answer without asking a model.

People write the patterns and schemas, and some of those would take for ever. So a
check has a time limit, and a schema can't load anything from elsewhere.
"""

import json
import math
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Context, Decimal
from enum import StrEnum
from typing import Any

import regex
from jsonschema import (
    Draft4Validator,
    Draft6Validator,
    Draft7Validator,
    Draft201909Validator,
    Draft202012Validator,
    FormatChecker,
    ValidationError,
)
from jsonschema.validators import extend
from jsonschema_specifications import REGISTRY as SPECIFICATIONS
from referencing import Registry, Resource, Specification
from referencing.exceptions import Unresolvable
from referencing.jsonschema import EMPTY_REGISTRY, specification_with

from api.v1.utils.text import storable

SECONDS = 1
# A schema is verified only when it's saved, or tried.
VERIFY_SECONDS = 5
# A slow pattern takes about 200 bytes of memory for each character it looks at.
MAX_PATTERN_TEXT = 200_000
MAX_REASON_LENGTH = 500


class ScoringErrorCode(StrEnum):
    """Why there's no score, which is never the same as a fail."""

    TIMED_OUT = "timed_out"
    TOO_COMPLEX = "too_complex"
    # For a pattern.
    ANSWER_TOO_LONG = "answer_too_long"
    EXPECTED_MISSING = "expected_missing"
    EXPECTED_UNUSABLE = "expected_unusable"


class ScoringError(Exception):
    def __init__(self, code: ScoringErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True, slots=True)
class Scored:
    # 1 for a pass and 0 for a fail.
    value: float
    reason: str


def _result(passed: bool, if_passed: str, if_failed: str) -> Scored:
    # It can quote the answer.
    reason = storable(if_passed if passed else if_failed)
    if len(reason) > MAX_REASON_LENGTH:
        reason = reason[: MAX_REASON_LENGTH - 1] + "…"
    return Scored(float(passed), reason)


def check_exact(
    answer: str, text: str | None, expected: Any, *, ignore_case: bool
) -> Scored:
    """Compare the answer with a text, or else with what the case expects."""
    wanted = _wanted(text, expected)
    if isinstance(wanted, str):
        found: Any = answer.strip()
        wanted = wanted.strip()
    else:
        try:
            found = _parse(answer)
        except ValueError:
            return _result(False, "", "The answer isn't valid JSON")
    try:
        passed = _key(found, ignore_case) == _key(wanted, ignore_case)
    except RecursionError:
        raise ScoringError(ScoringErrorCode.TOO_COMPLEX) from None
    return _result(
        passed,
        "The answer is the expected value",
        "The answer isn't the expected value",
    )


def check_contains(
    answer: str, text: str | None, expected: Any, *, ignore_case: bool
) -> Scored:
    wanted = _wanted(text, expected)
    if isinstance(wanted, int | float) and not isinstance(wanted, bool):
        # An answer rarely has 42.0 for 42.
        is_whole = isinstance(wanted, float) and wanted.is_integer()
        wanted = json.dumps(int(wanted) if is_whole else wanted)
    # Every answer contains a blank text, so looking for one would show nothing.
    if not isinstance(wanted, str) or not wanted.strip():
        raise ScoringError(ScoringErrorCode.EXPECTED_UNUSABLE)
    wanted = wanted.strip()
    if ignore_case:
        answer, wanted = answer.casefold(), wanted.casefold()
    return _result(
        wanted in answer,
        "The answer contains the text",
        "The answer doesn't contain the text",
    )


def check_regex(answer: str, pattern: str, *, ignore_case: bool) -> Scored:
    flags = regex.IGNORECASE if ignore_case else 0
    passed = _limited(lambda: _search(pattern, answer, flags))
    return _result(
        passed,
        "The answer matches the pattern",
        "The answer doesn't match the pattern",
    )


def check_json_schema(
    answer: str, schema: dict[str, Any], *, allow_code_block: bool
) -> Scored:
    block = _CODE_BLOCK.fullmatch(answer.strip())
    if block and allow_code_block:
        answer = block[1]

    def check() -> Scored:
        try:
            value = _parse(answer)
        except ValueError:
            if block and not allow_code_block:
                return _result(False, "", "The answer is in a code block")
            return _result(False, "", "The answer isn't valid JSON")
        error = next(_validator(schema).iter_errors(value), None)
        if error is None:
            return _result(True, "The answer fits the schema", "")
        place = error.json_path.removeprefix("$").removeprefix(".")
        where = f"At {place}: " if place else ""
        return _result(False, "", f"{where}{error.message}")

    return _limited(check)


def verify_pattern(pattern: str) -> None:
    """Raise a ``ValueError`` if a pattern can't be used."""
    try:
        _compile(pattern)
    except regex.error as error:
        raise ValueError(f"The pattern isn't valid: {error}") from None
    except (RecursionError, MemoryError, OverflowError):
        raise ValueError("The pattern is too complex") from None


def verify_schema(schema: dict[str, Any]) -> None:
    """Raise a ``ValueError`` if a schema can't be used."""
    dialect = schema.get("$schema", _DEFAULT_DIALECT)
    kind = _VALIDATORS.get(dialect.removesuffix("#") if _is_text(dialect) else "")
    if kind is None:
        raise ValueError("The schema's $schema isn't a version of JSON Schema we know")

    def verify() -> None:
        _refuse_if_invalid(schema, kind)
        _verify_parts(schema, kind)

    try:
        _limited(verify, VERIFY_SECONDS)
    except ScoringError:
        raise ValueError("The schema is too complex") from None


def _wanted(text: str | None, expected: Any) -> Any:
    wanted = expected if text is None else text
    if wanted is None:
        raise ScoringError(ScoringErrorCode.EXPECTED_MISSING)
    return wanted


def _is_text(value: Any) -> bool:
    return isinstance(value, str)


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} isn't JSON")


def _parse(text: str) -> Any:
    """Read JSON strictly, or raise a ``ValueError``."""
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except RecursionError:
        raise ScoringError(ScoringErrorCode.TOO_COMPLEX) from None


def _key(value: Any, ignore_case: bool = False) -> Any:
    """
    Return something to compare JSON values by. In Python ``True`` equals ``1``, and
    comparing lists in pairs is slow.
    """
    match value:
        case str():
            return value.casefold() if ignore_case else value
        case bool() | None:
            return ("constant", value)
        case list():
            return ("list", tuple(_key(item, ignore_case) for item in value))
        case dict():
            return (
                "object",
                frozenset((name, _key(v, ignore_case)) for name, v in value.items()),
            )
    return value


_CODE_BLOCK = regex.compile(
    r"```(?:json)?[ \t]*\r?\n(.*)\n[ \t]*```", regex.S | regex.I
)

# When the check that's going on has to end.
_deadline: ContextVar[float] = ContextVar("check_deadline")


def _limited[T](check: Callable[[], T], seconds: float = SECONDS) -> T:
    """Carry out a check, and give up if it takes too long or too much."""
    _deadline.set(time.monotonic() + seconds)
    try:
        return check()
    except TimeoutError:
        raise ScoringError(ScoringErrorCode.TIMED_OUT) from None
    except (RecursionError, MemoryError, OverflowError):
        raise ScoringError(ScoringErrorCode.TOO_COMPLEX) from None


def _seconds_left() -> float:
    left = _deadline.get() - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


# An escaped character, a set of characters, or the end.
_ENDS = regex.compile(r"\\.|\[\^?\]?(?:\\.|\[:\^?\w+:\]|[^\]\\])*\]|\$", regex.DOTALL)
_MANY_LINES = regex.compile(r"\(\?[a-zA-Z0-9]*m")


def _compile(pattern: str, flags: int = 0) -> regex.Pattern:
    """
    In Python "$" also matches before a last line break. In JSON Schema, and for most
    people, it's the very end.
    """
    if not _MANY_LINES.search(pattern):
        pattern = _ENDS.sub(lambda m: r"\Z" if m[0] == "$" else m[0], pattern)
    return regex.compile(pattern, flags)


def _search(pattern: str, text: str, flags: int = 0) -> bool:
    if len(text) > MAX_PATTERN_TEXT:
        raise ScoringError(ScoringErrorCode.ANSWER_TOO_LONG)
    # "concurrent" lets other threads work in the meantime.
    return bool(
        _compile(pattern, flags).search(text, timeout=_seconds_left(), concurrent=True)
    )


# The package has no time limit, and matches patterns in a way that can't have one.
# So these replace each keyword that uses a pattern, or can be slow by itself. The
# refused ones can be both, and "additionalProperties" does for most schemas.


def _pattern(validator, pattern, instance, schema) -> Iterator[ValidationError]:
    if validator.is_type(instance, "string") and not _search(pattern, instance):
        yield ValidationError(f"{instance!r} doesn't match {pattern!r}")


def _pattern_properties(
    validator, patterns, instance, schema
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    for pattern, part in patterns.items():
        for name, value in instance.items():
            if _search(pattern, name):
                yield from validator.descend(
                    value, part, path=name, schema_path=pattern
                )


def _additional_properties(
    validator, allowed, instance, schema
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    known = schema.get("properties", {})
    patterns = schema.get("patternProperties", {})
    for name, value in instance.items():
        if name in known or any(_search(pattern, name) for pattern in patterns):
            continue
        if allowed is False:
            yield ValidationError(f"The property {name!r} isn't allowed")
        else:
            yield from validator.descend(value, allowed, path=name)


def _unique_items(validator, unique, instance, schema) -> Iterator[ValidationError]:
    if unique and validator.is_type(instance, "array"):
        if len({_key(item) for item in instance}) < len(instance):
            yield ValidationError("The items aren't all different")


def _multiple_of(validator, step, instance, schema) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "number"):
        return
    if math.isinf(instance):
        raise OverflowError
    # As they're written, because 19.99 divided by 0.01 isn't whole for a computer.
    if _EXACT.remainder(Decimal(str(instance)), Decimal(str(step))):
        yield ValidationError(f"{instance!r} isn't a multiple of {step!r}")


# Enough digits for any two numbers that JSON can hold here.
_EXACT = Context(prec=10_000)

_REFUSED = {"unevaluatedProperties", "unevaluatedItems"}

_REPLACED = {
    "multipleOf": _multiple_of,
    "pattern": _pattern,
    "patternProperties": _pattern_properties,
    "additionalProperties": _additional_properties,
    "uniqueItems": _unique_items,
}


def _with_limit(keyword: Callable) -> Callable:
    def check(validator, value, instance, schema) -> Iterator[ValidationError]:
        _seconds_left()
        yield from keyword(validator, value, instance, schema) or ()

    return check


def _dialect(kind: type) -> str:
    return kind.ID_OF(kind.META_SCHEMA).removesuffix("#")


_VALIDATORS = {
    _dialect(kind): extend(
        kind,
        {
            name: _with_limit(_REPLACED.get(name, keyword))
            for name, keyword in kind.VALIDATORS.items()
        },
    )
    for kind in (
        Draft202012Validator,
        Draft201909Validator,
        Draft7Validator,
        Draft6Validator,
        Draft4Validator,
    )
}
_DEFAULT_DIALECT = _dialect(Draft202012Validator)

_PATTERNS_ONLY = FormatChecker(formats=())


@_PATTERNS_ONLY.checks("regex", raises=ValueError)
def _is_pattern(value: Any) -> bool:
    if _is_text(value):
        verify_pattern(value)
    return True


def _without_dialect(schema: dict[str, Any], specification: Specification) -> Resource:
    """Left in, a "$schema" would lead to the package's own class, without a limit."""
    return specification.create_resource(
        {name: value for name, value in schema.items() if name != "$schema"}
    )


def _resolver(resource: Resource, others: Registry = EMPTY_REGISTRY) -> Any:
    """Return what finds the references in a schema."""
    address = resource.id() or ""
    # Without "crawl" each reference would search through everything again.
    return others.with_resource(address, resource).crawl().resolver(address)


def _validator(schema: dict[str, Any]) -> Any:
    """Return what checks values against a schema that was verified before."""
    dialect = schema.get("$schema", _DEFAULT_DIALECT).removesuffix("#")
    resource = _without_dialect(schema, specification_with(dialect))
    return _VALIDATORS[dialect](resource.contents, _resolver=_resolver(resource))


def _own_schemas(kind: type) -> Any:
    """Return what checks the schemas of a dialect themselves, with the time limit."""
    specification = specification_with(_dialect(kind))
    others = Registry().with_resources(
        (address, _without_dialect(own, specification_with(own["$schema"])))
        for address in SPECIFICATIONS
        if (own := SPECIFICATIONS.contents(address))
    )
    resource = _without_dialect(kind.META_SCHEMA, specification)
    return kind(
        resource.contents,
        format_checker=_PATTERNS_ONLY,
        _resolver=_resolver(resource, others),
    )


_OWN_SCHEMAS = {dialect: _own_schemas(kind) for dialect, kind in _VALIDATORS.items()}


def _refuse_if_invalid(schema: Any, kind: type) -> None:
    error = next(_OWN_SCHEMAS[_dialect(kind)].iter_errors(schema), None)
    if error is not None:
        raise ValueError(
            f"The schema isn't valid at {error.json_path}: {error.message[:300]}"
        )


def _verify_parts(schema: dict[str, Any], kind: type) -> None:
    """Look at each part of a schema that can be used, and follow its references."""
    specification = specification_with(_dialect(kind))
    resource = _without_dialect(schema, specification)
    references = {"$ref", "$dynamicRef", "$recursiveRef"} & kind.VALIDATORS.keys()
    seen: set[int] = set()
    parts = [(resource, _resolver(resource))]
    # What references lead to. Most of it is part of the schema, and so comes last.
    targets = []
    while parts or targets:
        _seconds_left()
        is_target = not parts
        part, resolver = targets.pop() if is_target else parts.pop()
        content = part.contents
        if not isinstance(content, dict) or id(content) in seen:
            continue
        seen.add(id(content))
        if is_target:
            _refuse_if_invalid(content, kind)
        if "$schema" in content:
            raise ValueError("Only the whole schema can have a $schema")
        if refused := _REFUSED & content.keys() & kind.VALIDATORS.keys():
            raise ValueError(f"A schema can't have {min(refused)} in Giusto")
        for name in references & content.keys():
            try:
                found = resolver.lookup(content[name])
            # The last two are for a path through something that has no parts.
            except (Unresolvable, TypeError, ValueError):
                raise ValueError(
                    f"The schema has no {content[name]!r}. It can't refer to others."
                ) from None
            if not isinstance(found.contents, dict | bool):
                raise ValueError(f"{content[name]!r} isn't a schema")
            targets.append(
                (specification.create_resource(found.contents), found.resolver)
            )
        for inner in part.subresources():
            parts.append((inner, resolver.in_subresource(inner)))
