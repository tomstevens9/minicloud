"""The files of layers. Their names are random.

A layer arrives in a file in `uploads`, which moves to `layers` when it is complete. What is left in
`uploads` when the server starts belongs to pushes that it interrupted.
"""

import errno
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from minicloud.backup_lock import BackupLock
from minicloud.registry.errors import (
    InvalidDigest,
    NoSpaceForImages,
    UploadInUse,
    WrongPosition,
)
from minicloud.registry.snapshot import BACKUP_LOCK, LAYERS

_log = logging.getLogger("minicloud.registry")


class LayerFiles:
    def __init__(self, directory: Path, min_free: int) -> None:
        self._layers = directory / LAYERS
        self._layers.mkdir(exist_ok=True)
        self._uploads = directory / "uploads"
        if self._uploads.exists():
            shutil.rmtree(self._uploads)
        self._uploads.mkdir()
        self._min_free = min_free
        self._backup_lock = BackupLock(directory / BACKUP_LOCK)
        self._backup_lock.create()
        # Protects the names below, of files that a backup may be about to copy.
        self._lock = threading.Lock()
        self._postponed: set[str] = set()

    def open(self, name: str) -> BinaryIO:
        """Its contents can be read to the end, even if it is removed in the meantime."""
        return (self._layers / name).open("rb")

    def check_space(self, size: int = 0) -> None:
        """Refuse to store this much more if too little would be left free."""
        if shutil.disk_usage(self._layers).free - size < self._min_free:
            raise NoSpaceForImages("There is not enough free disk space for this image.")

    def new_upload(self) -> "Upload":
        self.check_space()
        return Upload(self, self._uploads)

    def keep(self, path: Path) -> str:
        """Make an upload a layer. Return its name once it is safely on the disk."""
        path.rename(self._layers / path.name)
        _flush_directory(self._layers)
        return path.name

    def remove(self, names: Iterable[str]) -> None:
        """Remove files that the database no longer mentions, or later if a backup is running.

        Never raises. What can't be removed is removed when the server next starts.
        """
        with self._lock:
            self._postponed |= set(names)
            if not self._postponed:
                return
            try:
                with self._backup_lock.for_removal(wait=False):
                    for name in self._postponed:
                        (self._layers / name).unlink(missing_ok=True)
            except BlockingIOError:
                return
            except OSError as error:
                warn("could not remove a layer", error)
                return
            self._postponed.clear()

    def remove_all_except(self, known: set[str]) -> None:
        self.remove({path.name for path in self._layers.iterdir()} - known)


class Upload:
    """A layer that is arriving, in one or more requests.

    A request that gets nowhere leaves what had arrived until then, so that it can be continued.
    """

    def __init__(self, files: LayerFiles, directory: Path) -> None:
        self.id = str(uuid.uuid4())
        """What the requests that continue it call it."""
        self._files = files
        # The ID isn't used for the file, because clients choose what they ask for.
        self._path = directory / uuid.uuid4().hex
        self._path.touch()
        self._sha256 = hashlib.sha256()
        self.size = 0
        # Held by the request that is using it.
        self._lock = threading.Lock()
        self._used_at = time.monotonic()

    @contextmanager
    def in_use(self) -> Iterator[None]:
        if not self._lock.acquire(blocking=False):
            raise UploadInUse("Another request is still sending a part of this layer.")
        try:
            yield
        finally:
            self._used_at = time.monotonic()
            self._lock.release()

    def idle_for(self) -> float:
        """How many seconds ago it was last used."""
        return 0 if self._lock.locked() else time.monotonic() - self._used_at

    def check_start(self, start: int) -> None:
        """Refuse a part that doesn't start where the last one ended."""
        if start != self.size:
            raise WrongPosition(self.size)

    def write(self, data: bytes | bytearray) -> None:
        self._files.check_space(len(data))
        with full_disk_refused(), self._path.open("r+b") as file:
            # Not the end of the file, because an attempt that failed may have written a part.
            file.truncate(self.size)
            file.seek(self.size)
            file.write(data)
        self._sha256.update(data)
        self.size += len(data)

    def finish(self, digest: str) -> str:
        """Return the name of the layer's file once it is safely on the disk."""
        if digest != f"sha256:{self._sha256.hexdigest()}":
            raise InvalidDigest("The layer that arrived does not have this digest.")
        with full_disk_refused():
            with self._path.open("rb") as file:
                os.fsync(file.fileno())
            return self._files.keep(self._path)

    def discard(self) -> None:
        try:
            self._path.unlink(missing_ok=True)
        except OSError as error:
            warn("could not remove an upload", error)


@contextmanager
def full_disk_refused() -> Iterator[None]:
    """Another program can fill the disk. That is reported in the same way."""
    try:
        yield
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise NoSpaceForImages("The disk is full.") from error
        raise
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode == sqlite3.SQLITE_FULL:
            raise NoSpaceForImages("The disk is full.") from error
        raise


def _flush_directory(path: Path) -> None:
    """Make sure that new files in a directory are still there after a power cut."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def warn(warning: str, error: Exception) -> None:
    _log.warning(json.dumps({"warning": warning, "error": str(error)}))
