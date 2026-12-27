"""Turns a password into what PostgreSQL stores, so that the password itself is never kept.

https://www.postgresql.org/docs/18/catalog-pg-authid.html
https://datatracker.ietf.org/doc/html/rfc5802#section-3
"""

import base64
import hashlib
import hmac
import os

_ITERATIONS = 4096
"""PostgreSQL's default."""


def verifier(password: str, salt: bytes | None = None) -> str:
    """The password must be printable ASCII, which SASLprep leaves as it is."""
    salt = salt or os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, _ITERATIONS)
    stored_key = hashlib.sha256(_hmac(salted, b"Client Key")).digest()
    server_key = _hmac(salted, b"Server Key")
    return (
        f"SCRAM-SHA-256${_ITERATIONS}:{_encode(salt)}${_encode(stored_key)}:{_encode(server_key)}"
    )


def _hmac(key: bytes, message: bytes) -> bytes:
    return hmac.digest(key, message, "sha256")


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode()
