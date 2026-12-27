"""Keeps one instance the way it should be: running, stopped or deleted.

There is one keeper for each instance, and only its loop touches the container and the files. What
the instance should be is in the store. After changing that, wake its keeper.
"""

import asyncio
import json
import logging
import os
import shutil
import socket
from collections.abc import Callable
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from minicloud.databases.container import (
    BACKUP,
    DATA,
    UNFINISHED,
    Container,
    ContainerEnded,
    Running,
    remove_files,
)
from minicloud.databases.image import postgres_version
from minicloud.databases.models import Status
from minicloud.databases.relay import Relay, listen
from minicloud.databases.settings import ADMIN_DATABASE, DEFAULT_DATABASE
from minicloud.databases.store import Goal, Record, Store
from minicloud.podman import PodmanUnavailable

_log = logging.getLogger("minicloud.databases")

_MAX_FAILURES = 5
# An instance that has run for this long is working, whatever happens next.
_WORKING_AFTER = 60
_LOOK_FOR_SPACE_EVERY = 10
_ASK_WHETHER_READY_EVERY = 0.1
# How long to wait when the machine can't run containers. That isn't the instance's fault.
_TRY_PODMAN_AGAIN = 10
_GIB = 1024**3


class Space:
    """Whether the disk has room for databases to grow."""

    def __init__(self, directory: Path, min_free: int) -> None:
        self._directory = directory
        # Less than what uploads leave free. Otherwise, uploads could stop every database.
        self._stop_below = min_free // 2
        self._start_above = min_free * 3 // 4

    def is_enough(self, instance: Path, allocated: int, *, running: bool) -> bool:
        """Whether an instance may use the disk, which has `allocated` bytes for it."""
        needed = self._stop_below if running else self._start_above
        size = _size(instance / DATA)
        free = shutil.disk_usage(self._directory).free
        backup = instance / BACKUP
        if backup.exists():
            # It is unpacked before the instance starts. What an earlier attempt has left is removed
            # before that.
            free += size + _size(instance / UNFINISHED)
            size = backup.stat().st_size
            needed += size
        return free >= needed and size <= allocated


class Keeper:
    def __init__(
        self,
        record: Record,
        store: Store,
        container: Container,
        directory: Path,
        sockets: Path,
        shared_sockets: Path,
        space: Space,
        on_deleted: Callable[[], None],
    ) -> None:
        self.name = record.name
        self.status = _first_status(record)
        self.restart = False
        """Whether a running instance has to stop and start again."""
        self.container = container
        self._store = store
        self._directory = directory
        self._shared_sockets = shared_sockets
        self._space = space
        self._on_deleted = on_deleted
        self._relay = Relay(record.port, sockets, lambda: self.status in _OPEN and self._serving)
        self._listener: socket.socket | None = None
        self._relaying = False
        self._serving = False
        self._wake = asyncio.Event()
        self._closing = False
        self._task: asyncio.Task[None] | None = None

    def take_port(self, listener: socket.socket) -> None:
        """Use a port that has been taken for a new instance."""
        self._listener = listener

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def wake(self) -> None:
        """Say that what the store has about this instance is different."""
        self._wake.set()

    def close(self) -> None:
        """Begin to stop, because the server does. The instance itself should still be running."""
        self._closing = True
        self._wake.set()

    async def wait_closed(self) -> None:
        if self._task:
            await self._task

    async def _run(self) -> None:
        while True:
            try:
                await self._keep()
                return
            except Exception as error:
                # Such as a full disk. Without this, nothing would look after the instance.
                self._report("an error", error)
                self._serving = False
                await self._pause(_TRY_PODMAN_AGAIN)
                if self._closing:
                    return

    async def _keep(self) -> None:
        failures = 0
        loop = asyncio.get_running_loop()
        while True:
            self._wake.clear()
            record = await run_in_threadpool(self._store.get, self.name)
            if self._closing:
                await self._close_down()
                return
            started = loop.time()
            try:
                if record.goal is Goal.DELETED:
                    await self._delete()
                    return
                if record.goal is Goal.STOPPED:
                    await self.container.remove()
                    self._rest(Status.STOPPED)
                    await self._wake.wait()
                elif self.status is Status.INSUFFICIENT_CAPACITY or failures >= _MAX_FAILURES:
                    # A server that was killed may have left it running.
                    await self.container.remove()
                    if failures:
                        self._rest(Status.FAILED)
                    await self._wake.wait()
                elif not await self._has_space(record, running=False):
                    await self.container.remove()
                    self._rest(Status.STORAGE_FULL)
                    await self._pause(_LOOK_FOR_SPACE_EVERY)
                else:
                    await self._serve(record)
                    failures = 0
            except PodmanUnavailable as error:
                self._report("Podman can't run it", error)
                await self._pause(_TRY_PODMAN_AGAIN)
            except (ContainerEnded, OSError) as error:
                # OSError is most likely about the port.
                if loop.time() - started > _WORKING_AFTER:
                    failures = 0
                failures += 1
                self._report("it stopped or could not start", error)
                if self.status is not Status.CREATING:
                    self._rest(Status.STARTING)
                if failures < _MAX_FAILURES:
                    await self._pause(2 ** (failures - 1))

    async def _pause(self, seconds: float) -> None:
        """Wait for a while, or until something has changed."""
        try:
            async with asyncio.timeout(seconds):
                await self._wake.wait()
        except TimeoutError:
            pass

    def _rest(self, status: Status) -> None:
        # Once a request has been acknowledged, nobody may see a status from before it was done.
        if self.status is not Status.DELETING and not self._wake.is_set():
            self.status = status

    async def _has_space(self, record: Record, *, running: bool) -> bool:
        allocated = record.storage * _GIB
        return await run_in_threadpool(
            self._space.is_enough, self._directory, allocated, running=running
        )

    async def _serve(self, record: Record) -> None:
        """Run the instance until it has to stop, or something else about it has to be done."""
        # First of all, because a container that is left over may still be using the files.
        await self.container.remove()
        await run_in_threadpool(self.container.prepare)
        if not self._relaying:
            self._listener = self._listener or listen(record.port)
            await self._relay.start(self._listener, self._shared_sockets)
            self._relaying = True
        version = await postgres_version()
        if version != record.version:
            await run_in_threadpool(self._store.change, self.name, version=version)
        backup = self._directory / BACKUP
        if backup.exists():
            if not await self._finish(await self.container.unpack_backup(), record):
                return
            await run_in_threadpool(_remove_durably, backup)
        # Whatever an interrupted attempt has left is not worth keeping.
        elif not record.ready and not await self._finish(await self.container.initialise(), record):
            return
        self.restart = False
        running = await self.container.start(record.instance_class)
        ready = False
        try:
            ready = await self._wait_until_ready(running, record)
            if ready:
                await self._watch(running, record)
        finally:
            self._serving = False
            # Until it is ready, there are no clients to disconnect and nothing new to store. A
            # container that is only just starting can miss that it was told to stop.
            await running.stop(cleanly=ready)

    async def _finish(self, script: Running, started: Record) -> bool:
        """Return whether a script has done its work. Otherwise, the instance has to stop first."""
        try:
            while not await script.has_finished(_ASK_WHETHER_READY_EVERY):
                if await self._was_told_to_stop(started):
                    return False
            return True
        finally:
            await script.stop(cleanly=False)

    async def _wait_until_ready(self, running: Running, started: Record) -> bool:
        """Return whether it is. Otherwise, it has to stop before that."""
        while not await run_in_threadpool(self.container.is_ready):
            if await self._was_told_to_stop(started):
                return False
            await running.wait(_ASK_WHETHER_READY_EVERY)
        return True

    async def _was_told_to_stop(self, started: Record) -> bool:
        if not self._wake.is_set():
            return False
        self._wake.clear()
        return self._must_stop(await run_in_threadpool(self._store.get, self.name), started)

    def _must_stop(self, record: Record, started: Record) -> bool:
        return (
            self._closing
            or self.restart
            or record.goal is not Goal.RUNNING
            or record.instance_class != started.instance_class
        )

    async def _watch(self, running: Running, started: Record) -> None:
        """Return when the instance has to stop, for whatever reason."""
        while True:
            self._wake.clear()
            record = await run_in_threadpool(self._store.get, self.name)
            if self._must_stop(record, started):
                return
            if record.verifier:
                if not record.ready:
                    # Nobody else has been able to connect yet, so this database is still harmless.
                    await self.container.execute(_CREATE_ADMIN_DATABASE, DEFAULT_DATABASE)
                await self.container.execute(_set_up(record))
                await run_in_threadpool(self._store.finish_password, self.name, record.verifier)
            self._serving = True
            self._rest(Status.AVAILABLE)
            woken = asyncio.create_task(self._wake.wait())
            try:
                await running.wait(_LOOK_FOR_SPACE_EVERY, woken)
            finally:
                woken.cancel()
            if not await self._has_space(record, running=True):
                return

    async def _delete(self) -> None:
        await self.container.remove(cleanly=False)
        self._stop_listening()
        await remove_files(self._directory)
        await run_in_threadpool(self._store.remove, self.name)
        self._on_deleted()

    async def _close_down(self) -> None:
        self._stop_listening()

    def _stop_listening(self) -> None:
        self._relay.close()
        self._relaying = False
        if self._listener:
            self._listener.close()
            self._listener = None

    def _report(self, problem: str, error: Exception) -> None:
        entry = {"database": self.name, "problem": problem, "exception": str(error) or repr(error)}
        _log.warning(json.dumps(entry))


# In these, clients that are connected stay connected.
_OPEN = {Status.AVAILABLE, Status.MODIFYING, Status.STOPPING, Status.REBOOTING}


def _first_status(record: Record) -> Status:
    match record.goal:
        case Goal.DELETED:
            return Status.DELETING
        case Goal.STOPPED:
            return Status.STOPPED
        case Goal.RUNNING:
            return Status.STARTING if record.ready else Status.CREATING


_CREATE_ADMIN_DATABASE = f"""
CREATE DATABASE {ADMIN_DATABASE};
REVOKE ALL ON DATABASE {ADMIN_DATABASE} FROM PUBLIC;
"""


def _set_up(record: Record) -> str:
    """SQL for a new password, and before that for what a new instance needs.

    The names have only letters, digits and underscores, and the verifier has no quotes either.
    """
    role = f"\"{record.user}\" PASSWORD '{record.verifier}'"
    if record.ready:
        return f"ALTER ROLE {role};"
    statements = [
        f"CREATE ROLE {role} LOGIN CREATEDB CREATEROLE;",
        f'ALTER DATABASE {DEFAULT_DATABASE} OWNER TO "{record.user}";',
    ]
    if record.database not in (None, DEFAULT_DATABASE):
        statements.append(f'CREATE DATABASE "{record.database}" OWNER "{record.user}";')
    return "\n".join(statements)


def _size(directory: Path) -> int:
    """How many bytes the files have. PostgreSQL may remove some of them in the meantime."""
    total = 0
    for folder, _, names in os.walk(directory):
        for name in names:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except FileNotFoundError:
                continue
    return total


def _remove_durably(path: Path) -> None:
    """If this were undone by a power cut, the backup would replace what was written since."""
    path.unlink()
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
