import time
import uuid

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

from api.v1.utils.logger import get_logger

logger = get_logger("requests")


class LoggingMiddleware(BaseHTTPMiddleware):
    """
    Logs each request and gives it an id, reusing the caller's
    ``X-Request-ID`` so a failure can be traced across services.

    Query strings aren't logged: they can hold users' private data.
    """

    async def dispatch(self, request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        valid = 0 < len(incoming) <= 128 and incoming.isprintable()
        request_id = incoming if valid else str(uuid.uuid4())
        request.state.request_id = request_id

        details = {
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
        }
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # The exception handler logs the traceback.
            logger.error("Request failed", extra=details)
            raise

        logger.info(
            "Request completed",
            extra={
                **details,
                "status_code": response.status_code,
                "duration_ms": round((time.perf_counter() - start) * 1000, 2),
            },
        )
        response.headers["X-Request-ID"] = request_id
        return response
