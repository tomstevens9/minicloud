"""The services component as the others see it."""

import asyncio
import hashlib
import json
import logging
from asyncio.subprocess import Process
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from minicloud.identity import ACCOUNT, Identity
from minicloud.identity import Service as Trusted
from minicloud.live_copy import CopyServer
from minicloud.parameters import Parameters
from minicloud.podman import PodmanUnavailable
from minicloud.services.containers import Containers, Images, Outside, name_prefix, remove_secrets
from minicloud.services.errors import TaskNotFound
from minicloud.services.importing import remove_interrupted_imports
from minicloud.services.keeper import Keeper, SecretUnavailable, Shared
from minicloud.services.models import (
    Cluster,
    Definition,
    DefinitionSettings,
    Event,
    Page,
    Service,
    Status,
    Task,
)
from minicloud.services.snapshot import FilesLock
from minicloud.services.store import Store
from minicloud.services.volumes import Volumes

_log = logging.getLogger("minicloud.services")

# Longer than anything that a request waits for here takes.
_PATIENCE = 10
_LOOK_AGAIN_AFTER = 0.5
_TRY_AGAIN_AFTER = 10


class Services:
    """Except for start() and stop(), every method may block, and is safe to use from any thread."""

    def __init__(
        self,
        directory: Path,
        runtime_directory: Path,
        region: str,
        identity: Identity,
        parameters: Parameters,
        outside: Outside,
        max_memory: int,
    ) -> None:
        """`runtime_directory` is where only this server's user may look.

        `max_memory` is for all tasks together, in MiB.
        """
        self._directory = directory
        self._store = Store(directory)
        self._region = region
        self._identity = identity
        self._parameters = parameters
        self._outside = outside
        self._max_memory = max_memory
        self._reserved: dict[str, int] = {}
        runtime_directory.mkdir(parents=True, exist_ok=True)
        # Says which containers are this server's. Others may be running on the same machine.
        self._id = hashlib.sha256(bytes(directory.resolve())).hexdigest()[:32]
        self._volumes = Volumes(directory, name_prefix(self._id))
        self._shared = Shared(
            store=self._store,
            images=Images(runtime_directory, outside),
            volumes=self._volumes,
            read_secrets=self._read_secrets,
            reserve=self._reserve,
        )
        # Taken as early as possible, because containers of a server that was killed may still be
        # writing, which a backup couldn't know.
        self._files = FilesLock(directory)
        self._files.take()
        self._copies = CopyServer(directory, self._copy_volume)
        self._keepers: dict[str, Keeper] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._beginning: asyncio.Task[None] | None = None
        self._open = False

    def close(self) -> None:
        self._files.release()
        self._store.close()

    async def start(self, databases_started: Callable[[], Awaitable[None]]) -> None:
        """Begin to start what should run, once the databases have started."""
        self._loop = asyncio.get_running_loop()
        self._beginning = asyncio.create_task(self._begin(databases_started))

    async def _begin(self, databases_started: Callable[[], Awaitable[None]]) -> None:
        await databases_started()
        while True:
            try:
                await self._start_keepers()
                return
            except Exception as error:  # noqa: BLE001
                # Such as a full disk. Without this, no service would run, and nothing would say so.
                entry = {"problem": "services can't start", "exception": str(error) or repr(error)}
                _log.warning(json.dumps(entry))
            await asyncio.sleep(_TRY_AGAIN_AFTER)

    async def _start_keepers(self) -> None:
        # A backup that began while no server was running copies the volumes itself.
        while not self._files.take():
            await asyncio.sleep(_LOOK_AGAIN_AFTER)
        self._volumes.prepare()
        await run_in_threadpool(self._remove_interrupted_imports)
        services = await run_in_threadpool(self._store.all_services)
        try:
            if services and not self._open:
                await self._remove_leftovers()
        except PodmanUnavailable as error:
            # Those that keep a service say so too, and go on trying.
            _log.warning(json.dumps({"problem": "can't clean up", "exception": str(error)}))
        # From here on, new services get a keeper at once. Before, they are only in the store.
        self._open = True
        for service in await run_in_threadpool(self._store.all_services):
            self._wake(service)
        await self._copies.start()

    def _remove_interrupted_imports(self) -> None:
        try:
            remove_interrupted_imports(self._directory)
        except OSError as error:
            # They only take up space, so the services can start anyway.
            entry = {"problem": "can't remove an interrupted import", "exception": str(error)}
            _log.warning(json.dumps(entry))

    async def _remove_leftovers(self) -> None:
        """Those of a server that was killed. Containers are left to the keepers."""
        await remove_secrets(name_prefix(self._id))
        await self._volumes.remove_scratch()

    async def stop(self) -> None:
        """Stop every task. They start again with the server."""
        self._open = False
        # First, because it could start the copies again.
        if self._beginning:
            self._beginning.cancel()
            await asyncio.gather(self._beginning, return_exceptions=True)
        await self._copies.stop()
        keepers = list(self._keepers.values())
        for keeper in keepers:
            keeper.close()
        await asyncio.gather(*(keeper.wait_closed() for keeper in keepers))
        self._files.release()

    @asynccontextmanager
    async def _copy_volume(self, name: str) -> AsyncIterator[Process | None]:
        """Begin to copy a volume, unless it isn't certain what uses it.

        Whatever does is paused until this ends.
        """
        async with self._volumes.using([name]):
            if any(keeper.has_leftovers for keeper in self._keepers.values()):
                yield None
                return
            keepers = [keeper for keeper in self._keepers.values() if keeper.uses(name)]
            try:
                for keeper in keepers:
                    await keeper.pause()
                yield await self._volumes.copy(name)
            finally:
                for keeper in keepers:
                    await keeper.resume()

    def _wake(self, service: Service) -> None:
        """Only on the event loop."""
        key = f"{service.cluster}/{service.name}"
        if keeper := self._keepers.get(key):
            keeper.wake()
        elif self._open:
            self._keepers[key] = Keeper(
                service,
                Containers(self._id, key, self._outside),
                self._shared,
                lambda: self._keepers.pop(key, None),
            )

    def _tell_keeper(self, service: Service) -> Service:
        if self._loop:
            self._loop.call_soon_threadsafe(self._wake, service)
        return service

    def _reserve(self, key: str, memory: int) -> bool:
        used = sum(self._reserved.values())
        if memory and used + memory > self._max_memory:
            return False
        if memory:
            self._reserved[key] = memory
        elif self._reserved.pop(key, None):
            for keeper in self._keepers.values():
                keeper.wake()
        return True

    def _read_secrets(self, definition: Definition) -> Mapping[str, Mapping[str, str]]:
        role = definition.settings.execution_role or ""
        return {
            container.name: {
                variable: self._read_secret(role, source) for variable, source in container.secrets
            }
            for container in definition.settings.containers
        }

    def _read_secret(self, role: str, source: str) -> str:
        """The value of a parameter, from its name or ARN."""
        names = [source]
        if source.startswith("arn:"):
            prefix = self._parameters.arn("")
            if not source.startswith(prefix):
                raise SecretUnavailable(f"{source} is not a parameter of this server")
            name = source.removeprefix(prefix)
            # Only a path has a / in it, and that starts with another.
            names = [f"/{name}"] if "/" in name else [name, f"/{name}"]
        arn = self._parameters.arn(names[0])
        if not self._identity.role_allows(role, Trusted.ECS_TASKS, "ssm:GetParameters", arn):
            raise SecretUnavailable(
                f"the role {role} does not exist, does not trust {Trusted.ECS_TASKS}, or may not "
                f"perform ssm:GetParameters on {arn}"
            )
        found = self._parameters.find(names)
        if not found:
            raise SecretUnavailable(f"there is no parameter {source}")
        return found[0].value

    def check(self) -> None:
        """Raise an exception unless this component can work. It can without running services."""
        self._store.check()

    def arn(self, kind: str, name: str) -> str:
        """Of a `cluster`, `service`, `task` or `task-definition`."""
        return f"arn:aws:ecs:{self._region}:{ACCOUNT}:{kind}/{name}"

    # Clusters

    def create_cluster(self, name: str) -> Cluster:
        """Return the one that exists, if there is one."""
        return self._store.create_cluster(name)

    def find_clusters(self, names: Sequence[str]) -> Sequence[Cluster]:
        """Those that exist, or have existed."""
        return self._store.find_clusters(names)

    def list_clusters(self, *, after: str = "", limit: int) -> Page[Cluster]:
        return self._store.list_clusters(after=after, limit=limit)

    def delete_cluster(self, name: str) -> Cluster:
        return self._store.delete_cluster(name)

    # Task definitions

    def register(self, family: str, settings: DefinitionSettings) -> Definition:
        return self._store.register(family, settings)

    def get_definition(self, family: str, revision: int | None = None) -> Definition:
        """Without a revision, the newest one that is active."""
        return self._store.get_definition(family, revision)

    def deregister(self, family: str, revision: int) -> Definition:
        """What uses it goes on, but nothing new can."""
        return self._store.deregister(family, revision)

    def list_definitions(
        self,
        *,
        family: str | None = None,
        status: Status = Status.ACTIVE,
        after: tuple[str, int] = ("", 0),
        limit: int,
    ) -> Page[tuple[str, int]]:
        """Families and revisions, in this order."""
        return self._store.list_definitions(family=family, status=status, after=after, limit=limit)

    # Services

    def create_service(
        self,
        cluster: str,
        name: str,
        definition: tuple[str, int | None],
        desired_count: int,
        token: str | None = None,
    ) -> Service:
        """With the token of the request that created a service, return that one."""
        return self._tell_keeper(
            self._store.create_service(cluster, name, definition, desired_count, token)
        )

    def update_service(
        self,
        cluster: str,
        name: str,
        *,
        definition: tuple[str, int | None] | None = None,
        desired_count: int | None = None,
        deploy: bool = False,
    ) -> Service:
        """With `deploy`, its task is replaced even if the definition is the same."""
        return self._tell_keeper(
            self._store.update_service(
                cluster, name, definition=definition, desired_count=desired_count, deploy=deploy
            )
        )

    def delete_service(self, cluster: str, name: str, *, force: bool = False) -> Service:
        """It is draining until its task has stopped, and can still be described afterwards."""
        self._tell_keeper(self._store.delete_service(cluster, name, force=force))
        if self._loop:
            key = f"{cluster}/{name}"
            asyncio.run_coroutine_threadsafe(self._wait_if_idle(key), self._loop).result()
        return self._store.get_service(cluster, name)

    async def _wait_if_idle(self, key: str) -> None:
        """Wait for the end of a service without a task, which only takes a moment."""
        keeper = self._keepers.get(key)
        if keeper and keeper.current is None:
            await asyncio.wait([asyncio.ensure_future(keeper.wait_closed())], timeout=_PATIENCE)

    def get_service(self, cluster: str, name: str) -> Service:
        """It may have been deleted."""
        return self._store.get_service(cluster, name)

    def all_services(self) -> Sequence[Service]:
        """Those of every cluster that haven't been deleted, the oldest first."""
        return self._store.all_services()

    def list_services(self, cluster: str, *, after: str = "", limit: int) -> Page[Service]:
        return self._store.list_services(cluster, after=after, limit=limit)

    # Tasks

    def events(self, service: Service) -> Sequence[Event]:
        """The newest comes first. They are forgotten when the server stops."""
        keeper = self._keepers.get(f"{service.cluster}/{service.name}")
        return keeper.events if keeper else ()

    def logs(self, service: Service) -> Mapping[str, bytes]:
        """The end of what each container has written, also in earlier tasks of the same family.

        They are forgotten when the server stops.
        """
        keeper = self._keepers.get(f"{service.cluster}/{service.name}")
        logs = dict(keeper.logs) if keeper else {}
        return {name: log.end() for (family, name), log in logs.items() if family == service.family}

    def list_tasks(self, cluster: str, service: str | None = None) -> Sequence[Task]:
        """Those that there are, and the last ones that have stopped."""
        self._store.list_services(cluster, limit=1)
        if service is not None:
            self._store.get_service(cluster, service)
        found: list[Task] = []
        for keeper in list(self._keepers.values()):
            # In this order, so that one that stops in the meantime isn't missed.
            current = keeper.current
            tasks = {task.id: task for task in (current, *keeper.stopped) if task}
            found += [
                task
                for task in tasks.values()
                if task.cluster == cluster and service in (None, task.service)
            ]
        return sorted(found, key=lambda task: task.id)

    def stop_task(self, cluster: str, id: str, reason: str) -> Task:
        """Its service then starts another."""
        self._find_task(cluster, id)

        async def stop() -> None:
            for keeper in self._keepers.values():
                keeper.stop_task(id, reason)

        if self._loop:
            asyncio.run_coroutine_threadsafe(stop(), self._loop).result(_PATIENCE)
        return self._find_task(cluster, id)

    def _find_task(self, cluster: str, id: str) -> Task:
        for task in self.list_tasks(cluster):
            if task.id == id:
                return task
        raise TaskNotFound("The referenced task was not found.")
