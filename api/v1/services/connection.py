import uuid
from collections.abc import Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from api.database import AppSession
from api.v1.models import Connection, ModelPrice, Provider
from api.v1.models.base import utc_now
from api.v1.services.providers import (
    Access,
    ErrorCode,
    ProviderError,
    provider_service,
)
from api.v1.utils.config import config
from api.v1.utils.encryption import (
    DecryptionError,
    EncryptionNotConfigured,
    decrypt,
    encrypt,
)
from api.v1.utils.exceptions import APIError


class ConnectionService:
    async def save(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        name: str,
        provider: Provider,
        *,
        key: str | None,
        base_url: str | None = None,
    ) -> Connection:
        """
        Save a connection, replacing the one with its name. A new address never
        gets the old key, which its new owner could then read, or the old prices.
        """
        if name in list(Provider) and name != provider:
            raise APIError(
                422, "name_reserved", f"Only a connection to {name} can have that name"
            )
        encrypted_key = None
        if key is not None:
            try:
                encrypted_key = encrypt(
                    key, self._context(project_id, name, provider, base_url)
                )
            except EncryptionNotConfigured:
                raise APIError(
                    503,
                    "encryption_not_configured",
                    "Set ENCRYPTION_KEYS on the server before saving provider keys",
                ) from None
        before = (
            await session.execute(
                select(
                    Connection.id,
                    Connection.provider,
                    Connection.base_url,
                    Connection.updated_at,
                ).where(Connection.project_id == project_id, Connection.name == name)
            )
        ).one_or_none()
        # Gives the database connection back while the provider answers.
        await session.commit()
        await self._check(Access(provider, key, base_url))

        new = {
            "provider": provider,
            "base_url": base_url,
            "encrypted_key": encrypted_key,
            "updated_at": utc_now(),
        }
        if before is None:
            statement = (
                insert(Connection)
                .values(project_id=project_id, name=name, **new)
                .on_conflict_do_nothing(
                    index_elements=[Connection.project_id, Connection.name]
                )
            )
        else:
            statement = (
                update(Connection)
                .where(
                    Connection.id == before.id,
                    Connection.updated_at == before.updated_at,
                )
                .values(**new)
                .execution_options(synchronize_session=False)
            )
        saved = await session.scalar(
            statement.returning(Connection),
            execution_options={"populate_existing": True},
        )
        if saved is None:
            # Someone saved or removed it during the check, and theirs is newer.
            raise APIError(
                409, "connection_changed", "The connection changed while it was saved"
            )
        if before and (before.provider, before.base_url) != (provider, base_url):
            # Another service has other prices, and this one's may have been zero.
            await session.execute(
                delete(ModelPrice).where(ModelPrice.connection_id == saved.id)
            )
        await session.commit()
        return saved

    async def list_all(
        self, session: AppSession, project_id: uuid.UUID
    ) -> Sequence[Connection]:
        connections = await session.scalars(
            select(Connection)
            .where(Connection.project_id == project_id)
            .order_by(Connection.name)
        )
        return connections.all()

    async def remove(
        self, session: AppSession, project_id: uuid.UUID, name: str
    ) -> bool:
        """Delete a connection. Returns False if the project has none by that name."""
        result = await session.execute(
            delete(Connection).where(
                Connection.project_id == project_id, Connection.name == name
            )
        )
        await session.commit()
        return result.rowcount > 0

    async def read(
        self, session: AppSession, project_id: uuid.UUID, name: str
    ) -> Access | None:
        """
        Return what's needed to call the provider, with the key itself. Never log
        the key or put it in a response. Raises ``DecryptionError`` if it can't be
        read.
        """
        row = await session.scalar(
            select(Connection)
            .where(Connection.project_id == project_id, Connection.name == name)
            .execution_options(populate_existing=True)
        )
        if row is None:
            return None
        key = None
        if row.encrypted_key is not None:
            key = decrypt(row.encrypted_key, self._row_context(row))
        return Access(row.provider, key, row.base_url)

    async def reencrypt_all(
        self, session: AppSession, *, remove_unreadable: bool = False
    ) -> tuple[int, list[Connection]]:
        """
        Encrypt every key again with the first of ``ENCRYPTION_KEYS``. Returns how
        many were, and the ones that no listed key can read. If there are any of
        those, nothing changes unless they may be removed.
        """
        # Without this, every key would count as unreadable and could be removed.
        if not config.encryption_keys:
            raise EncryptionNotConfigured
        rows = (
            await session.scalars(
                select(Connection)
                .where(Connection.encrypted_key.is_not(None))
                .with_for_update()
            )
        ).all()
        keys, unreadable = {}, []
        for row in rows:
            context = self._row_context(row)
            try:
                keys[row.id] = encrypt(decrypt(row.encrypted_key, context), context)
            except DecryptionError:
                unreadable.append(row)
        if unreadable and not remove_unreadable:
            return 0, unreadable

        for row_id, encrypted_key in keys.items():
            await session.execute(
                update(Connection)
                .where(Connection.id == row_id)
                .values(
                    encrypted_key=encrypted_key,
                    # Kept, as this is when the person saved their key.
                    updated_at=Connection.updated_at,
                )
                .execution_options(synchronize_session=False)
            )
        for row in unreadable:
            await session.delete(row)
        await session.commit()
        return len(keys), unreadable

    async def _check(self, access: Access) -> None:
        try:
            await provider_service.check_key(access)
        except ProviderError as error:
            if error.code is ErrorCode.ADDRESS_NOT_ALLOWED:
                raise APIError(
                    422,
                    "address_not_allowed",
                    "Use a public address with https, or ask the server's owner to "
                    "set ALLOW_PRIVATE_ADDRESSES",
                ) from None
            raise APIError(422, "key_refused", str(error)) from None

    def _row_context(self, row: Connection) -> str:
        return self._context(row.project_id, row.name, row.provider, row.base_url)

    @staticmethod
    def _context(
        project_id: uuid.UUID, name: str, provider: Provider, base_url: str | None
    ) -> str:
        """
        Everything that decides where a key is sent, so that changing any of it in
        the database makes the key unreadable.
        """
        context = f"provider_key:{project_id}:{name}"
        if name == provider and base_url is None:
            # As it was before connections had names, so older keys still open.
            return context
        return f"{context}:{provider}:{base_url or ''}"


connection_service = ConnectionService()

__all__ = ["connection_service"]
