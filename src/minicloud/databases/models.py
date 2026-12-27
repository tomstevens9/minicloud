"""What the databases component returns and accepts."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class Status(StrEnum):
    """What an instance is doing, in AWS's words."""

    AVAILABLE = "available"
    CREATING = "creating"
    DELETING = "deleting"
    FAILED = "failed"
    INSUFFICIENT_CAPACITY = "insufficient-capacity"
    MODIFYING = "modifying"
    REBOOTING = "rebooting"
    STARTING = "starting"
    STOPPED = "stopped"
    STOPPING = "stopping"
    STORAGE_FULL = "storage-full"


@dataclass(frozen=True)
class Settings:
    """How to create an instance."""

    instance_class: str
    storage: int
    """In GiB."""
    user: str
    password: str = field(repr=False)
    database: str | None = None
    """One to create besides `postgres`."""
    port: int | None = None
    """By default, the first free one."""
    version: str | None = None
    """The major version, or the full one. By default, whatever there is."""


@dataclass(frozen=True)
class Changes:
    """What to change about an instance. None means that it stays as it is."""

    instance_class: str | None = None
    storage: int | None = None
    password: str | None = field(default=None, repr=False)
    immediately: bool = False
    """Whether changes that would otherwise wait for a maintenance window may be made now."""


@dataclass(frozen=True)
class Instance:
    name: str
    resource_id: str
    """Never used again, unlike the name."""
    instance_class: str
    storage: int
    user: str
    database: str | None
    port: int
    version: str
    created_at: datetime
    status: Status
    password_pending: bool
    """Whether a new password is still to be set."""


@dataclass(frozen=True)
class Page:
    entries: Sequence[Instance]
    truncated: bool
