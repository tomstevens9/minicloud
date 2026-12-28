"""Podman's side of a task: one container that holds its network, and those that it is about."""

import asyncio
import base64
import hashlib
import json
from asyncio.subprocess import PIPE, Process
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from minicloud.podman import PodmanUnavailable, mount, podman, start
from minicloud.services.addresses import own_addresses
from minicloud.services.image import IMAGE
from minicloud.services.models import ContainerSettings

MAX_LOG = 1024 * 1024
DEFAULT_STOP_TIMEOUT = 30

_MIB = 1024 * 1024
_NETWORK_PROGRAM = (Path(__file__).parent / "network.py").read_text()
_NETWORK_MEMORY = 64 * _MIB
_LIMITS_IGNORED = 78
_MAX_PROCESSES = 1000
# The kernel refuses a lower one.
_LEAST_CPU_SHARES = 2
_LOOK_FOR_ADDRESSES_EVERY = 5
_API_SOCKET = "/run/minicloud/api"
_DATABASES = "/run/minicloud/databases"


@dataclass(frozen=True)
class Outside:
    """What a task can reach on this machine, and how its images are pulled."""

    api_port: int
    api_socket: Path
    databases: Path
    """A directory with a socket for each database, named after its port."""
    registry: str
    """What the names of images in the server's own registry start with."""
    registry_login: Callable[[], str]
    """A user and password for it, with a colon in between. May block."""


@dataclass(frozen=True)
class LocalImage:
    id: str
    digest: str


@dataclass(frozen=True)
class Ended:
    started: bool
    exit_code: int
    out_of_memory: bool


class Log:
    """The end of what a container has written, also before it was replaced."""

    def __init__(self) -> None:
        self._data = bytearray()

    def add(self, data: bytes) -> None:
        self._data += data
        # Not every time, because this moves everything that is left.
        if len(self._data) > 2 * MAX_LOG:
            del self._data[:-MAX_LOG]

    def end(self, size: int = MAX_LOG) -> bytes:
        return bytes(self._data[-size:])


class Containers:
    """Those of one service, which has at most one task at a time.

    Their names are always the same, so Podman itself refuses to start a second one.
    """

    def __init__(self, server: str, service: str, outside: Outside) -> None:
        """`service` is CLUSTER/NAME, and `server` tells this server's containers from others."""
        key = hashlib.sha256(service.encode()).hexdigest()[:16]
        self._name = f"{name_prefix(server)}-{key}"
        self._labels = [
            f"--label=minicloud.server={server}",
            f"--label=minicloud.service={service}",
        ]
        self._filters = [
            f"--filter=label=minicloud.server={server}",
            f"--filter=label=minicloud.service={service}",
        ]
        self._outside = outside

    @property
    def network(self) -> str:
        # A container of the task can't have a name with a dot.
        return f"{self._name}.network"

    def name(self, container: str) -> str:
        return f"{self._name}-{container}"

    async def remove_all(self) -> None:
        """Also what a server that was killed has left running."""
        # Podman refuses to remove the one with the network before those that have joined it.
        for more in (["--filter=label=minicloud.container"], []):
            found = (await podman("ps", "--all", "--quiet", *self._filters, *more)).split()
            if found:
                # A backup may have been running when the server was killed.
                paused = ["ps", "--quiet", "--filter=status=paused", *self._filters]
                if waiting := (await podman(*paused)).split():
                    await podman("unpause", *waiting)
                await podman("stop", "--ignore", *found)
                # Images can ask for volumes of their own, which would otherwise be left.
                await podman("rm", "--force", "--ignore", "--volumes", *found)
        await remove_secrets(self._name)

    async def start_network(self) -> "Network":
        outside = self._outside
        options = [
            *("--interactive", f"--name={self.network}", *self._labels),
            *("--pull=never", "--log-driver=none", "--http-proxy=false"),
            # Without these, the machine's 127.0.0.1 has an address in the container.
            "--network=pasta:--map-host-loopback,none,--map-guest-addr,none",
            *("--cap-drop=all", "--cap-add=NET_ADMIN", "--security-opt=no-new-privileges"),
            *("--read-only", "--read-only-tmpfs=false", "--pids-limit=20"),
            *(f"--memory={_NETWORK_MEMORY}", f"--memory-swap={_NETWORK_MEMORY}"),
            mount(outside.api_socket, _API_SOCKET),
            mount(outside.databases, _DATABASES),
        ]
        command = [IMAGE.name, "python3", "-I", "-c", _NETWORK_PROGRAM]
        network = Network(await start(["run", *options, *command], stdin=PIPE))
        try:
            await network.prepare(outside.api_port)
        except BaseException:
            network.close()
            raise
        return network

    async def create(
        self,
        container: ContainerSettings,
        image: LocalImage,
        volumes: Mapping[str, Path],
        secrets: Mapping[str, str],
    ) -> None:
        name = self.name(container.name)
        memory = container.memory * _MIB
        options = [
            *(f"--name={name}", *self._labels, f"--label=minicloud.container={container.name}"),
            *("--pull=never", "--log-driver=none", "--http-proxy=false", "--no-healthcheck"),
            f"--network=container:{self.network}",
            # Memory and swap together, so this allows no swap.
            *(f"--memory={memory}", f"--memory-swap={memory}", f"--pids-limit={_MAX_PROCESSES}"),
            f"--stop-timeout={stop_timeout(container)}",
            *(f"--env={variable}={value}" for variable, value in container.environment),
        ]
        for mounted in container.mounts:
            source = volumes[mounted.volume]
            options.append(mount(source, mounted.path, writable=not mounted.read_only))
        for number, (variable, value) in enumerate(secrets.items()):
            # Podman keeps it in a file until the task ends, so it is in nobody's arguments, and
            # not in what Podman says about the container either.
            secret = f"{name}-{number}"
            await podman("secret", "create", "--replace", secret, "-", data=value.encode())
            options.append(f"--secret={secret},type=env,target={variable}")
        if container.cpu is not None:
            options.append(f"--cpu-shares={max(container.cpu, _LEAST_CPU_SHARES)}")
        if container.user:
            options.append(f"--user={container.user}")
        if container.working_directory:
            options.append(f"--workdir={container.working_directory}")
        if container.entry_point:
            options.append(f"--entrypoint={json.dumps(list(container.entry_point))}")
        await podman("create", *options, image.id, *(container.command or ()))

    async def start(self, container: str, log: Log) -> "asyncio.Task[None]":
        """Start a container. The task that is returned ends with it."""
        name = self.name(container)
        process = await start(["start", "--attach", "--sig-proxy=false", name])
        following = asyncio.create_task(_follow(process, log))
        running = asyncio.create_task(
            podman("wait", "--condition=running", "--condition=exited", "--interval=100ms", name)
        )
        try:
            await asyncio.wait([following, running], return_when=asyncio.FIRST_COMPLETED)
        finally:
            running.cancel()
            # It fails if the container has gone. Unlike suppressing all errors, this doesn't
            # suppress that this task is cancelled now.
            await asyncio.gather(running, return_exceptions=True)
        return following

    async def stop(self, containers: Sequence[str]) -> None:
        """Ask them to stop, and kill those that take longer than they may."""
        await podman("stop", "--ignore", *(self.name(container) for container in containers))

    async def look_at(self, container: str) -> Ended | None:
        """How a container has ended, unless it was never created."""
        template = "{{.State.StartedAt.IsZero}} {{.State.ExitCode}} {{.State.OOMKilled}}"
        name = self.name(container)
        if not (await podman("ps", "--all", "--quiet", f"--filter=name=^{name}$")).strip():
            return None
        found = await podman("container", "inspect", f"--format={template}", name)
        never_started, exit_code, out_of_memory = found.split()
        return Ended(never_started == "false", int(exit_code), out_of_memory == "true")

    async def pause(self, containers: Sequence[str]) -> None:
        for container in containers:
            # It may have ended.
            with suppress(PodmanUnavailable):
                await podman("pause", self.name(container))

    async def resume(self, containers: Sequence[str]) -> None:
        for container in containers:
            with suppress(PodmanUnavailable):
                await podman("unpause", self.name(container))


class Network:
    """The container that holds the network of a task."""

    def __init__(self, process: Process) -> None:
        self._process = process
        self._blocked: frozenset[str] = frozenset()

    async def prepare(self, api_port: int) -> None:
        """Wait until it can be used."""
        self._blocked = own_addresses()
        await self._send(
            {
                "memory": _NETWORK_MEMORY,
                "blocked": sorted(self._blocked),
                "api_port": api_port,
                "api_socket": _API_SOCKET,
                "databases": _DATABASES,
            }
        )
        if self._process.stdout is None or self._process.stderr is None:
            raise RuntimeError("the process was started without pipes")
        if await self._process.stdout.readline() != b"ready\n":
            error = (await self._process.stderr.read()).decode(errors="replace").strip()
            if await self._process.wait() == _LIMITS_IGNORED:
                error = (
                    "Podman ignores the limits on containers. In a systemd service, it needs "
                    "Delegate=yes and DelegateSubgroup="
                )
            raise PodmanUnavailable(f"the network of the task can't be used: {error}")

    async def watch(self) -> None:
        """Block addresses that the machine gets later, until the container ends."""
        ended = asyncio.create_task(self._process.wait())
        try:
            while not ended.done():
                await asyncio.wait([ended], timeout=_LOOK_FOR_ADDRESSES_EVERY)
                if new := own_addresses() - self._blocked:
                    self._blocked |= new
                    await self._send(sorted(new))
        finally:
            ended.cancel()

    async def _send(self, message: object) -> None:
        if self._process.stdin is None:
            raise RuntimeError("the process was started without a pipe")
        # If the container has ended, that shows elsewhere.
        with suppress(BrokenPipeError, ConnectionResetError):
            self._process.stdin.write(json.dumps(message).encode() + b"\n")
            await self._process.stdin.drain()

    def close(self) -> None:
        """Without its input, it ends."""
        if self._process.stdin:
            self._process.stdin.close()


class Images:
    """Finds and pulls the images of containers."""

    def __init__(self, directory: Path, outside: Outside) -> None:
        """`directory` is for a file with a password, and no other user may open it."""
        self._directory = directory
        self._outside = outside

    async def pull(self, name: str, digest: str | None = None) -> LocalImage:
        """Get the newest image with this name, or the one with a digest.

        Raises PodmanUnavailable if that isn't possible.
        """
        options = ["--quiet", "--policy=always", "--retry=1"]
        name = full_name(name)
        if digest:
            name = f"{_without_tag(name)}@{digest}"
        if not name.startswith(f"{self._outside.registry}/"):
            await podman("pull", *options, name)
        else:
            login = await asyncio.to_thread(self._outside.registry_login)
            encoded = base64.b64encode(login.encode()).decode()
            file = self._directory / f"login-{id(login)}.json"
            file.write_text(json.dumps({"auths": {self._outside.registry: {"auth": encoded}}}))
            try:
                await podman("pull", *options, "--tls-verify=false", f"--authfile={file}", name)
            finally:
                file.unlink()
        found = await self.find(name)
        if found is None:
            raise PodmanUnavailable("the image was removed at once")
        return found

    async def find(self, name: str) -> LocalImage | None:
        """An image that is on the machine already, by its name or ID."""
        try:
            found = await podman(
                "image", "inspect", "--format={{.Id}} {{.Digest}}", full_name(name)
            )
        except PodmanUnavailable:
            return None
        return LocalImage(*found.split())


def full_name(image: str) -> str:
    """Short names are Docker's own, as for Docker."""
    if len(image) == 64 and "/" not in image and ":" not in image:
        return image
    first, slash, _ = image.partition("/")
    if slash and (first == "localhost" or "." in first or ":" in first):
        return image
    return f"docker.io/{image}" if slash else f"docker.io/library/{image}"


def _without_tag(image: str) -> str:
    name = image.partition("@")[0]
    before, colon, after = name.rpartition(":")
    # Otherwise, it is the port of a registry.
    return before if colon and "/" not in after else name


def name_prefix(server: str) -> str:
    return f"minicloud-service-{server[:12]}"


async def remove_secrets(prefix: str) -> None:
    names = (await podman("secret", "ls", "--format={{.Name}}")).split()
    if found := [name for name in names if name.startswith(f"{prefix}-")]:
        await podman("secret", "rm", *found)


def stop_timeout(container: ContainerSettings) -> int:
    return DEFAULT_STOP_TIMEOUT if container.stop_timeout is None else container.stop_timeout


async def _follow(process: Process, log: Log) -> None:
    async def read(stream: asyncio.StreamReader | None) -> None:
        while stream and (data := await stream.read(65536)):
            log.add(data)

    await asyncio.gather(read(process.stdout), read(process.stderr))
    await process.wait()
