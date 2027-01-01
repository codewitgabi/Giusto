"""The envelopes around every response, which are part of the API's contract."""

from contextvars import ContextVar
from typing import Any, Literal

from fastapi import Depends, Request, status
from pydantic import BaseModel, ConfigDict


class SuccessResponse[T](BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    success: Literal[True] = True
    status_code: int
    message: str
    data: T


class ErrorResponse(BaseModel):
    """``error`` is a stable code. Some codes come with extra fields."""

    model_config = ConfigDict(
        extra="allow", json_schema_serialization_defaults_required=True
    )

    success: Literal[False] = False
    status_code: int
    message: str
    error: str


class FieldError(BaseModel):
    field: str
    message: str
    type: str


class ValidationErrorResponse(ErrorResponse):
    errors: list[FieldError]


_route_status: ContextVar[int] = ContextVar("route_status")


async def _remember_route_status(request: Request) -> None:
    _route_status.set(request.scope["route"].status_code or status.HTTP_200_OK)


# For the router that holds every versioned route. It puts the errors in the
# contract, and lets ``success_response`` know the route's status code.
ENVELOPE_OPTIONS: dict[str, Any] = {
    "dependencies": [Depends(_remember_route_status)],
    "responses": {
        422: {"model": ValidationErrorResponse, "description": "Validation error"},
        "default": {"model": ErrorResponse, "description": "Any other error"},
    },
}


def success_response[T](message: str, data: T) -> SuccessResponse[T]:
    """
    Wrap a result for a route that returns ``SuccessResponse[...]``. The status
    code is the one in the route's decorator.
    """
    return SuccessResponse(status_code=_route_status.get(), message=message, data=data)
