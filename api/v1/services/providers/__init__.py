"""
Calls models from any provider, in one shape. Import from here: the library that
talks to the providers is used only in ``adapter.py``, so it can be replaced.
"""

from api.v1.services.providers.access import Access
from api.v1.services.providers.prices import Price, PricedModel
from api.v1.services.providers.service import provider_service
from api.v1.services.providers.shapes import (
    AcceptedSettings,
    Answer,
    ErrorCode,
    Message,
    ModelCall,
    ModelSettings,
    ProviderError,
    Reasoning,
    StopReason,
    Tokens,
    check_order,
)

__all__ = [
    "AcceptedSettings",
    "Access",
    "Answer",
    "ErrorCode",
    "Message",
    "ModelCall",
    "ModelSettings",
    "Price",
    "PricedModel",
    "ProviderError",
    "Reasoning",
    "StopReason",
    "Tokens",
    "check_order",
    "provider_service",
]
