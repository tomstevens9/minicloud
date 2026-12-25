"""Stops files from being removed while a backup, which is another process, copies them.

For any component that keeps files. Each has a lock of its own.

A backup holds the lock from before it reads the database until it has copied the last file. The
server holds it, shared, while it removes files. If it can't have it, the files wait.
"""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class BackupLock:
    def __init__(self, path: Path) -> None:
        self._path = path

    def create(self) -> None:
        """Only the server does this, so a file that is missing means that no server uses it."""
        self._path.touch()

    @contextmanager
    def for_backup(self) -> Iterator[None]:
        """Wait for files that are being removed, and for any other backup."""
        with self._path.open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            yield

    @contextmanager
    def for_removal(self, *, wait: bool) -> Iterator[None]:
        """Raise BlockingIOError if a backup is running, unless told to wait for it."""
        with self._path.open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_SH | (0 if wait else fcntl.LOCK_NB))
            yield
