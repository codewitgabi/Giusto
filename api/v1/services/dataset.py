import asyncio
import uuid
from collections.abc import AsyncIterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import delete, func, insert, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.exc import IntegrityError

from api.database import AppSession
from api.v1.models import Dataset, DatasetVersion, TestCase
from api.v1.services.case_file import (
    MAX_CASES,
    MAX_FILE_BYTES,
    MAX_LINE_LENGTH,
    MAX_SAVED_BYTES,
    MAX_VALUES,
    Case,
    CaseFile,
    CaseFormat,
    Delimiter,
    InvalidCase,
    RowProblem,
    UnreadableFile,
    as_json,
    check_case,
    fingerprint,
    read_cases,
)
from api.v1.utils.exceptions import APIError

# Preparing rows holds up other requests, so it's done a few at a time.
ROWS_AT_ONCE = 500
# Each can need over 100 MB of memory until its cases are saved.
SAVES_AT_ONCE = 2


@dataclass(frozen=True, slots=True)
class CaseUpload:
    """A file that's still arriving, and how to read it."""

    content: AsyncIterable[bytes]
    format: CaseFormat
    delimiter: Delimiter | None
    skip_invalid: bool


@dataclass(frozen=True, slots=True)
class CaseEdits:
    """Changes to a version's cases, which are named by their ids in it."""

    add: Sequence[Case]
    change: Sequence[tuple[uuid.UUID, Case]]
    remove: Sequence[uuid.UUID]


@dataclass(frozen=True, slots=True)
class SavedVersion:
    dataset: Dataset
    version: DatasetVersion
    case_count: int


@dataclass(frozen=True, slots=True)
class EditProblem:
    """What's wrong with one edit, such as the second one to ``add``."""

    field: str
    message: str
    type: str


# A version's cases are numbered from 0 without gaps, so the last one tells how many
# there are. Counting them would read every one.
_CASE_COUNT = (
    select(func.coalesce(func.max(TestCase.position) + 1, 0))
    .where(TestCase.dataset_version_id == DatasetVersion.id)
    .correlate(DatasetVersion)
    .scalar_subquery()
)


class DatasetService:
    def __init__(self) -> None:
        self._saves = asyncio.Semaphore(SAVES_AT_ONCE)

    async def upload(
        self, session: AppSession, project_id: uuid.UUID, name: str, upload: CaseUpload
    ) -> tuple[SavedVersion, CaseFile]:
        """
        Save a file's test cases as the first version of a new dataset. The file
        itself isn't kept. Unless told to skip invalid rows, nothing is saved if
        there are any, or a run could use fewer cases than people think.
        """
        taken = await session.scalar(
            select(Dataset.id).where(
                Dataset.project_id == project_id, Dataset.name == name
            )
        )
        if taken:
            raise self._name_taken()
        # Gives the database connection back while the file arrives.
        await session.commit()
        data = await self._receive(upload.content)
        async with self._saves:
            file = await self._read(data, upload)
            # Someone can take the name in the meantime.
            dataset = await session.scalar(
                upsert(Dataset)
                .values(project_id=project_id, name=name)
                .on_conflict_do_nothing(
                    index_elements=[Dataset.project_id, Dataset.name]
                )
                .returning(Dataset)
            )
            if dataset is None:
                raise self._name_taken()
            return await self._save(session, dataset, 1, file.cases), file

    async def upload_version(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        dataset_id: uuid.UUID,
        upload: CaseUpload,
    ) -> tuple[SavedVersion, CaseFile]:
        """Save a file's test cases as a dataset's next version, replacing them all."""
        await self.get(session, project_id, dataset_id)
        await session.commit()
        data = await self._receive(upload.content)
        async with self._saves:
            file = await self._read(data, upload)
            dataset, last = await self._lock(session, project_id, dataset_id)
            number = last.number + 1
            return await self._save(session, dataset, number, file.cases), file

    async def edit(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        dataset_id: uuid.UUID,
        base_version: int,
        edits: CaseEdits,
    ) -> SavedVersion:
        """
        Save a version's cases with some changes, as the next version. Refused if
        it isn't the last version anymore, or someone's newer changes would be lost.
        """
        await self.get(session, project_id, dataset_id)
        await session.commit()
        async with self._saves:
            dataset, last = await self._lock(session, project_id, dataset_id)
            if last.number != base_version:
                raise APIError(
                    409,
                    "version_outdated",
                    "The dataset has another version since this one",
                    last_version=last.number,
                )
            rows = await session.stream(
                select(TestCase.id, TestCase.input, TestCase.expected)
                .where(TestCase.dataset_version_id == last.id)
                .order_by(TestCase.position)
                .execution_options(yield_per=ROWS_AT_ONCE)
            )
            saved = {row.id: Case(row.input, row.expected) async for row in rows}
            cases, problems = await asyncio.to_thread(_apply, saved, edits)
            if problems:
                raise APIError(
                    422,
                    "invalid_edits",
                    "Nothing was saved, because some edits are invalid",
                    errors=problems,
                )
            return await self._save(session, dataset, last.number + 1, cases)

    async def get(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        dataset_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Dataset:
        """
        Return a dataset. Raises a 404 if the project has no such one. Locked, no
        one else can change or delete it until the transaction ends.
        """
        query = (
            select(Dataset)
            .where(Dataset.id == dataset_id, Dataset.project_id == project_id)
            .execution_options(populate_existing=True)
        )
        dataset = await session.scalar(query.with_for_update() if lock else query)
        if dataset is None:
            raise APIError(404, "not_found")
        return dataset

    async def list_all(
        self, session: AppSession, project_id: uuid.UUID
    ) -> list[SavedVersion]:
        """Return a project's datasets by name, each with its last version."""
        last = (
            select(DatasetVersion)
            .where(DatasetVersion.project_id == project_id)
            .ext(distinct_on(DatasetVersion.dataset_id))
            .order_by(DatasetVersion.dataset_id, DatasetVersion.number.desc())
        ).subquery()
        rows = await session.execute(
            select(Dataset, DatasetVersion, _CASE_COUNT)
            .join(DatasetVersion, DatasetVersion.dataset_id == Dataset.id)
            .join(last, last.c.id == DatasetVersion.id)
            .where(Dataset.project_id == project_id)
            .order_by(Dataset.name)
        )
        return [SavedVersion(*row) for row in rows]

    async def list_versions(
        self, session: AppSession, project_id: uuid.UUID, dataset_id: uuid.UUID
    ) -> list[SavedVersion]:
        """Return a dataset's versions, newest first."""
        dataset = await self.get(session, project_id, dataset_id)
        rows = await session.execute(
            select(DatasetVersion, _CASE_COUNT)
            .where(DatasetVersion.dataset_id == dataset.id)
            .order_by(DatasetVersion.number.desc())
        )
        return [SavedVersion(dataset, *row) for row in rows]

    async def list_cases(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        dataset_id: uuid.UUID,
        number: int,
        *,
        start: int,
        limit: int,
    ) -> Sequence[TestCase]:
        """Return a version's cases in order, from a position."""
        version_id = await session.scalar(
            select(DatasetVersion.id).where(
                DatasetVersion.project_id == project_id,
                DatasetVersion.dataset_id == dataset_id,
                DatasetVersion.number == number,
            )
        )
        if version_id is None:
            raise APIError(404, "not_found")
        cases = await session.scalars(
            select(TestCase)
            .where(
                TestCase.dataset_version_id == version_id, TestCase.position >= start
            )
            .order_by(TestCase.position)
            .limit(limit)
        )
        return cases.all()

    async def rename(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        dataset_id: uuid.UUID,
        name: str,
    ) -> Dataset:
        dataset = await self.get(session, project_id, dataset_id, lock=True)
        dataset.name = name
        try:
            await session.commit()
        except IntegrityError:
            # The name is all that changed.
            raise self._name_taken() from None
        return dataset

    async def remove(
        self, session: AppSession, project_id: uuid.UUID, dataset_id: uuid.UUID
    ) -> None:
        """Delete a dataset with all its versions, unless a run has used one."""
        dataset = await self.get(session, project_id, dataset_id, lock=True)
        try:
            await session.execute(delete(Dataset).where(Dataset.id == dataset.id))
            await session.commit()
        except IntegrityError:
            raise APIError(
                409,
                "dataset_in_use",
                "A run has used this dataset, and its results need the cases",
            ) from None

    async def _lock(
        self, session: AppSession, project_id: uuid.UUID, dataset_id: uuid.UUID
    ) -> tuple[Dataset, DatasetVersion]:
        """
        Return a dataset and its last version, and hold off other new versions until
        the transaction ends.
        """
        dataset = await self.get(session, project_id, dataset_id, lock=True)
        # Read after the lock, or it could miss a version that was being saved.
        last = await session.scalar(
            select(DatasetVersion)
            .where(DatasetVersion.dataset_id == dataset.id)
            .order_by(DatasetVersion.number.desc())
            .limit(1)
        )
        return dataset, last

    async def _receive(self, content: AsyncIterable[bytes]) -> bytes:
        data = bytearray()
        async for chunk in content:
            data += chunk
            if len(data) > MAX_FILE_BYTES:
                raise APIError(
                    413,
                    "file_too_large",
                    f"The file is larger than {MAX_FILE_BYTES // 1_000_000} MB",
                )
        return bytes(data)

    async def _read(self, data: bytes, upload: CaseUpload) -> CaseFile:
        try:
            file = await asyncio.to_thread(
                read_cases, data, upload.format, upload.delimiter
            )
        except UnreadableFile as error:
            raise APIError(400, "unreadable_file", str(error)) from None
        if file.invalid_count and not (upload.skip_invalid and file.cases):
            raise APIError(
                400,
                "invalid_rows",
                "Nothing was saved, because some rows are invalid",
                invalid_rows=file.invalid_rows,
                invalid_count=file.invalid_count,
            )
        return file

    async def _save(
        self, session: AppSession, dataset: Dataset, number: int, cases: list[Case]
    ) -> SavedVersion:
        """Save a version and its cases, in the one transaction that may add them."""
        version = DatasetVersion(
            project_id=dataset.project_id, dataset_id=dataset.id, number=number
        )
        session.add(version)
        await session.flush()
        for batch in batched(enumerate(cases), ROWS_AT_ONCE):
            await session.execute(
                insert(TestCase),
                [
                    {
                        "project_id": dataset.project_id,
                        "dataset_version_id": version.id,
                        "position": position,
                        "input": case.input,
                        "expected": case.expected,
                    }
                    for position, case in batch
                ],
            )
        await session.commit()
        return SavedVersion(dataset, version, len(cases))

    @staticmethod
    def _name_taken() -> APIError:
        return APIError(409, "name_taken", "The project has a dataset with this name")


def _apply(
    saved: Mapping[uuid.UUID, Case], edits: CaseEdits
) -> tuple[list[Case], list[EditProblem]]:
    """
    Return the cases after the edits, in order and with new ones last, and what's
    wrong with the edits. It can take a second, so call it in a thread.
    """
    problems = []
    cases = dict(saved)
    named = [(f"change.{n}", case_id) for n, (case_id, _) in enumerate(edits.change)]
    named += [(f"remove.{n}", case_id) for n, case_id in enumerate(edits.remove)]
    seen = set()
    for field, case_id in named:
        if case_id not in saved:
            message = "The version has no such case"
            problems.append(EditProblem(field, message, "case_not_found"))
        elif case_id in seen:
            message = "Another edit has the same case"
            problems.append(EditProblem(field, message, "edited_twice"))
        seen.add(case_id)
    if problems:
        return [], problems

    for case_id in edits.remove:
        del cases[case_id]
    edited = {}
    for n, (case_id, case) in enumerate(edits.change):
        cases[case_id] = case
        edited[f"change.{n}"] = case
    for n, case in enumerate(edits.add):
        edited[f"add.{n}"] = case

    changed = {case_id for case_id, _ in edits.change}
    kept = [case for case_id, case in cases.items() if case_id not in changed]
    value_count = sum(check_case(case) for case in kept)
    size = 0
    contents = set()
    for case in kept:
        content = as_json(case)
        size += len(content)
        contents.add(fingerprint(content))
    for field, case in edited.items():
        try:
            value_count += check_case(case)
            content = as_json(case)
            size += len(content)
            if len(content.decode()) > MAX_LINE_LENGTH:
                raise InvalidCase(
                    RowProblem.TOO_LONG,
                    f"It has more than {MAX_LINE_LENGTH:,} characters",
                )
            if fingerprint(content) in contents:
                raise InvalidCase(RowProblem.DUPLICATE, "Another case is the same")
            contents.add(fingerprint(content))
        except InvalidCase as error:
            problems.append(EditProblem(field, str(error), error.problem))

    final = [*cases.values(), *edits.add]
    for too_many, limit in (
        (len(final) > MAX_CASES, f"{MAX_CASES:,} cases"),
        (value_count > MAX_VALUES, f"{MAX_VALUES:,} values"),
        (size > MAX_SAVED_BYTES, f"{MAX_SAVED_BYTES // 1_000_000} MB of cases"),
    ):
        if too_many:
            message = f"The version would have more than {limit}"
            problems.append(EditProblem("add", message, "too_many"))
    if not final:
        message = "The version would have no cases"
        problems.append(EditProblem("remove", message, "no_cases"))
    return final, problems


dataset_service = DatasetService()

__all__ = ["dataset_service"]
