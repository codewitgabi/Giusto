import asyncio
import hashlib
import secrets
from concurrent.futures import ThreadPoolExecutor

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_hasher = PasswordHasher()

# Each hash takes 64 MiB and is slow on purpose, so only a few run at once and
# none run on the event loop.
_hashing = ThreadPoolExecutor(max_workers=4, thread_name_prefix="password")

# Checked when an email has no account, so that the answer takes as long.
DECOY_PASSWORD_HASH = _hasher.hash(secrets.token_urlsafe(32))


async def hash_password(password: str) -> str:
    return await asyncio.get_running_loop().run_in_executor(
        _hashing, _hasher.hash, password
    )


async def verify_password(password: str, password_hash: str) -> bool:
    return await asyncio.get_running_loop().run_in_executor(
        _hashing, _verify, password, password_hash
    )


def _verify(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Hash a long random token for storage. Too fast to be safe for passwords."""
    return hashlib.sha256(token.encode()).hexdigest()
