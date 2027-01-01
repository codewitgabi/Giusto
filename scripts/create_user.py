"""
Creates an account, even while sign-up is closed. It asks for the password::

    uv run python -m scripts.create_user ada@example.com
"""

import asyncio

from api.v1.services.auth import auth_service
from scripts.accounts import run

if __name__ == "__main__":
    asyncio.run(run(auth_service.create_user, "Created"))
