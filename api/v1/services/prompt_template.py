"""
Fills in a prompt's variables. ``{{question}}`` stands for the input with that
name, ``\\{{`` for the braces themselves, and ``\\\\{{`` for a backslash before a
variable. Of three braces, the inner two are the variable's. There's nothing else to
it, so a template can't run anything.
"""

import json
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

# The possessive "*+" and "++" keep a long run of backslashes from taking minutes.
_PARTS = re.compile(
    r"""
    (?<!\\) (?P<escaped> (?:\\\\)*+ ) \\ \{\{
    | (?<!\\) (?P<backslashes> (?:\\\\)++ ) (?=\{\{)
    | \{\{ (?P<name> [^{}\n]* ) \}\}
    | \{\{ (?!\{)
    """,
    re.VERBOSE,
)


class MissingVariable(Exception):
    def __init__(self, name: str) -> None:
        super().__init__("The input has no value for a variable")
        self.name = name


def find_variables(texts: Iterable[str]) -> list[str]:
    """
    Return the names of the variables, in the order they first appear. Raises
    ``ValueError`` if a text isn't a valid template.
    """
    # A dict keeps their order, and each only once.
    return list(dict.fromkeys(name for text in texts for name in split(text)[1]))


def fill(text: str, values: Mapping[str, Any]) -> str:
    """
    Put the values in a text that ``find_variables`` accepted. Braces in a value
    stay as they are, so a test case can't change the prompt.
    """

    def value(name: str) -> str:
        if name not in values:
            raise MissingVariable(name)
        return as_text(values[name])

    return _replace(text, value)


def split(text: str) -> tuple[str, list[str]]:
    """Return a text without its variables, and their names as often as they're used."""
    names: list[str] = []

    def note(name: str) -> str:
        names.append(name)
        return ""

    return _replace(text, note), names


def as_text(value: Any) -> str:
    """Return a value as it's written in a prompt, which is as JSON if it isn't text."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _replace(text: str, value: Callable[[str], str]) -> str:
    def part(match: re.Match[str]) -> str:
        # Two backslashes before braces write one.
        if match["escaped"] is not None:
            return match["escaped"][::2] + "{{"
        if match["backslashes"]:
            return match["backslashes"][::2]
        # The messages never repeat the text, as they're logged.
        if match["name"] is None:
            raise ValueError(
                "Close each {{ with }} on the same line, or write \\{{ for the "
                "braces themselves"
            )
        name = match["name"].strip()
        if not name:
            raise ValueError("Name the variable between {{ and }}")
        return value(name)

    return _PARTS.sub(part, text)
