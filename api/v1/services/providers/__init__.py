"""
Calls models from any provider, in one shape. Import from here: the library that
talks to the providers is used only in ``adapter.py``, so it can be replaced.
"""

from api.v1.services.providers.access import Access
from api.v1.services.providers.service import provider_service
from api.v1.services.providers.shapes import (
    Answer,
    ErrorCode,
    Message,
    ModelCall,
    ModelSettings,
    ProviderError,
    Reasoning,
    StopReason,
    Tokens,
)

__all__ = [
    "Access",
    "Answer",
    "ErrorCode",
    "Message",
    "ModelCall",
    "ModelSettings",
    "ProviderError",
    "Reasoning",
    "StopReason",
    "Tokens",
    "provider_service",
]
