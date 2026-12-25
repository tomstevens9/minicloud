"""Keeps some of the disk free, so that deleting and everything but uploading always works."""

import errno
import shutil
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from minicloud.storage.errors import InsufficientStorage


class Space:
    """Free space on the disk, less what the uploads in progress have still to write."""

    def __init__(self, directory: Path, min_free: int) -> None:
        self._directory = directory
        self._min_free = min_free
        self._lock = threading.Lock()
        self._promised = 0

    def reserve(self, size: int) -> "Reservation":
        """Raise InsufficientStorage if writing this much would leave too little free."""
        with self._lock:
            free = shutil.disk_usage(self._directory).free
            if free - self._promised - size < self._min_free:
                raise InsufficientStorage
            self._promised += size
        return Reservation(self, size)

    def give_back(self, size: int) -> None:
        with self._lock:
            self._promised -= size


class Reservation:
    """The part of an upload that has not been written yet."""

    def __init__(self, space: Space, size: int) -> None:
        self._space = space
        self._remaining = size

    def use(self, size: int) -> None:
        """Note that some of it has been written, so the disk's free space already allows for it."""
        used = min(size, self._remaining)
        self._remaining -= used
        self._space.give_back(used)

    def release(self) -> None:
        self.use(self._remaining)


@contextmanager
def full_disk_refused() -> Iterator[None]:
    """Another program can still fill the disk. That is reported in the same way."""
    try:
        yield
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise InsufficientStorage from error
        raise
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode == sqlite3.SQLITE_FULL:
            raise InsufficientStorage from error
        raise
