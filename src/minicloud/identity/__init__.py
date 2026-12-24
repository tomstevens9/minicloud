"""Who may do what. For now there is only the configured admin, who may do everything."""

from dataclasses import dataclass, field

__all__ = ["AccessKey", "Identity"]


@dataclass(frozen=True)
class AccessKey:
    id: str
    # Signature Version 4 needs the original secret, so a hash would not do.
    secret: str = field(repr=False)


class Identity:
    def __init__(self, admin: AccessKey) -> None:
        self._admin = admin

    def find_access_key(self, access_key_id: str) -> AccessKey | None:
        return self._admin if access_key_id == self._admin.id else None

    def is_allowed(self, caller: AccessKey, action: str, resource: str) -> bool:
        """Whether the caller may perform an action, such as s3:GetObject, on an ARN."""
        return caller == self._admin
