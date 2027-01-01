import asyncio
import importlib
from typing import TYPE_CHECKING

from api.v1.services.providers.shapes import Answer, ModelCall

if TYPE_CHECKING:
    import httpx2

    from api.v1.services.providers.adapter import Adapter


class ProviderService:
    def __init__(self) -> None:
        self._adapter: "Adapter | None" = None

    async def call(self, call: ModelCall, key: str) -> Answer:
        """Call a model once. Raises ``ProviderError`` if there's no answer."""
        if self._adapter is None:
            # Importing the library takes seconds, so nothing waits for it at startup.
            module = await asyncio.to_thread(
                importlib.import_module, "api.v1.services.providers.adapter"
            )
            # Another call may have finished this first.
            if self._adapter is None:
                self._adapter = module.Adapter(self._transport())
        return await self._adapter.call(call, key)

    async def close(self) -> None:
        if self._adapter is not None:
            await self._adapter.close()
            self._adapter = None

    def _transport(self) -> "httpx2.AsyncBaseTransport | None":
        """Tests replace this to stand in for the providers."""
        return None


provider_service = ProviderService()

__all__ = ["provider_service"]
