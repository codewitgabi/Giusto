import asyncio
import importlib
from typing import TYPE_CHECKING

import httpx2

from api.v1.models import Provider
from api.v1.services.providers.access import Access, check_key
from api.v1.services.providers.network import PublicTransport
from api.v1.services.providers.shapes import Answer, ModelCall

if TYPE_CHECKING:
    from api.v1.services.providers.adapter import Adapter


class ProviderService:
    def __init__(self) -> None:
        self._adapter: "Adapter | None" = None

    async def call(self, call: ModelCall, access: Access) -> Answer:
        """Call a model once. Raises ``ProviderError`` if there's no answer."""
        if self._adapter is None:
            # Importing the library takes seconds, so nothing waits for it at startup.
            module = await asyncio.to_thread(
                importlib.import_module, "api.v1.services.providers.adapter"
            )
            # Another call may have finished this first.
            if self._adapter is None:
                self._adapter = module.Adapter(
                    self._transport(), self._custom_transport()
                )
        return await self._adapter.call(call, access)

    async def check_key(self, access: Access) -> None:
        """Raises ``ProviderError`` if the provider says that the key is wrong."""
        custom = access.provider is Provider.CUSTOM
        transport = self._custom_transport() if custom else self._transport()
        async with httpx2.AsyncClient(transport=transport) as http:
            await check_key(access, http)

    async def close(self) -> None:
        if self._adapter is not None:
            await self._adapter.close()
            self._adapter = None

    # Tests replace these two to stand in for the providers.

    def _transport(self) -> httpx2.AsyncBaseTransport | None:
        return None

    def _custom_transport(self) -> httpx2.AsyncBaseTransport:
        return PublicTransport()


provider_service = ProviderService()

__all__ = ["provider_service"]
