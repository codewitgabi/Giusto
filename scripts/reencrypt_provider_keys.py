"""
Encrypts every saved provider key again with the first of ``ENCRYPTION_KEYS``.
Run it after putting a new key first, and then remove the old one::

    uv run python -m scripts.reencrypt_provider_keys

It changes nothing if some can't be read, unless ``--remove-unreadable`` is given.
"""

import argparse
import asyncio
import sys

from api.database import database_url, db
from api.v1.services.provider_key import provider_key_service
from api.v1.utils.encryption import EncryptionNotConfigured


async def main(remove_unreadable: bool) -> None:
    url = database_url()
    print(f"Database: {url.database} on {url.host}")
    await db.connect()
    try:
        async with db.session() as session:
            count, unreadable = await provider_key_service.reencrypt_all(
                session, remove_unreadable=remove_unreadable
            )
    except EncryptionNotConfigured:
        sys.exit("Nothing changed: ENCRYPTION_KEYS isn't set.")
    finally:
        await db.disconnect()

    for row in unreadable:
        print(f"Can't read: project {row.project_id} {row.provider}")
    if unreadable and not remove_unreadable:
        sys.exit(
            "Nothing changed. List the old key after the new one. If it's lost, "
            "add --remove-unreadable to delete the keys above."
        )
    print(f"Encrypted {count} with the first key, and removed {len(unreadable)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Encrypt saved provider keys again.")
    parser.add_argument(
        "--remove-unreadable",
        action="store_true",
        help="delete the keys that ENCRYPTION_KEYS can't read",
    )
    asyncio.run(main(parser.parse_args().remove_unreadable))
