"""The passwords that Docker and Podman sign in with, which GetAuthorizationToken hands out.

https://docs.aws.amazon.com/AmazonECR/latest/userguide/registry_auth.html

A password names an access key and the time when it expires, and proves with the key's secret that
it came from here. So nothing has to be stored, and it stops working when the access key does.
"""

import base64
import binascii
import hmac
from datetime import UTC, datetime, timedelta

from minicloud.identity import AccessKey, Identity

USER = "AWS"
_LIFETIME = timedelta(hours=12)
# Keeps the proof from being of use for anything else that is signed with the secret.
_PURPOSE = "minicloud registry password"


def issue(key: AccessKey, now: datetime) -> tuple[str, datetime]:
    """A password with the permissions of an access key, and when it expires."""
    expires_at = (now + _LIFETIME).replace(microsecond=0)
    content = f"{key.id}:{int(expires_at.timestamp())}"
    password = base64.urlsafe_b64encode(f"{content}:{_prove(key, content)}".encode())
    return password.decode(), expires_at


def registry_login(key: AccessKey) -> str:
    """The user and password for the registry, with a colon in between."""
    password, _ = issue(key, datetime.now(UTC))
    return f"{USER}:{password}"


def find_access_key(
    user: str, password: str, identity: Identity, now: datetime
) -> AccessKey | None:
    """The access key that a password was issued for, unless it is wrong or has expired."""
    try:
        decoded = base64.b64decode(password, altchars=b"-_", validate=True).decode("ascii")
    except (binascii.Error, ValueError):
        return None
    content, _, proof = decoded.rpartition(":")
    key_id, _, expires_at = content.rpartition(":")
    key = identity.find_access_key(key_id)
    # The proof is checked first, so the time is one that was written here.
    if (
        user != USER
        or key is None
        or not hmac.compare_digest(proof, _prove(key, content))
        or now.timestamp() >= int(expires_at)
    ):
        return None
    return key


def _prove(key: AccessKey, content: str) -> str:
    return hmac.new(key.secret.encode(), f"{_PURPOSE}\n{content}".encode(), "sha256").hexdigest()
