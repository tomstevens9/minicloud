"""One container, in which PostgreSQL uses the files of one instance.

An instance has a directory with these files:

    lock        Held by whoever uses the rest: a container, or a backup of a stopped instance
    data/       PostgreSQL's own files
    new/        What becomes `data` once it is complete
    backup.tar  What `data` has to be made from, after a backup has been restored

PostgreSQL runs as a user of the container's own, so someone who takes it over can't act as this
server's user. Its group is the server's, which may read the files but not change them.
"""

import asyncio
import os
from asyncio.subprocess import Process
from contextlib import suppress
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from minicloud.databases.image import IMAGE
from minicloud.databases.settings import ADMIN, ADMIN_DATABASE, CLASSES
from minicloud.podman import PodmanUnavailable, absolute, mount, podman, remove, start

LOCK = "lock"
DATA = "data"
UNFINISHED = "new"
BACKUP = "backup.tar"
SOCKET = ".s.PGSQL.5432"

_FILES = "/instance"
_SOCKETS = "/socket"
_SETTINGS = "/run/settings"
_USER = "999:0"
_MIB = 1024 * 1024
_STOP_SECONDS = 45
_LIMITS_IGNORED = 78
_MAX_LOG = 4096

# Every script starts by waiting for the lock, which the container then keeps for as long as any of
# its processes lives. PostgreSQL's own lock file can't tell whether a process in another container
# uses the files. Without the trap, the first process of a container ignores being told to stop.
_LOCK = f"""
trap 'exit 1' INT TERM
exec 9<> {_FILES}/{LOCK}
flock 9 & wait $!
cd {_FILES}
"""

# RDS uses this locale too. The group is allowed to read the files. initdb flushes them to the disk
# itself. After that, only the new name is left to flush. `sync` without a file would wait for
# everything that any program on the machine has written.
_INITIALISE = f"""{_LOCK}
rm -rf {DATA} {UNFINISHED}
initdb --username={ADMIN} --allow-group-access --encoding=UTF8 --locale=en_US.UTF-8 \\
    --pgdata={UNFINISHED} > /dev/null
mv {UNFINISHED} {DATA}
sync .
"""

_UNPACK = f"""{_LOCK}
rm -rf {DATA} {UNFINISHED}
trap 'rm -rf {UNFINISHED}' EXIT
mkdir --mode=750 {UNFINISHED}
tar --extract --preserve-permissions --file={BACKUP} --directory={UNFINISHED}
initdb --sync-only --pgdata={UNFINISHED} > /dev/null
mv {UNFINISHED} {DATA}
sync .
"""

# Only processes in this container that run as PostgreSQL's user can be the admin. Everyone else
# comes through the server, and needs a password.
_RUN = f"""{_LOCK}
if [ "$(cat /sys/fs/cgroup/memory.max)" != "$1" ] || [ "$(cat /sys/fs/cgroup/pids.max)" = max ]
then exit {_LIMITS_IGNORED}; fi
shift
rm -f {DATA}/postmaster.pid
cat > {_SETTINGS}/hba.conf <<'END'
local all {ADMIN} peer map=admin
local replication {ADMIN} peer map=admin
local all all scram-sha-256
END
echo 'admin postgres {ADMIN}' > {_SETTINGS}/ident.conf
exec postgres -D {DATA} "$@"
"""

# A replication slot stops PostgreSQL from removing the log of what is written during the backup,
# which has to be in it. It is a temporary one, which goes away with the session of psql.
_BACK_UP = f"""
exec psql --username={ADMIN} --host={_SOCKETS} --no-psqlrc --quiet --output=/dev/null \\
    --set=ON_ERROR_STOP=1 {ADMIN_DATABASE} <<'END'
SELECT pg_create_physical_replication_slot('minicloud_' || pg_backend_pid(), true, true);
\\! pg_basebackup --username={ADMIN} --host={_SOCKETS} --pgdata=- --format=tar --wal-method=fetch \
--checkpoint=fast --no-manifest
\\if :SHELL_ERROR
SELECT 1 / 0;
\\endif
END
"""


class ContainerEnded(Exception):
    """PostgreSQL has stopped, or could not do what it was told."""


class Container:
    def __init__(self, directory: Path, sockets: Path, name: str, server: str) -> None:
        """`directory` has the instance's files, and PostgreSQL's socket will be in `sockets`.

        `name` is the instance's, and `server` tells this server's containers from others.
        """
        self.directory = directory
        self._sockets = sockets
        # Always the same, so that Podman itself refuses to start a second one. A copy of the data
        # that another server uses has the same directories, so the name says whose it is too.
        self._name = f"minicloud-database-{server[:12]}-{directory.name}"
        self._labels = [f"--label=minicloud.database={name}", f"--label=minicloud.server={server}"]

    def prepare(self) -> None:
        """Create what is missing in the directories, and let the container write to them."""
        for directory in (self.directory, self._sockets):
            directory.mkdir(exist_ok=True)
            directory.chmod(0o770)
        flush_directory(self.directory.parent)
        lock = self.directory / LOCK
        lock.touch()
        lock.chmod(0o660)
        backup = self.directory / BACKUP
        if backup.exists():
            backup.chmod(0o640)
        # Left by a container that was killed. `is_ready` waits for the next one's.
        (self._sockets / SOCKET).unlink(missing_ok=True)

    async def initialise(self) -> "Running":
        """Begin to create an empty database."""
        return await self._run_script(_INITIALISE)

    async def unpack_backup(self) -> "Running":
        """Begin to replace the data with what is in the backup."""
        return await self._run_script(_UNPACK)

    async def _run_script(self, script: str) -> "Running":
        options = ["--memory=512m", "--pids-limit=100", *self._options()]
        return Running(self, await start(["run", *options, IMAGE.name, "bash", "-euc", script]))

    async def start(self, instance_class: str) -> "Running":
        memory = CLASSES[instance_class] * _MIB
        # As in RDS
        connections = memory // 9_531_392
        options = [
            *self._options(),
            f"--memory={memory}",
            # Memory and swap together, so this allows no swap.
            f"--memory-swap={memory}",
            "--cpus=2",
            # Each connection is a process.
            f"--pids-limit={connections + 100}",
            f"--shm-size={memory // 2}",
        ]
        settings = {
            "listen_addresses": "",
            "unix_socket_directories": _SOCKETS,
            "hba_file": f"{_SETTINGS}/hba.conf",
            "ident_file": f"{_SETTINGS}/ident.conf",
            "max_connections": str(connections),
            "shared_buffers": f"{memory // 4 // _MIB}MB",
            "effective_cache_size": f"{memory // 2 // _MIB}MB",
            # Statements can contain secrets, so failed ones are not logged.
            "log_min_error_statement": "panic",
        }
        arguments = [f"--{name}={value}" for name, value in settings.items()]
        command = ["bash", "-euc", _RUN, "bash", str(memory), *arguments]
        process = await start(["run", *options, IMAGE.name, *command])
        return Running(self, process)

    def _options(self) -> list[str]:
        return [
            "--rm",
            f"--name={self._name}",
            *self._labels,
            "--pull=never",
            "--log-driver=none",
            "--http-proxy=false",
            "--network=none",
            f"--user={_USER}",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--read-only",
            "--read-only-tmpfs=false",
            "--tmpfs=/tmp:rw,nosuid,nodev,mode=1777,size=16m",
            f"--tmpfs={_SETTINGS}:rw,nosuid,nodev,noexec,mode=1777,size=1m",
            # Disconnects the clients, and shuts down cleanly. SIGTERM would wait for them.
            "--stop-signal=SIGINT",
            mount(self.directory, _FILES, writable=True),
            mount(self._sockets, _SOCKETS, writable=True),
        ]

    async def remove(self, *, cleanly: bool = True) -> None:
        """Stop it if it is running."""
        await remove([self._name], within=_STOP_SECONDS if cleanly else 0)

    async def execute(self, statements: str, database: str = ADMIN_DATABASE) -> None:
        """Run SQL as the admin. The statements are its input, so nobody else can see them."""
        psql = ["psql", f"--username={ADMIN}", f"--host={_SOCKETS}", "--no-psqlrc", "--quiet"]
        try:
            await podman(
                *("exec", "--interactive", self._name),
                *(*psql, "--set=ON_ERROR_STOP=1", database),
                data=statements.encode(),
            )
        except PodmanUnavailable as error:
            raise ContainerEnded(str(error)) from error

    async def back_up(self) -> Process:
        """Start copying a running instance. The process writes a tar file with its data."""
        return await start(["exec", self._name, "bash", "-euc", _BACK_UP])

    def is_ready(self) -> bool:
        """Whether PostgreSQL accepts connections. This is how pg_ctl finds out."""
        # Until there is one, the file below may be left from before the container started.
        if not (self._sockets / SOCKET).exists():
            return False
        try:
            lines = (self.directory / DATA / "postmaster.pid").read_text().splitlines()
        except FileNotFoundError:
            return False
        return len(lines) >= 8 and lines[7].strip() == "ready"


class Running:
    """A container with PostgreSQL, or with a script that prepares its files."""

    def __init__(self, container: Container, process: Process) -> None:
        self._container = container
        self._process = process
        self._log = bytearray()
        self._ended = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        async def keep_end(stream: asyncio.StreamReader | None) -> None:
            while stream and (data := await stream.read(65536)):
                self._log += data
                del self._log[:-_MAX_LOG]

        await asyncio.gather(keep_end(self._process.stdout), keep_end(self._process.stderr))
        await self._process.wait()

    async def wait(self, seconds: float | None, *others: "asyncio.Task[object]") -> None:
        """Wait for the first of the others, or for some time. Raise if PostgreSQL ends first."""
        await asyncio.wait(
            [self._ended, *others], timeout=seconds, return_when=asyncio.FIRST_COMPLETED
        )
        if self._ended.done():
            raise self._reason()

    async def has_finished(self, seconds: float) -> bool:
        """Wait for a script to succeed, or for some time. Raise if it fails."""
        await asyncio.wait([self._ended], timeout=seconds)
        if not self._ended.done():
            return False
        if self._process.returncode:
            raise self._reason()
        return True

    def _reason(self) -> Exception:
        """Why it has ended."""
        status = self._process.returncode
        if status == _LIMITS_IGNORED:
            return PodmanUnavailable(
                "Podman ignores the limits on containers. In a systemd service, it needs "
                "Delegate=yes and DelegateSubgroup="
            )
        message = f"it ended with status {status}: {self._log.decode(errors='replace')}"
        # Podman's own problem, such as a missing image
        return PodmanUnavailable(message) if status == 125 else ContainerEnded(message)

    async def stop(self, *, cleanly: bool) -> None:
        # More than once, because Podman may not have created the container yet. SIGTERM cancels
        # `_ended`, which then says nothing about the container.
        while self._process.returncode is None:
            await self._container.remove(cleanly=cleanly)
            with suppress(TimeoutError):
                async with asyncio.timeout(1):
                    await self._process.wait()
        await self._ended


def flush_directory(path: Path) -> None:
    """Make sure that a power cut can't undo what was created or removed in it."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


async def remove_files(directory: Path) -> None:
    """Remove an instance's files, which only a container's users may do."""
    if await run_in_threadpool(_begin_removal, directory):
        await podman("unshare", "rm", "-rf", absolute(directory))
    await run_in_threadpool(_remove_empty, directory)


def _begin_removal(directory: Path) -> bool:
    """Return whether there is anything to remove."""
    if not directory.exists():
        return False
    # First, because this tells a backup that is copying them that they are not complete.
    for name in (BACKUP, LOCK):
        (directory / name).unlink(missing_ok=True)
    return True


def _remove_empty(directory: Path) -> None:
    with suppress(FileNotFoundError):
        directory.rmdir()
