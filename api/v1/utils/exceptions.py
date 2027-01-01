from typing import Any

from fastapi import HTTPException


class APIError(HTTPException):
    """
    An error that clients react to by its stable ``error`` code.

    The web app, CLI, and SDKs all depend on these codes, so never rename one
    that has shipped. Extra keyword arguments become top-level fields::

        raise APIError(409, "spending_cap_reached", spent="4.10")

    renders as::

        {"success": false, "status_code": 409,
         "message": "Spending cap reached",
         "error": "spending_cap_reached", "spent": "4.10"}
    """

    def __init__(
        self,
        status_code: int,
        error: str,
        message: str | None = None,
        headers: dict[str, str] | None = None,
        **fields: Any,
    ) -> None:
        super().__init__(
            status_code=status_code,
            detail=message or error.replace("_", " ").capitalize(),
            headers=headers,
        )
        self.error = error
        self.fields = fields
