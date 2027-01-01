"""Reads test cases from an uploaded file, and says what's wrong with the rest."""

import csv
import hashlib
import io
import json
import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from itertools import islice
from typing import Any

MAX_FILE_BYTES = 10_000_000
MAX_CASES = 10_000
# In memory, a file of tiny values takes far more room than its size on disk.
MAX_LINE_LENGTH = 1_000_000
# Counts the names of fields too.
MAX_VALUES = 500_000
# Of a version's cases as JSON. It's more than a file may have because each case
# repeats the names of the columns.
MAX_SAVED_BYTES = 30_000_000
# How many invalid rows are described. The rest are only counted.
MAX_LISTED = 100
# Deeper values could fail later, in PostgreSQL or Python.
MAX_DEPTH = 50

EXPECTED = "expected"

# Otherwise a field stops at 131,072 characters.
csv.field_size_limit(MAX_FILE_BYTES)


class CaseFormat(StrEnum):
    CSV = "csv"
    JSONL = "jsonl"


class Delimiter(StrEnum):
    """What separates the cells of a CSV file."""

    COMMA = "comma"
    SEMICOLON = "semicolon"
    TAB = "tab"


_CHARACTERS = {Delimiter.COMMA: ",", Delimiter.SEMICOLON: ";", Delimiter.TAB: "\t"}


class RowProblem(StrEnum):
    WRONG_COLUMN_COUNT = "wrong_column_count"
    BAD_QUOTES = "bad_quotes"
    INVALID_JSON = "invalid_json"
    WRONG_SHAPE = "wrong_shape"
    TOO_LONG = "too_long"
    NO_INPUT = "no_input"
    INVALID_VALUE = "invalid_value"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class InvalidRow:
    """Its message never repeats the row, which can hold private data."""

    line: int
    problem: RowProblem
    message: str


@dataclass(frozen=True, slots=True)
class Case:
    input: dict[str, Any]
    expected: Any | None


@dataclass(slots=True)
class CaseFile:
    cases: list[Case] = field(default_factory=list)
    invalid_rows: list[InvalidRow] = field(default_factory=list)
    invalid_count: int = 0


class UnreadableFile(Exception):
    """A problem with the whole file, in words for the person who sent it."""


class InvalidCase(Exception):
    """Its text never repeats the case."""

    def __init__(self, problem: RowProblem, message: str) -> None:
        super().__init__(message)
        self.problem = problem


def read_cases(
    data: bytes, format: CaseFormat, delimiter: Delimiter | None = None
) -> CaseFile:
    """
    Return the file's cases and its invalid rows. Blank rows are skipped. Without a
    delimiter, a CSV file's is worked out from its first rows. Raises
    ``UnreadableFile``. It can take a second, so call it in a thread.
    """
    try:
        # Excel starts its files with a mark, which this drops.
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise UnreadableFile(
            "The file isn't UTF-8 text. In Excel, save it as CSV UTF-8"
        ) from None

    if format is CaseFormat.CSV:
        rows = _csv_rows(text, _CHARACTERS[delimiter or _find_delimiter(text)])
    else:
        rows = _jsonl_rows(text)
    file = CaseFile()
    value_count = size = 0
    first_lines: dict[bytes, int] = {}
    for count, (line, row) in enumerate(rows, start=1):
        if count > MAX_CASES:
            raise UnreadableFile(f"The file has more than {MAX_CASES:,} rows")
        try:
            if isinstance(row, InvalidCase):
                raise row
            value_count += check_case(row)
            if value_count > MAX_VALUES:
                raise UnreadableFile(f"The file has more than {MAX_VALUES:,} values")
            content = as_json(row)
            size += len(content)
            if size > MAX_SAVED_BYTES:
                raise UnreadableFile(
                    "The cases are too large together. The names of the columns count "
                    "for each row"
                )
            first = first_lines.setdefault(fingerprint(content), line)
            if first != line:
                raise InvalidCase(RowProblem.DUPLICATE, f"The same as line {first}")
        except InvalidCase as bad:
            file.invalid_count += 1
            if len(file.invalid_rows) < MAX_LISTED:
                file.invalid_rows.append(InvalidRow(line, bad.problem, str(bad)))
        else:
            file.cases.append(row)
    if not file.cases and not file.invalid_count:
        raise UnreadableFile("The file has no test cases")
    return file


def _csv_lines(text: str) -> Iterator[str]:
    """Return lines with their endings, as a quoted cell can hold several."""
    for number, line in enumerate(io.StringIO(text, newline=""), start=1):
        if len(line) > MAX_LINE_LENGTH:
            raise UnreadableFile(
                f"Line {number} has more than {MAX_LINE_LENGTH:,} characters"
            )
        yield line


def _csv_rows(text: str, delimiter: str) -> Iterator[tuple[int, Case | InvalidCase]]:
    reader = csv.reader(_csv_lines(text), delimiter=delimiter, strict=True)
    try:
        names = _column_names(next(reader, []))
    except csv.Error:
        raise UnreadableFile("The first row has misplaced quotes") from None

    while True:
        line = reader.line_num + 1
        try:
            cells = next(reader, None)
        except csv.Error:
            if reader.line_num > line:
                # It took the rows after it for its own, and where it was meant to
                # end is a guess.
                raise UnreadableFile(
                    f"A quote that opens on line {line} isn't closed properly"
                ) from None
            yield line, InvalidCase(
                RowProblem.BAD_QUOTES,
                "A quote is misplaced. Write a quote inside a quoted cell twice",
            )
            continue
        if cells is None:
            return
        if not any(cell.strip() for cell in cells):
            continue
        if len(cells) != len(names):
            yield line, InvalidCase(
                RowProblem.WRONG_COLUMN_COUNT,
                f"It has {len(cells)} columns, and the first row has {len(names)}",
            )
            continue
        values = dict(zip(names, cells))
        expected = values.pop(EXPECTED, None)
        # An empty cell is how a CSV file says that there's no right answer.
        yield line, Case(values, expected if expected and expected.strip() else None)


def _find_delimiter(text: str) -> Delimiter:
    """
    Return the separator that gives most rows as many cells as the first. Excel uses
    semicolons in countries that write 0,5.
    """
    best, best_score = Delimiter.COMMA, (0.5, 0)
    splits_names = []
    for delimiter, character in _CHARACTERS.items():
        reader = csv.reader(_csv_lines(text), delimiter=character)
        filled = (row for row in reader if any(cell.strip() for cell in row))
        widths = [len(row) for row in islice(filled, 50)]
        if not widths or widths[0] == 1:
            continue
        splits_names.append(delimiter)
        same = widths[1:].count(widths[0]) / max(len(widths) - 1, 1)
        if same > 0.5 and (same, widths[0]) > best_score:
            best, best_score = delimiter, (same, widths[0])
    if best_score[1] or splits_names in ([], [Delimiter.COMMA]):
        return best
    # A wrong guess could be saved, and a saved version can't be corrected.
    raise UnreadableFile(
        "It isn't clear what separates the columns. Set `delimiter` to comma, "
        "semicolon, or tab"
    )


def _column_names(cells: list[str]) -> list[str]:
    names = [cell.strip() for cell in cells]
    names = [EXPECTED if name.lower() == EXPECTED else name for name in names]
    if not any(names):
        raise UnreadableFile("The first row must name the columns")
    if not all(names):
        raise UnreadableFile("Every column needs a name in the first row")
    if len(set(names)) != len(names):
        raise UnreadableFile("Two columns have the same name")
    if names == [EXPECTED]:
        raise UnreadableFile("The file needs a column besides `expected`")
    return names


def _jsonl_rows(text: str) -> Iterator[tuple[int, Case | InvalidCase]]:
    # Not ``splitlines()``, which also splits at characters JSON allows in text.
    for line, content in enumerate(io.StringIO(text, newline="\n"), start=1):
        if not content.strip():
            continue
        if len(content) > MAX_LINE_LENGTH:
            yield line, InvalidCase(
                RowProblem.TOO_LONG,
                f"It has more than {MAX_LINE_LENGTH:,} characters",
            )
            continue
        try:
            yield line, _json_case(content)
        except InvalidCase as bad:
            yield line, bad


def _json_case(content: str) -> Case:
    try:
        row = json.loads(content, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise InvalidCase(RowProblem.INVALID_JSON, "It isn't valid JSON") from None
    if not isinstance(row, dict) or not isinstance(row.get("input"), dict):
        raise InvalidCase(
            RowProblem.WRONG_SHAPE, 'Write it as {"input": {...}, "expected": ...}'
        )
    if row.keys() - {"input", EXPECTED}:
        raise InvalidCase(
            RowProblem.WRONG_SHAPE, "It can only have the fields `input` and `expected`"
        )
    return Case(row["input"], row.get(EXPECTED))


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        # Python would keep only the last one.
        raise InvalidCase(RowProblem.INVALID_JSON, "It has the same field twice")
    return values


def as_json(case: Case) -> bytes:
    """
    Return a checked case as JSON, which is the same before and after it's saved.
    Comparing the values wouldn't do, as Python takes 1, 1.0 and true to be equal.
    """
    content = [_as_saved(case.input), _as_saved(case.expected)]
    return json.dumps(content, sort_keys=True, ensure_ascii=False).encode()


def fingerprint(content: bytes) -> bytes:
    """Stands for a case's JSON when looking for copies, and takes less memory."""
    return hashlib.sha256(content).digest()


def _as_saved(value: Any) -> Any:
    """Write numbers as PostgreSQL gives them back: 1e16 in full, and -0.0 as 0.0."""
    if isinstance(value, dict):
        return {name: _as_saved(part) for name, part in value.items()}
    if isinstance(value, list):
        return [_as_saved(part) for part in value]
    if isinstance(value, float):
        if value == 0:
            return 0.0
        # Python writes these with an exponent.
        if abs(value) >= 1e16:
            return int(Decimal(repr(value)))
    return value


def check_case(case: Case) -> int:
    """
    Refuse a case with nothing to ask, or that the database can't hold. Returns how
    many values it has.
    """
    if all(
        value is None or (isinstance(value, str) and not value.strip())
        for value in case.input.values()
    ):
        raise InvalidCase(RowProblem.NO_INPUT, "Its input is empty")
    if not all(name.strip() for name in case.input):
        raise InvalidCase(RowProblem.WRONG_SHAPE, "A field of its input has no name")

    count = 0
    # Each holds the values left at one level, so none are copied.
    levels: list[Iterator[Any]] = [iter((case.input, case.expected))]
    while levels:
        try:
            value = next(levels[-1])
        except StopIteration:
            levels.pop()
            continue
        count += 1
        if isinstance(value, dict):
            levels.append(part for pair in value.items() for part in pair)
        elif isinstance(value, list):
            levels.append(iter(value))
        elif isinstance(value, str):
            # The second kind is half of a character, which JSON can write.
            if "\0" in value or any("\ud800" <= c <= "\udfff" for c in value):
                raise InvalidCase(
                    RowProblem.INVALID_VALUE, "It has a character that can't be saved"
                )
        elif isinstance(value, float) and not math.isfinite(value):
            raise InvalidCase(
                RowProblem.INVALID_VALUE, "It has a number that can't be saved"
            )
        if len(levels) > MAX_DEPTH:
            raise InvalidCase(
                RowProblem.INVALID_VALUE, "Its values are nested too deeply"
            )
    return count
