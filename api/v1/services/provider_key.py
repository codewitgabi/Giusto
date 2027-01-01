import uuid
from collections.abc import Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from api.database import AppSession
from api.v1.models import Provider, ProviderKey
from api.v1.models.base import utc_now
from api.v1.utils.config import config
from api.v1.utils.encryption import (
    DecryptionError,
    EncryptionNotConfigured,
    decrypt,
    encrypt,
)
from api.v1.utils.exceptions import APIError


class ProviderKeyService:
    async def save(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        provider: Provider,
        key: str,
    ) -> ProviderKey:
        """Save a project's key for a provider, replacing the one it had."""
        try:
            encrypted_key = encrypt(key, self._context(project_id, provider))
        except EncryptionNotConfigured:
            raise APIError(
                503,
                "encryption_not_configured",
                "Set ENCRYPTION_KEYS on the server before saving provider keys",
            ) from None
        new = {"encrypted_key": encrypted_key, "updated_at": utc_now()}
        saved = await session.scalar(
            insert(ProviderKey)
            .values(project_id=project_id, provider=provider, **new)
            .on_conflict_do_update(
                index_elements=[ProviderKey.project_id, ProviderKey.provider], set_=new
            )
            .returning(ProviderKey),
            execution_options={"populate_existing": True},
        )
        await session.commit()
        return saved

    async def list_all(
        self, session: AppSession, project_id: uuid.UUID
    ) -> Sequence[ProviderKey]:
        keys = await session.scalars(
            select(ProviderKey)
            .where(ProviderKey.project_id == project_id)
            .order_by(ProviderKey.provider)
        )
        return keys.all()

    async def remove(
        self, session: AppSession, project_id: uuid.UUID, provider: Provider
    ) -> bool:
        """Delete a key. Returns False if the project has none for the provider."""
        result = await session.execute(
            delete(ProviderKey).where(
                ProviderKey.project_id == project_id, ProviderKey.provider == provider
            )
        )
        await session.commit()
        return result.rowcount > 0

    async def read(
        self, session: AppSession, project_id: uuid.UUID, provider: Provider
    ) -> str | None:
        """
        Return the key itself, only for calling the provider. Never log it or
        put it in a response. Raises ``DecryptionError`` if it can't be read.
        """
        encrypted_key = await session.scalar(
            select(ProviderKey.encrypted_key).where(
                ProviderKey.project_id == project_id, ProviderKey.provider == provider
            )
        )
        if encrypted_key is None:
            return None
        return decrypt(encrypted_key, self._context(project_id, provider))

    async def reencrypt_all(
        self, session: AppSession, *, remove_unreadable: bool = False
    ) -> tuple[int, list[ProviderKey]]:
        """
        Encrypt every key again with the first of ``ENCRYPTION_KEYS``. Returns how
        many were, and the ones that no listed key can read. If there are any of
        those, nothing changes unless they may be removed.
        """
        # Without this, every key would count as unreadable and could be removed.
        if not config.encryption_keys:
            raise EncryptionNotConfigured
        rows = (await session.scalars(select(ProviderKey).with_for_update())).all()
        keys, unreadable = {}, []
        for row in rows:
            context = self._context(row.project_id, row.provider)
            try:
                keys[row.id] = encrypt(decrypt(row.encrypted_key, context), context)
            except DecryptionError:
                unreadable.append(row)
        if unreadable and not remove_unreadable:
            return 0, unreadable

        for row_id, encrypted_key in keys.items():
            await session.execute(
                update(ProviderKey)
                .where(ProviderKey.id == row_id)
                .values(
                    encrypted_key=encrypted_key,
                    # Kept, as this is when the person saved their key.
                    updated_at=ProviderKey.updated_at,
                )
                .execution_options(synchronize_session=False)
            )
        for row in unreadable:
            await session.delete(row)
        await session.commit()
        return len(keys), unreadable

    @staticmethod
    def _context(project_id: uuid.UUID, provider: Provider) -> str:
        return f"provider_key:{project_id}:{provider}"


provider_key_service = ProviderKeyService()

__all__ = ["provider_key_service"]
