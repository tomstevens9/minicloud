"""Who is signed in. Kept only in memory, so restarting the server signs everyone out."""

import hashlib
import secrets
import time
from dataclasses import dataclass

COOKIE = "minicloud_session"

_LIFETIME = 12 * 60 * 60


@dataclass(frozen=True)
class _Session:
    access_key_id: str
    ends_at: float
    """By the monotonic clock."""


class Sessions:
    """Not safe to use from several threads."""

    def __init__(self) -> None:
        # By a hash, so that looking one up takes as long whether or not a guess is close.
        self._sessions: dict[bytes, _Session] = {}

    def start(self, access_key_id: str) -> str:
        """Return the secret that the browser has to send."""
        now = time.monotonic()
        self._sessions = {
            name: session for name, session in self._sessions.items() if session.ends_at > now
        }
        token = secrets.token_urlsafe(32)
        self._sessions[_hash(token)] = _Session(access_key_id, now + _LIFETIME)
        return token

    def find(self, token: str) -> str | None:
        """The ID of the access key that someone signed in with."""
        session = self._sessions.get(_hash(token))
        if session is None or session.ends_at <= time.monotonic():
            return None
        return session.access_key_id

    def end(self, token: str) -> None:
        self._sessions.pop(_hash(token), None)


def _hash(token: str) -> bytes:
    # A cookie may contain anything.
    return hashlib.sha256(token.encode(errors="replace")).digest()
