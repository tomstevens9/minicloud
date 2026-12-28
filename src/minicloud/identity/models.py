"""What the identity component tells the others about."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

ACCOUNT = "000000000000"


class Kind(StrEnum):
    """What can have policies. The values are how each appears in an ARN."""

    USER = "user"
    ROLE = "role"


class Service(StrEnum):
    """What can use a role, if the role's trust policy lets it."""

    ECS_TASKS = "ecs-tasks.amazonaws.com"
    LAMBDA = "lambda.amazonaws.com"
    SCHEDULER = "scheduler.amazonaws.com"


@dataclass(frozen=True)
class Entity:
    """A user or a role."""

    kind: Kind
    name: str
    id: str
    created_at: datetime
    trust_policy: str | None = None
    """The JSON that says what may use a role. Users have none."""


@dataclass(frozen=True)
class AccessKey:
    id: str
    # Signature Version 4 needs the original secret, so a hash would not do.
    secret: str = field(repr=False)
    user: str | None = None
    """The name of the user it belongs to. The configured admin is not a user."""
    token: str | None = field(default=None, repr=False)
    """What must be sent along with a temporary key, which belongs to a role."""


@dataclass(frozen=True)
class AccessKeyInfo:
    """An access key without its secret, which is only shown when the key is created."""

    id: str
    user: str
    created_at: datetime


@dataclass(frozen=True)
class Page[T]:
    """Part of a list, and whether there is more after it."""

    entries: list[T]
    truncated: bool


def entity_arn(kind: Kind, name: str) -> str:
    """The ARN of a user or role. Without a name, it is the one that listing them needs."""
    return f"arn:aws:iam::{ACCOUNT}:{kind}/{name}"
