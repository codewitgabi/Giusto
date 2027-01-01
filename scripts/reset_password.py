"""
Sets a new password for an account and signs it out everywhere. It asks for the
password::

    uv run python -m scripts.reset_password ada@example.com
"""

import asyncio

from api.v1.services.auth import auth_service
from scripts.accounts import run

if __name__ == "__main__":
    asyncio.run(run(auth_service.reset_password, "Reset the password for"))
