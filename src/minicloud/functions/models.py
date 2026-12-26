"""What the functions component tells the others about."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Settings:
    """What can be chosen for a function, besides its code."""

    handler: str
    role: str
    """The name of the role that it runs as."""
    timeout: int
    """In seconds."""
    memory: int
    """In MiB."""
    # These may hold secrets.
    environment: Mapping[str, str] = field(repr=False)


@dataclass(frozen=True)
class Function:
    name: str
    settings: Settings
    code_size: int
    code_sha256: str
    """In base64."""
    modified_at: datetime


@dataclass(frozen=True)
class Outcome:
    """How an invocation ended."""

    payload: bytes
    """JSON: what the handler returned, or a description of the error."""
    failed: bool
    log: bytes
    """The last 4 KB of what the function wrote."""


@dataclass(frozen=True)
class Invocation:
    """One that has ended."""

    request_id: str
    failed: bool
    log: bytes
    """The last 4 KB of what the function wrote. It may contain anything."""
    ended_at: datetime


@dataclass(frozen=True)
class Page[T]:
    """Part of a list, and whether there is more after it."""

    entries: list[T]
    truncated: bool
