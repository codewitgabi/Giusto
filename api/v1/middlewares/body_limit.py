from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.v1.utils.exceptions import APIError

# Enough for any JSON we take. Once read, it can need 50 times as much memory.
MAX_BODY_BYTES = 2_000_000


class BodyLimitMiddleware:
    """
    Stops reading a request's body once it's too large. FastAPI reads JSON before
    it checks who is asking, so without this anyone could fill the memory. Its own
    ``max_body_size`` can answer in plain text, which clients don't expect.

    A route that reads the request itself, and has a limit of its own, sets
    ``request.state.has_own_body_limit``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        received = 0

        async def receive_some() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY_BYTES and not state.get("has_own_body_limit"):
                raise APIError(
                    413,
                    "body_too_large",
                    f"The request is larger than {MAX_BODY_BYTES // 1_000_000} MB",
                )
            return message

        await self.app(scope, receive_some, send)
