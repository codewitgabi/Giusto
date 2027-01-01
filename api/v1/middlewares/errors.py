"""Turns every exception into the same JSON error envelope."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InterfaceError,
    NoResultFound,
    OperationalError,
    TimeoutError as PoolTimeoutError,
)
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.response import FieldError
from api.v1.utils.exceptions import APIError
from api.v1.utils.logger import get_logger

logger = get_logger("errors")

# https://www.postgresql.org/docs/current/errcodes-appendix.html
# Raised by our own triggers when something tries to change a saved version.
PG_RESTRICT_VIOLATION = "23001"
PG_NOT_NULL_VIOLATION = "23502"
PG_FOREIGN_KEY_VIOLATION = "23503"
PG_UNIQUE_VIOLATION = "23505"
PG_SERIALIZATION_FAILURE = "40001"
PG_DEADLOCK_DETECTED = "40P01"
PG_QUERY_CANCELED = "57014"
PG_DATA_EXCEPTION_CLASS = "22"

UNEXPECTED_MESSAGE = "Something went wrong. Try again later."

# The code for errors that don't set their own.
_DEFAULT_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "too_large",
    422: "validation_failed",
    429: "too_many_requests",
    500: "internal_error",
    503: "service_unavailable",
    504: "timeout",
}


def _request_details(request: Request) -> dict[str, Any]:
    return {
        "request_id": getattr(request.state, "request_id", None),
        "method": request.method,
        "path": request.url.path,
    }


def _error_response(
    status_code: int,
    message: str,
    error: str | None = None,
    headers: dict[str, str] | None = None,
    **fields: Any,
) -> JSONResponse:
    """Build the envelope that ``ErrorResponse`` describes."""
    return JSONResponse(
        status_code=status_code,
        content=jsonable_encoder(
            {
                **fields,
                "success": False,
                "status_code": status_code,
                "message": message,
                "error": error or _DEFAULT_ERROR_CODES.get(status_code, "error"),
            }
        ),
        headers=headers,
    )


def _sqlstate(exc: DBAPIError) -> str:
    return getattr(exc.orig, "sqlstate", None) or ""


def _pg_detail(exc: DBAPIError, name: str) -> str | None:
    """Read a field from the asyncpg error that SQLAlchemy's adapter wraps."""
    return getattr(getattr(exc.orig, "__cause__", None), name, None)


async def http_error_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Handle ``APIError``, ``HTTPException``, and unknown routes or methods."""
    error = exc.error if isinstance(exc, APIError) else None
    fields = exc.fields if isinstance(exc, APIError) else {}
    log = logger.error if exc.status_code >= 500 else logger.warning
    log(
        "HTTP error",
        extra={
            **_request_details(request),
            "status_code": exc.status_code,
            "error": error,
            "detail": exc.detail,
        },
    )
    return _error_response(
        exc.status_code, str(exc.detail), error, exc.headers, **fields
    )


async def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Answer 422 with each invalid field's name, message, and error type."""
    errors = [
        FieldError(
            field=".".join(
                str(part)
                for part in error["loc"]
                if part not in ("body", "query", "path")
            )
            or "body",
            message=error["msg"],
            type=error["type"],
        ).model_dump()
        for error in exc.errors()
    ]
    logger.warning(
        "Validation error", extra={**_request_details(request), "errors": errors}
    )
    return _error_response(422, "Validation error", errors=errors)


async def response_error_handler(
    request: Request, exc: ResponseValidationError
) -> JSONResponse:
    """Handle a route whose data doesn't match the schema it declares."""
    # The error's own text holds the data, which can be a prompt or an answer.
    logger.error(
        "Response doesn't match its schema",
        extra={
            **_request_details(request),
            "errors": [
                {"field": ".".join(map(str, error["loc"])), "type": error["type"]}
                for error in exc.errors()
            ],
        },
    )
    return _error_response(500, UNEXPECTED_MESSAGE)


async def integrity_error_handler(
    request: Request, exc: IntegrityError
) -> JSONResponse:
    """Handle rows the database's constraints refuse."""
    sqlstate = _sqlstate(exc)
    logger.warning(
        "Database constraint violated",
        extra={
            **_request_details(request),
            "sqlstate": sqlstate,
            "constraint": _pg_detail(exc, "constraint_name"),
        },
    )
    if sqlstate == PG_UNIQUE_VIOLATION:
        return _error_response(409, "This record already exists")
    if sqlstate == PG_RESTRICT_VIOLATION:
        return _error_response(409, "A saved version can't be changed")
    if sqlstate == PG_FOREIGN_KEY_VIOLATION:
        return _error_response(409, "A linked record is missing or still in use")
    if sqlstate == PG_NOT_NULL_VIOLATION:
        column = _pg_detail(exc, "column_name") or "A field"
        return _error_response(400, f"{column} is required")
    return _error_response(400, "A value isn't allowed")


async def connection_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Handle a database that can't be reached or has no free connection."""
    logger.error("Database unavailable", extra=_request_details(request), exc_info=exc)
    return _error_response(503, "The database is unavailable. Try again shortly.")


async def dbapi_error_handler(request: Request, exc: DBAPIError) -> JSONResponse:
    """Handle the remaining database errors by their SQLSTATE."""
    sqlstate = _sqlstate(exc)
    if sqlstate in (PG_SERIALIZATION_FAILURE, PG_DEADLOCK_DETECTED):
        status_code, message = 409, "Conflicted with another request. Try again."
    elif sqlstate == PG_QUERY_CANCELED:
        status_code, message = 504, "The database took too long. Try again."
    elif sqlstate.startswith(PG_DATA_EXCEPTION_CLASS):
        status_code, message = 400, "A value isn't valid"
    elif exc.connection_invalidated or isinstance(exc, OperationalError):
        return await connection_error_handler(request, exc)
    else:
        return await unexpected_error_handler(request, exc)

    logger.warning(
        "Database error", extra={**_request_details(request), "sqlstate": sqlstate}
    )
    return _error_response(status_code, message)


async def no_result_handler(request: Request, exc: NoResultFound) -> JSONResponse:
    """Answer 404 when ``scalar_one()`` or ``get_one()`` finds no row."""
    logger.warning("Row not found", extra=_request_details(request))
    return _error_response(404, "Not found")


async def unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Log the traceback and tell the client nothing about it."""
    logger.error("Unexpected error", extra=_request_details(request), exc_info=exc)
    return _error_response(500, UNEXPECTED_MESSAGE)


def register_error_handlers(app: FastAPI) -> None:
    """
    Register every handler. Starlette picks the one for the exception's most
    specific class, so the order here doesn't matter.
    """
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(ResponseValidationError, response_error_handler)
    app.add_exception_handler(IntegrityError, integrity_error_handler)
    app.add_exception_handler(InterfaceError, connection_error_handler)
    app.add_exception_handler(PoolTimeoutError, connection_error_handler)
    # asyncpg raises this unwrapped when the server refuses a new connection.
    app.add_exception_handler(ConnectionError, connection_error_handler)
    app.add_exception_handler(DBAPIError, dbapi_error_handler)
    app.add_exception_handler(NoResultFound, no_result_handler)
    app.add_exception_handler(Exception, unexpected_error_handler)
