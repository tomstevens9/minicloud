"""The databases component as the others see it."""

import asyncio
import hashlib
import json
import logging
import math
import shutil
import socket
from asyncio.subprocess import Process
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from minicloud.databases import settings as limits
from minicloud.databases.container import Container
from minicloud.databases.errors import (
    DatabasesUnavailable,
    InstanceExists,
    InstanceNotFound,
    InsufficientCapacity,
    InvalidCombination,
    InvalidSetting,
    WrongState,
)
from minicloud.databases.image import postgres_version
from minicloud.databases.keeper import Keeper, Space
from minicloud.databases.models import Changes, Instance, Page, Settings, Status
from minicloud.databases.relay import HOST, listen
from minicloud.databases.scram import verifier
from minicloud.databases.store import Goal, Record, Store
from minicloud.identity import ACCOUNT
from minicloud.live_copy import CopyServer
from minicloud.podman import PodmanUnavailable

_log = logging.getLogger("minicloud.databases")

# How often to look whether instances have started, in seconds.
_LOOK_EVERY = 0.2


class Databases:
    """Everything but `check()` must be used from the event loop."""

    host = HOST

    def __init__(
        self,
        directory: Path,
        runtime_directory: Path,
        region: str,
        *,
        min_free: int = 0,
        max_memory: int = 2048,
        reserved_ports: Collection[int] = (),
    ) -> None:
        """`max_memory` is for all running instances together, in MiB.

        `runtime_directory` is for sockets. `reserved_ports` are those that no instance may have.
        """
        self.sockets = runtime_directory / "ports"
        """A directory with a Unix socket for each instance, which is named after its port."""
        self._store = Store(directory)
        self._directory = directory
        self._region = region
        self._max_memory = max_memory
        self._reserved_ports = reserved_ports
        self._space = Space(directory, min_free)
        self._runtime_directory = runtime_directory
        self.sockets.mkdir(parents=True)
        # Functions run as another user, and have to find what is in it.
        self.sockets.chmod(0o755)
        # Says which containers are this server's. Others may be running on the same machine.
        self._id = hashlib.sha256(bytes(directory.resolve())).hexdigest()[:32]
        self._keepers: dict[str, Keeper] = {}
        # Held while deciding whether something may be done, and storing that it should be.
        self._deciding = asyncio.Lock()
        self._backups = CopyServer(directory, self._copy_running)

    def close(self) -> None:
        self._store.close()

    def check(self) -> None:
        """Raise an exception unless this component can work. It can without running instances."""
        self._store.check()

    async def start(self) -> None:
        """Begin to start every instance that should be running, without waiting for them."""
        records = await run_in_threadpool(self._store.all)
        memory = 0
        # The oldest come first, if there is no longer enough memory for all of them.
        for record in sorted(records, key=lambda record: record.created_at):
            keeper = self._add_keeper(record)
            if record.goal is Goal.RUNNING:
                memory += limits.CLASSES[record.instance_class]
                if memory > self._max_memory:
                    memory -= limits.CLASSES[record.instance_class]
                    keeper.status = Status.INSUFFICIENT_CAPACITY
                    entry = {"database": record.name, "problem": "--max-database-memory is too low"}
                    _log.warning(json.dumps(entry))
            keeper.start()
        await self._backups.start()

    async def wait_until_started(self) -> None:
        """Wait until no instance is starting any more, whether or not that worked."""
        while any(
            keeper.status in (Status.STARTING, Status.CREATING) for keeper in self._keepers.values()
        ):
            await asyncio.sleep(_LOOK_EVERY)

    async def stop(self) -> None:
        """Stop every instance. They start again with the server."""
        await self._backups.stop()
        keepers = list(self._keepers.values())
        for keeper in keepers:
            keeper.close()
        await asyncio.gather(*(keeper.wait_closed() for keeper in keepers))

    def arn(self, name: str) -> str:
        return f"arn:aws:rds:{self._region}:{ACCOUNT}:db:{name}"

    async def get(self, name: str) -> Instance:
        return self._describe(await run_in_threadpool(self._store.get, name))

    async def list_instances(
        self, *, after: str = "", limit: int, resource_ids: Collection[str] | None = None
    ) -> Page:
        """List instances whose names sort after `after`, or only those with certain IDs."""
        found = [
            self._describe(record)
            for record in await run_in_threadpool(self._store.all)
            if record.name > after
            and (resource_ids is None or record.resource_id in resource_ids)
            # It may have been deleted since.
            and record.name in self._keepers
        ]
        return Page(found[:limit], len(found) > limit)

    async def create(self, name: str, settings: Settings) -> Instance:
        limits.check_name(name)
        limits.check_class(settings.instance_class)
        limits.check_storage(settings.storage)
        limits.check_user(settings.user)
        limits.check_password(settings.password)
        if settings.database is not None:
            limits.check_database(settings.database)
        if settings.port is not None:
            limits.check_port(settings.port)
        try:
            version = await postgres_version()
        except PodmanUnavailable as error:
            raise DatabasesUnavailable(str(error)) from error
        if settings.version not in (None, version, version.partition(".")[0]):
            raise InvalidCombination(f"Cannot find version {settings.version} for postgres")
        # This takes a few milliseconds, on purpose.
        secret = await run_in_threadpool(verifier, settings.password)
        async with self._deciding:
            records = await run_in_threadpool(self._store.all)
            if any(record.name == name for record in records):
                raise InstanceExists("DB instance already exists")
            self._check_memory(records, name, settings.instance_class)
            port, listener = self._take_port(settings.port, {record.port for record in records})
            try:
                record = await run_in_threadpool(
                    lambda: self._store.add(
                        name=name,
                        instance_class=settings.instance_class,
                        storage=settings.storage,
                        user=settings.user,
                        database=settings.database,
                        port=port,
                        version=version,
                        verifier=secret,
                    )
                )
            except BaseException:
                listener.close()
                raise
            keeper = self._add_keeper(record)
            keeper.take_port(listener)
            keeper.start()
            return self._describe(record)

    async def modify(self, name: str, changes: Changes) -> Instance:
        if changes.instance_class is not None:
            limits.check_class(changes.instance_class)
        if changes.password is not None:
            limits.check_password(changes.password)
        async with self._deciding:
            record = await run_in_threadpool(self._store.get, name)
            keeper = self._keeper(name)
            instance_class = _if_different(changes.instance_class, record.instance_class)
            storage = _if_different(changes.storage, record.storage)
            if storage is not None:
                storage = _larger_storage(record.storage, storage)
            if instance_class is None and storage is None and changes.password is None:
                return self._describe(record)
            if not changes.immediately and (instance_class or storage):
                raise InvalidCombination(
                    "Changing DBInstanceClass or AllocatedStorage needs ApplyImmediately, because "
                    "this server has no maintenance window."
                )
            only_class = storage is None and changes.password is None
            if keeper.status is Status.STOPPED and only_class:
                pass
            elif keeper.status not in (Status.AVAILABLE, Status.STORAGE_FULL):
                raise _wrong_state(name, keeper, "can't be modified")
            if instance_class and record.goal is Goal.RUNNING:
                self._check_memory(await run_in_threadpool(self._store.all), name, instance_class)
            secret = changes.password and await run_in_threadpool(verifier, changes.password)
            record = await run_in_threadpool(
                lambda: self._store.change(
                    name, instance_class=instance_class, storage=storage, verifier=secret
                )
            )
            if keeper.status is not Status.STOPPED:
                self._begin(keeper, Status.MODIFYING)
            return self._describe(record)

    async def delete(self, name: str) -> Instance:
        async with self._deciding:
            await run_in_threadpool(self._store.get, name)
            keeper = self._keeper(name)
            if keeper.status is Status.DELETING:
                raise WrongState(f"Instance {name} is already being deleted.")
            record = await run_in_threadpool(lambda: self._store.change(name, goal=Goal.DELETED))
            self._begin(keeper, Status.DELETING)
            return self._describe(record)

    async def start_instance(self, name: str) -> Instance:
        async with self._deciding:
            record = await run_in_threadpool(self._store.get, name)
            keeper = self._keeper(name)
            if keeper.status is not Status.STOPPED:
                raise _wrong_state(name, keeper, "can't be started")
            self._check_memory(
                await run_in_threadpool(self._store.all), name, record.instance_class
            )
            record = await run_in_threadpool(lambda: self._store.change(name, goal=Goal.RUNNING))
            self._begin(keeper, Status.STARTING)
            return self._describe(record)

    async def stop_instance(self, name: str) -> Instance:
        async with self._deciding:
            await run_in_threadpool(self._store.get, name)
            keeper = self._keeper(name)
            if keeper.status is not Status.AVAILABLE:
                raise _wrong_state(name, keeper, "can't be stopped")
            record = await run_in_threadpool(lambda: self._store.change(name, goal=Goal.STOPPED))
            self._begin(keeper, Status.STOPPING)
            return self._describe(record)

    async def reboot(self, name: str) -> Instance:
        async with self._deciding:
            record = await run_in_threadpool(self._store.get, name)
            keeper = self._keeper(name)
            if keeper.status is not Status.AVAILABLE:
                raise _wrong_state(name, keeper, "can't be rebooted")
            keeper.restart = True
            self._begin(keeper, Status.REBOOTING)
            return self._describe(record)

    def _begin(self, keeper: Keeper, status: Status) -> None:
        keeper.status = status
        keeper.wake()

    def _keeper(self, name: str) -> Keeper:
        keeper = self._keepers.get(name)
        if keeper is None:
            raise InstanceNotFound(f"DBInstance {name} not found.")
        return keeper

    def _add_keeper(self, record: Record) -> Keeper:
        directory = self._directory / record.directory
        sockets = self._runtime_directory / record.directory

        def forget() -> None:
            shutil.rmtree(sockets, ignore_errors=True)
            # Its name can be used again before this is called.
            if self._keepers.get(record.name) is keeper:
                del self._keepers[record.name]

        keeper = Keeper(
            record,
            self._store,
            Container(directory, sockets, record.name, self._id),
            directory,
            sockets,
            self.sockets,
            self._space,
            forget,
        )
        self._keepers[record.name] = keeper
        return keeper

    def _describe(self, record: Record) -> Instance:
        return Instance(
            name=record.name,
            resource_id=record.resource_id,
            instance_class=record.instance_class,
            storage=record.storage,
            user=record.user,
            database=record.database,
            port=record.port,
            version=record.version,
            created_at=record.created_at,
            status=self._keeper(record.name).status,
            password_pending=record.ready and record.verifier is not None,
        )

    def _check_memory(self, records: Collection[Record], name: str, instance_class: str) -> None:
        """Refuse if there is too little for an instance to run with this class."""
        used = sum(
            limits.CLASSES[record.instance_class]
            for record in records
            if record.goal is Goal.RUNNING and record.name != name
        )
        if used + limits.CLASSES[instance_class] > self._max_memory:
            raise InsufficientCapacity(
                f"Running instances may have {self._max_memory} MiB of memory together, and "
                f"{used} MiB are taken. Stop one, or start the server with a higher "
                "--max-database-memory."
            )

    def _take_port(self, wanted: int | None, taken: Collection[int]) -> tuple[int, socket.socket]:
        ports = [wanted] if wanted else range(limits.FIRST_PORT, limits.LAST_PORT + 1)
        for port in ports:
            if port not in taken and port not in self._reserved_ports:
                try:
                    return port, listen(port)
                except OSError:
                    continue
        raise InvalidSetting(f"Port {wanted} is already in use." if wanted else "No port is free.")

    @asynccontextmanager
    async def _copy_running(self, directory: str) -> AsyncIterator[Process | None]:
        """Begin to back up an instance, if it can be while it runs."""
        container = self._find_running(directory)
        yield await container.back_up() if container else None

    def _find_running(self, directory: str) -> Container | None:
        for keeper in self._keepers.values():
            if keeper.container.directory.name == directory and keeper.status in (
                Status.AVAILABLE,
                Status.MODIFYING,
            ):
                return keeper.container
        return None


def _if_different[T](new: T | None, old: T) -> T | None:
    return None if new == old else new


def _larger_storage(old: int, new: int) -> int:
    """AWS rounds up an increase of less than 10%."""
    if new < old:
        raise InvalidSetting("AllocatedStorage can't be reduced.")
    size = max(new, math.ceil(old * 11 / 10))
    limits.check_storage(size)
    return size


def _wrong_state(name: str, keeper: Keeper, problem: str) -> WrongState:
    return WrongState(f"Instance {name} {problem} while its status is {keeper.status}.")
