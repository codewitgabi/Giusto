"""
Works out what a run would send and cost, without calling a model or keeping the
filled-in prompts, which together can take gigabytes.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from api.v1.models import OutputBasis
from api.v1.services.prompt_template import as_text, split
from api.v1.services.providers import Price, Tokens

# English has about 4 characters for each token. Other scripts can need one for
# each, so this can be too high for them, but rarely too low.
CHARACTERS_PER_TOKEN = 4
# What providers add around each message.
TOKENS_PER_MESSAGE = 4
# More than any model reads. A short prompt that repeats a long input could
# otherwise fill the worker's memory.
MAX_PROMPT_CHARACTERS = 10_000_000
# For a prompt that has no answers yet. Models that think use some before they answer.
GUESSED_OUTPUT_TOKENS = 1000
# How many of the cases with a problem are named.
MAX_LISTED = 10


class RunProblemType(StrEnum):
    MISSING_INPUT = "missing_input"
    BLANK_MESSAGE = "blank_message"
    PROMPT_TOO_LONG = "prompt_too_long"
    CONNECTION_NOT_FOUND = "connection_not_found"
    PRICE_MISSING = "price_missing"
    UNSUPPORTED_SETTING = "unsupported_setting"


@dataclass(slots=True)
class RunProblem:
    """Why a run can't start. The message never holds text from a prompt."""

    type: RunProblemType
    message: str
    # Set for a missing input.
    variable: str | None = None
    # Set for a problem with some of the cases. Positions count from 0.
    case_count: int | None = None
    first_positions: list[int] | None = None


@dataclass(frozen=True, slots=True)
class Estimate:
    """For all of a version's answers in a run that have to be bought."""

    answers: int
    input_tokens: int
    output_tokens: int
    # Also given if none has to be bought.
    input_tokens_per_answer: int
    output_tokens_per_answer: int
    output_basis: OutputBasis
    cost_usd: Decimal
    # None if the prompt doesn't limit its output.
    highest_cost_usd: Decimal | None


@dataclass(frozen=True, slots=True)
class _Size:
    characters: int
    # In parts of a token, so that sizes can be added before they're rounded.
    weight: int
    is_blank: bool

    @classmethod
    def of(cls, text: str) -> "_Size":
        plain = len(text.encode("ascii", "ignore"))
        others = len(text) - plain
        return cls(
            characters=len(text),
            weight=plain + others * CHARACTERS_PER_TOKEN,
            is_blank=not text.strip(),
        )


@dataclass
class _Found:
    """The cases with one problem."""

    count: int = 0
    first: list[int] = field(default_factory=list)

    def add(self, position: int) -> None:
        self.count += 1
        if len(self.first) < MAX_LISTED:
            self.first.append(position)


def _average(counts: Counter[int]) -> int:
    """Return the average of numbers that each occur this often, rounded up."""
    total = sum(number * count for number, count in counts.items())
    return -(-total // max(counts.total(), 1))


class PromptMeasure:
    """Measures a prompt as each test case would fill it in."""

    def __init__(self, messages: Sequence[Mapping[str, str]]) -> None:
        self._uses: Counter[str] = Counter()
        self._characters = 0
        self._weight = (
            len(messages) * TOKENS_PER_MESSAGE * CHARACTERS_PER_TOKEN
            # Rounds up.
            + CHARACTERS_PER_TOKEN
            - 1
        )
        # The variables of each message that has no other text.
        self._only_variables: list[set[str]] = []
        for message in messages:
            text, names = split(message["content"])
            size = _Size.of(text)
            self._uses.update(names)
            self._characters += size.characters
            self._weight += size.weight
            if size.is_blank:
                self._only_variables.append(set(names))
        # How many new answers need a prompt with each number of tokens.
        self.input_tokens: Counter[int] = Counter()
        self._reused_input_tokens: Counter[int] = Counter()
        self._missing: dict[str, _Found] = {name: _Found() for name in self._uses}
        self._blank = _Found()
        self._too_long = _Found()

    def add(
        self,
        position: int,
        values: Mapping[str, Any],
        answers: int = 1,
        reused_answers: int = 0,
    ) -> None:
        """Measure a case, which needs this many new answers, and reuses others."""
        missing = [name for name in self._uses if name not in values]
        for name in missing:
            self._missing[name].add(position)
        if missing:
            return
        sizes = {name: _Size.of(as_text(values[name])) for name in self._uses}
        if any(
            all(sizes[name].is_blank for name in names)
            for names in self._only_variables
        ):
            self._blank.add(position)
            return
        characters = self._characters
        weight = self._weight
        for name, uses in self._uses.items():
            characters += sizes[name].characters * uses
            weight += sizes[name].weight * uses
        if characters > MAX_PROMPT_CHARACTERS:
            self._too_long.add(position)
            return
        size = weight // CHARACTERS_PER_TOKEN
        if answers:
            self.input_tokens[size] += answers
        if reused_answers:
            self._reused_input_tokens[size] += reused_answers

    def problems(self) -> list[RunProblem]:
        found = [
            (RunProblemType.MISSING_INPUT, "have no value for a variable", name, cases)
            for name, cases in self._missing.items()
        ]
        found += [
            (RunProblemType.BLANK_MESSAGE, "leave a message blank", None, self._blank),
            (
                RunProblemType.PROMPT_TOO_LONG,
                f"make the prompt longer than {MAX_PROMPT_CHARACTERS:,} characters",
                None,
                self._too_long,
            ),
        ]
        return [
            RunProblem(
                type=type,
                message=f"Some cases {what}",
                variable=variable,
                case_count=cases.count,
                first_positions=cases.first,
            )
            for type, what, variable, cases in found
            if cases.count
        ]

    def estimate(
        self,
        price: Price,
        *,
        past_output_tokens: int | None,
        max_output_tokens: int | None,
    ) -> Estimate:
        """Return the cost of the new answers. Slow, so call it in a thread."""
        if past_output_tokens is not None:
            basis, output = OutputBasis.PAST_ANSWERS, past_output_tokens
        else:
            basis, output = OutputBasis.GUESS, GUESSED_OUTPUT_TOKENS
        if max_output_tokens is not None:
            output = min(output, max_output_tokens)
        answers = self.input_tokens.total()

        def total(tokens_per_answer: int) -> Decimal:
            # Each on its own, as a long prompt can have another price.
            return sum(
                (
                    price.cost(Tokens(input=size, output=tokens_per_answer)) * count
                    for size, count in self.input_tokens.items()
                ),
                Decimal(0),
            )

        return Estimate(
            answers=answers,
            input_tokens=sum(size * count for size, count in self.input_tokens.items()),
            output_tokens=output * answers,
            # Those that are reused say something only if there are no others.
            input_tokens_per_answer=_average(
                self.input_tokens or self._reused_input_tokens
            ),
            output_tokens_per_answer=output,
            output_basis=basis,
            cost_usd=total(output),
            highest_cost_usd=(
                None if max_output_tokens is None else total(max_output_tokens)
            ),
        )
