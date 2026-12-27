"""What a backup contains of this component, whether or not a server is running."""

import fcntl
import io
import shutil
import tarfile
import time
from collections.abc import Buffer, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from minicloud.database import copy_database
from minicloud.databases.backups import ask_for_copy
from minicloud.databases.container import BACKUP, DATA, LOCK
from minicloud.databases.store import DATABASE, Goal, Record, Store, keep_only

# How long to wait for an instance that is starting or stopping.
_PATIENCE = 300
_CHUNK = 1024 * 1024


@contextmanager
def snapshot(
    directory: Path, scratch: Path, min_free: int
) -> Iterator[dict[str, tuple[Path, int]]]:
    """Files that belong together, by their name in the directory, with their sizes.

    They stay as they are until the block ends. `scratch` is an empty directory to work in, and
    has a copy of every instance afterwards. At least `min_free` bytes are left on its disk.
    Raises FileNotFoundError if there is no data.
    """
    copy = scratch / DATABASE
    copy_database(directory / DATABASE, copy)
    store = Store(scratch)
    try:
        # One that isn't ready yet has nothing in it.
        wanted = [record for record in store.all() if record.ready and record.goal != Goal.DELETED]
    finally:
        store.close()
    files = {}
    for record in wanted:
        target = scratch / f"{record.directory}.tar"
        if _copy_instance(directory, record, target, min_free):
            files[f"{record.directory}/{BACKUP}"] = (target, target.stat().st_size)
    keep_only(copy, lambda record: f"{record.directory}/{BACKUP}" in files)
    yield {DATABASE: (copy, copy.stat().st_size), **files}


def _copy_instance(directory: Path, record: Record, target: Path, min_free: int) -> bool:
    """Return whether the instance still exists."""
    source = directory / record.directory
    deadline = time.monotonic() + _PATIENCE
    while time.monotonic() < deadline:
        try:
            if (source / BACKUP).exists():
                # No server has been started since it was restored, so there may be no lock yet.
                (source / LOCK).touch()
            lock = (source / LOCK).open("rb")
        except FileNotFoundError:
            return False
        with lock, target.open("wb") as file:
            output = _Output(file, target, min_free)
            try:
                # Whoever has this lock is using the files, which is PostgreSQL if it is running.
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if _ask_server(directory, record, output):
                    return True
            else:
                try:
                    _copy_files(source, output)
                except FileNotFoundError:
                    if (source / LOCK).exists():
                        raise
                # It is the first thing to go when an instance is deleted.
                return (source / LOCK).exists()
        time.sleep(0.5)
    raise TimeoutError(
        f"the database {record.name} can't be copied. Either it was neither stopped nor available "
        "the whole time, or the server's log says what went wrong"
    )


def _ask_server(directory: Path, record: Record, output: "_Output") -> bool:
    try:
        return ask_for_copy(directory, record.directory, output.write)
    except (ConnectionError, FileNotFoundError):
        # The server is just starting or stopping.
        return False


class _Output(io.RawIOBase):
    """A file that stops growing before the disk is full."""

    def __init__(self, file: IO[bytes], path: Path, min_free: int) -> None:
        self._file = file
        self._path = path
        self._min_free = min_free

    def write(self, data: Buffer) -> int:
        size = memoryview(data).nbytes
        if shutil.disk_usage(self._path).free - size < self._min_free:
            raise OSError(
                "there is not enough space for the backup"
                + (f". {self._min_free} bytes must stay free for the server" * bool(self._min_free))
            )
        return self._file.write(data)


def _copy_files(source: Path, output: _Output) -> None:
    """Copy an instance that isn't running, as pg_basebackup would."""
    if (source / BACKUP).exists():
        # It hasn't been started since it was restored.
        with (source / BACKUP).open("rb") as file:
            while data := file.read(_CHUNK):
                output.write(data)
        return

    def choose(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        return None if member.name == "./postmaster.pid" else member

    with tarfile.open(fileobj=output, mode="w|", bufsize=_CHUNK) as tar:
        tar.add(source / DATA, arcname=".", filter=choose)
