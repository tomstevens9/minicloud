"""Checks the settings of task definitions, and turns them into JSON for the database.

https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_definition_parameters.html
"""

import json
import re
from collections import Counter
from dataclasses import asdict
from pathlib import PurePosixPath
from typing import Any

from minicloud.services.errors import InvalidDefinition, InvalidSetting
from minicloud.services.models import ContainerSettings, DefinitionSettings, Mount, Volume

_NAME = re.compile(r"[A-Za-z0-9_-]{1,255}")
# What Docker accepts, because a shared volume is a directory with this name.
_VOLUME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
# Podman needs about this much to start anything.
_LEAST_MEMORY = 6
_LONGEST_STOP = 120
MOST_CONTAINERS = 10
# As in AWS. It also keeps the arguments of a container shorter than Linux allows.
MOST_BYTES = 64 * 1024


def check_name(name: str, what: str) -> None:
    if not _NAME.fullmatch(name):
        raise InvalidSetting(f"The {what} may have 255 letters, digits, hyphens and underscores.")


def check_volume_name(name: str) -> None:
    if not _VOLUME.fullmatch(name):
        raise InvalidSetting(
            "A volume's name may have 255 letters, digits and the symbols _ . and -, and must "
            "start with a letter or digit."
        )


def check(settings: DefinitionSettings) -> None:
    """Raise InvalidDefinition unless containers can be made from this."""
    containers = settings.containers
    if not 1 <= len(containers) <= MOST_CONTAINERS:
        raise InvalidDefinition(f"A task must have 1 to {MOST_CONTAINERS} containers.")
    _refuse_repeated([container.name for container in containers], "container")
    _refuse_repeated([volume.name for volume in settings.volumes], "volume")
    if not any(container.essential for container in containers):
        raise InvalidDefinition("At least one container must be essential.")
    if len(to_json(settings).encode()) > MOST_BYTES:
        raise InvalidDefinition(f"A task definition may have {MOST_BYTES} bytes.")
    for volume in settings.volumes:
        try:
            check_volume_name(volume.name)
        except InvalidSetting as error:
            raise InvalidDefinition(str(error)) from error
    for container in containers:
        _check_container(container, {volume.name for volume in settings.volumes})
        if container.secrets and settings.execution_role is None:
            raise InvalidDefinition("A container with secrets needs an executionRoleArn.")


def _check_container(container: ContainerSettings, volumes: set[str]) -> None:
    if not _NAME.fullmatch(container.name):
        raise InvalidDefinition(
            "A container's name may have 255 letters, digits, hyphens and underscores."
        )
    if not container.image or container.image.startswith("-") or "\0" in container.image:
        raise InvalidDefinition(f"The container {container.name} needs an image.")
    if container.memory < _LEAST_MEMORY:
        raise InvalidDefinition(f"A container's memory must be at least {_LEAST_MEMORY} MiB.")
    if container.cpu is not None and container.cpu < 0:
        raise InvalidDefinition("A container's cpu can't be negative.")
    if container.stop_timeout is not None and not 0 <= container.stop_timeout <= _LONGEST_STOP:
        raise InvalidDefinition(f"A stopTimeout must be from 0 to {_LONGEST_STOP} seconds.")
    if not all(source for _, source in container.secrets):
        raise InvalidDefinition("A secret needs a valueFrom.")
    names = [name for name, _ in (*container.environment, *container.secrets)]
    _refuse_repeated(names, "variable")
    if not all(name and "=" not in name and "\0" not in name for name in names):
        raise InvalidDefinition("The name of a variable can't be empty or contain =.")
    texts = [*(container.entry_point or ()), *(container.command or ())]
    texts += [value for _, value in container.environment]
    texts += [container.user or "", container.working_directory or ""]
    if any("\0" in text for text in texts):
        raise InvalidDefinition("The settings of a container can't contain a null character.")
    if container.working_directory and not container.working_directory.startswith("/"):
        raise InvalidDefinition("A workingDirectory must be an absolute path.")
    _refuse_repeated([mount.path for mount in container.mounts], "containerPath")
    for mount in container.mounts:
        if mount.volume not in volumes:
            raise InvalidDefinition(f"The task has no volume {mount.volume}.")
        path = PurePosixPath(mount.path)
        if not path.is_absolute() or path == PurePosixPath("/") or ".." in path.parts:
            raise InvalidDefinition("A containerPath must be an absolute path, and not only /.")
        if any(character in mount.path for character in '\0\n\r"'):
            raise InvalidDefinition("A containerPath can't have quotation marks or line breaks.")
    for port, protocol in container.ports:
        if not 1 <= port <= 65535 or protocol not in ("tcp", "udp"):
            raise InvalidDefinition("A containerPort must be from 1 to 65535, for tcp or udp.")


def _refuse_repeated(names: list[str], what: str) -> None:
    repeated = [name for name, count in Counter(names).items() if count > 1]
    if repeated:
        raise InvalidDefinition(f"There is more than one {what} {repeated[0]}.")


def to_json(settings: DefinitionSettings) -> str:
    return json.dumps(asdict(settings))


def from_json(text: str) -> DefinitionSettings:
    found: dict[str, Any] = json.loads(text)
    return DefinitionSettings(
        containers=[_to_container(container) for container in found["containers"]],
        volumes=[Volume(**volume) for volume in found["volumes"]],
        execution_role=found["execution_role"],
        compatibilities=found["compatibilities"],
    )


def _to_container(found: dict[str, Any]) -> ContainerSettings:
    pairs = {name: _pairs(found.pop(name)) for name in ("environment", "secrets", "ports")}
    mounts = [Mount(**mount) for mount in found.pop("mounts")]
    return ContainerSettings(**found, **pairs, mounts=mounts)


def _pairs(entries: list[list[Any]]) -> Any:
    """JSON has no tuples."""
    return [tuple(entry) for entry in entries]
