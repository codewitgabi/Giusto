import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from api.v1.utils.config import config

NONCE_BYTES = 12


class EncryptionNotConfigured(Exception):
    """``ENCRYPTION_KEYS`` isn't set."""


class DecryptionError(Exception):
    """No configured key opens the value, or it was changed or moved."""


def encrypt(value: str, context: str) -> bytes:
    """
    Encrypt with the first key. The context says where the value belongs, and
    decrypting needs the same one, so a value copied elsewhere can't be read.
    """
    if not config.encryption_keys:
        raise EncryptionNotConfigured
    nonce = secrets.token_bytes(NONCE_BYTES)
    cipher = AESGCM(config.encryption_keys[0])
    return nonce + cipher.encrypt(nonce, value.encode(), context.encode())


def decrypt(encrypted: bytes, context: str) -> str:
    """Decrypt with whichever key fits, so an old one works while it's listed."""
    nonce, ciphertext = encrypted[:NONCE_BYTES], encrypted[NONCE_BYTES:]
    for key in config.encryption_keys:
        try:
            return AESGCM(key).decrypt(nonce, ciphertext, context.encode()).decode()
        except InvalidTag:
            continue
    raise DecryptionError
