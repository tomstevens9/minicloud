"""What a backup contains of this component, whether or not a server is running."""

import fcntl
import tarfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from minicloud.database import copy_database
from minicloud.databases import schema
from minicloud.databases.container import BACKUP, DATA, LOCK
from minicloud.databases.store import DATABASE, Goal, Record, Store, keep_only
from minicloud.live_copy import Output, ask_for_copy
from minicloud.verification import Findings, check_archive, checked_database

# How long to wait for an instance that is starting or stopping.
_PATIENCE = 300
_CHUNK = 1024 * 1024
# PostgreSQL doesn't start without them.
_NEEDED_FILES = ("PG_VERSION", "global/pg_control")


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
            output = Output(file, target, min_free)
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


def _ask_server(directory: Path, record: Record, output: Output) -> bool:
    try:
        return ask_for_copy(directory, record.directory, output.write)
    except (ConnectionError, FileNotFoundError):
        # The server is just starting or stopping.
        return False


def _copy_files(source: Path, output: Output) -> None:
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


def verify(directory: Path, findings: Findings) -> None:
    """Check what a backup of this component was restored to.

    This only checks that each instance has an archive with the most important files. Whether
    PostgreSQL can use them shows only when it starts.
    """
    with checked_database(directory / DATABASE, schema.STEPS, findings) as rows:
        instances = rows.execute("SELECT name, directory FROM instances").fetchall()
    for name, instance in instances:
        findings.checked["archives of databases"] += 1
        check_archive(
            directory / instance / BACKUP, f"the database {name}", findings, _NEEDED_FILES
        )
