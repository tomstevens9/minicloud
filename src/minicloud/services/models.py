"""What the services component takes and returns."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class Status(StrEnum):
    """Of a cluster, a service or a task definition. The values are ECS's."""

    ACTIVE = "ACTIVE"
    DRAINING = "DRAINING"
    """Only a service: it has been deleted, but its task is still stopping."""
    INACTIVE = "INACTIVE"


class TaskStatus(StrEnum):
    """Of a task or one of its containers. The values are ECS's, which has more of them."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"


class StopCode(StrEnum):
    """Why a task has stopped. The values are ECS's."""

    FAILED_TO_START = "TaskFailedToStart"
    CONTAINER_EXITED = "EssentialContainerExited"
    BY_USER = "UserInitiated"
    BY_SERVICE = "ServiceSchedulerInitiated"


@dataclass(frozen=True)
class Mount:
    volume: str
    path: str
    read_only: bool | None = None
    """None means that nobody said, which is the same as False."""


@dataclass(frozen=True)
class ContainerSettings:
    name: str
    image: str
    memory: int
    """In MiB."""
    essential: bool = True
    cpu: int | None = None
    """A share. 1024 is as much as one processor when all of them are busy."""
    entry_point: Sequence[str] | None = None
    command: Sequence[str] | None = None
    environment: Sequence[tuple[str, str]] = ()
    secrets: Sequence[tuple[str, str]] = ()
    """The names of variables, and which parameter each comes from."""
    mounts: Sequence[Mount] = ()
    stop_timeout: int | None = None
    user: str | None = None
    working_directory: str | None = None
    ports: Sequence[tuple[int, str]] = ()
    """Only a description, because a task has a network of its own."""


@dataclass(frozen=True)
class Volume:
    name: str
    shared: bool
    """Whether it outlives its task."""


@dataclass(frozen=True)
class DefinitionSettings:
    containers: Sequence[ContainerSettings]
    volumes: Sequence[Volume] = ()
    execution_role: str | None = None
    """The name of the role that may read the secrets."""
    compatibilities: Sequence[str] = ()

    @property
    def memory(self) -> int:
        """What all of the containers may use together, in MiB."""
        return sum(container.memory for container in self.containers)


@dataclass(frozen=True)
class Definition:
    family: str
    revision: int
    settings: DefinitionSettings
    registered_at: datetime
    deregistered_at: datetime | None

    @property
    def status(self) -> Status:
        return Status.INACTIVE if self.deregistered_at else Status.ACTIVE


@dataclass(frozen=True)
class Cluster:
    name: str
    status: Status
    services: int
    """How many of them are active."""


@dataclass(frozen=True)
class Event:
    """Something that happened to a service, for whoever looks after it."""

    id: str
    created_at: datetime
    message: str


@dataclass(frozen=True)
class Service:
    cluster: str
    name: str
    family: str
    revision: int
    desired_count: int
    status: Status
    deployment: str
    """The ID of the current one. A new one replaces the task, even if nothing else is different."""
    created_at: datetime
    deployed_at: datetime


@dataclass(frozen=True)
class ContainerState:
    name: str
    image: str
    """As in the task definition."""
    digest: str | None = None
    status: TaskStatus = TaskStatus.PENDING
    exit_code: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Task:
    id: str
    cluster: str
    service: str
    family: str
    revision: int
    deployment: str
    containers: Sequence[ContainerState]
    created_at: datetime
    status: TaskStatus = TaskStatus.PENDING
    started_at: datetime | None = None
    stopping_at: datetime | None = None
    """When it was decided that it stops."""
    stopped_at: datetime | None = None
    stop_code: StopCode | None = None
    stopped_reason: str | None = None

    @property
    def should_run(self) -> bool:
        return self.stopping_at is None


@dataclass(frozen=True)
class Page[T]:
    """Part of a list, and whether there is more after it."""

    entries: Sequence[T]
    truncated: bool
