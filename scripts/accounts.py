"""What the account scripts share."""

import getpass
import sys
from collections.abc import Awaitable, Callable

from pydantic import ValidationError

from api.database import AppSession, database_url, db
from api.v1.schemas.auth import SignUpRequest
from api.v1.utils.exceptions import APIError

type Action = Callable[[AppSession, str, str], Awaitable[object]]


async def run(action: Action, done: str) -> None:
    """Ask for a password for the email on the command line, and use both."""
    if len(sys.argv) != 2:
        sys.exit("Give one email address.")
    url = database_url()
    print(f"Database: {url.database} on {url.host}")
    password = getpass.getpass("Password (12 characters or more): ")
    if getpass.getpass("Same password again: ") != password:
        sys.exit("The passwords don't match.")
    try:
        account = SignUpRequest(email=sys.argv[1], password=password)
    except ValidationError as error:
        sys.exit("\n".join(f"{e['loc'][0]}: {e['msg']}" for e in error.errors()))

    await db.connect()
    try:
        async with db.session() as session:
            await action(session, account.email, account.password.get_secret_value())
    except APIError as error:
        sys.exit(error.detail)
    finally:
        await db.disconnect()
    print(f"{done} {account.email}")
