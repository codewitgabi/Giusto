import asyncio
import uuid
from collections.abc import AsyncIterable
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import insert, select
from sqlalchemy.dialects.postgresql import insert as upsert

from api.database import AppSession
from api.v1.models import Dataset, DatasetVersion, TestCase
from api.v1.services.case_file import (
    MAX_FILE_BYTES,
    Case,
    CaseFile,
    CaseFormat,
    Delimiter,
    UnreadableFile,
    read_cases,
)
from api.v1.utils.exceptions import APIError

# Preparing rows holds up other requests, so it's done a few at a time.
ROWS_AT_ONCE = 500
# Each can need over 100 MB of memory until its cases are saved.
UPLOADS_AT_ONCE = 2


@dataclass(frozen=True, slots=True)
class Upload:
    dataset: Dataset
    version: DatasetVersion
    file: CaseFile


class DatasetService:
    def __init__(self) -> None:
        self._uploads = asyncio.Semaphore(UPLOADS_AT_ONCE)

    async def upload(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        name: str,
        format: CaseFormat,
        content: AsyncIterable[bytes],
        *,
        skip_invalid: bool,
        delimiter: Delimiter | None = None,
    ) -> Upload:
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
        data = await self._receive(content)
        async with self._uploads:
            file = await self._read(data, format, delimiter, skip_invalid=skip_invalid)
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
            version = await self._add_version(session, dataset, 1, file.cases)
            await session.commit()
            return Upload(dataset, version, file)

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

    async def _read(
        self,
        data: bytes,
        format: CaseFormat,
        delimiter: Delimiter | None,
        *,
        skip_invalid: bool,
    ) -> CaseFile:
        try:
            file = await asyncio.to_thread(read_cases, data, format, delimiter)
        except UnreadableFile as error:
            raise APIError(400, "unreadable_file", str(error)) from None
        if file.invalid_count and not (skip_invalid and file.cases):
            raise APIError(
                400,
                "invalid_rows",
                "Nothing was saved, because some rows are invalid",
                invalid_rows=file.invalid_rows,
                invalid_count=file.invalid_count,
            )
        return file

    async def _add_version(
        self, session: AppSession, dataset: Dataset, number: int, cases: list[Case]
    ) -> DatasetVersion:
        """Add a version with its cases. Both must be saved in one transaction."""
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
        return version

    @staticmethod
    def _name_taken() -> APIError:
        return APIError(409, "name_taken", "The project has a dataset with this name")


dataset_service = DatasetService()

__all__ = ["dataset_service"]
