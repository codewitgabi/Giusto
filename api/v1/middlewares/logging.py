import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.v1.utils.logger import get_logger

logger = get_logger("requests")


class LoggingMiddleware:
    """
    Logs each request and gives it an id, reusing the caller's
    ``X-Request-ID`` so a failure can be traced across services.

    Query strings aren't logged: they can hold users' private data.

    It works on raw ASGI messages because Starlette's ``BaseHTTPMiddleware``
    relays the whole response itself, which gets in the way of long streams.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("x-request-id", "")
        valid = 0 < len(incoming) <= 128 and incoming.isprintable()
        request_id = incoming if valid else str(uuid.uuid4())
        # Handlers read this as ``request.state.request_id``.
        scope.setdefault("state", {})["request_id"] = request_id

        status_code = None

        async def send_with_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        details = {
            "request_id": request_id,
            "method": scope["method"],
            "path": scope["path"],
        }
        start = time.perf_counter()
        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            # The exception handler logs the traceback.
            logger.error("Request failed", extra=details)
            raise

        # For a stream, this is when it ended.
        logger.info(
            "Request completed",
            extra={
                **details,
                "status_code": status_code,
                "duration_ms": round((time.perf_counter() - start) * 1000, 2),
            },
        )
