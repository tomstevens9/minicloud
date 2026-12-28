"""The files that hold the contents of objects and parts. Their names are random."""

import base64
import hashlib
import json
import logging
import os
import threading
import time
import uuid
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Self

from minicloud.backup_lock import BackupLock
from minicloud.storage.models import Digests
from minicloud.storage.space import Reservation, Space, full_disk_refused

_log = logging.getLogger("minicloud.storage")

_CHUNK = 1024 * 1024
_TRY_AGAIN_AFTER = 10


class Files:
    """A directory of files. One that is being read is only removed once it is closed."""

    def __init__(self, directory: Path, space: Space, backup_lock: BackupLock) -> None:
        directory.mkdir(exist_ok=True)
        self._directory = directory
        self._space = space
        self._backup_lock = backup_lock
        # Protects the three below. It is never held while waiting for the disk.
        self._lock = threading.Lock()
        self._readers: Counter[str] = Counter()
        self._unwanted: set[str] = set()
        # Files to remove once a backup has finished. A thread waits for that if there are any.
        self._postponed: set[str] = set()

    def create(self, record: Callable[[str, int, Digests], None], size: int) -> "Upload":
        """Start writing a file of about this size.

        `record` gets its name, real size and checksums when it is complete.
        """
        reservation = self._space.reserve(size)
        try:
            with full_disk_refused():
                return Upload(self._directory / uuid.uuid4().hex, record, reservation)
        except BaseException:
            reservation.release()
            raise

    def open(self, files: Sequence[tuple[str, int]]) -> "ObjectReader":
        """Read files, given by name and size, as if they were one.

        The caller must make sure that they are not removed before this returns.
        """
        names = [name for name, _ in files]
        with self._lock:
            self._readers.update(names)
        return ObjectReader(
            [(self._directory / name, size) for name, size in files], lambda: self._release(names)
        )

    def remove(self, names: Iterable[str]) -> None:
        """Remove files that nothing refers to any more."""
        unwanted = set(names)
        with self._lock:
            in_use = {name for name in unwanted if self._readers[name]}
            self._unwanted |= in_use
        self._remove_unless_backed_up(unwanted - in_use)

    def remove_all_except(self, known: set[str]) -> None:
        self._remove_unless_backed_up({path.name for path in self._directory.iterdir()} - known)

    def _release(self, names: list[str]) -> None:
        with self._lock:
            self._readers.subtract(names)
            finished = {name for name in names if not self._readers[name]}
            for name in finished:
                del self._readers[name]
            unwanted = finished & self._unwanted
            self._unwanted -= unwanted
        self._remove_unless_backed_up(unwanted)

    def _remove_unless_backed_up(self, names: set[str]) -> None:
        """Remove files now or, if a backup may be about to copy them, when it has finished.

        Never raises. The database has already changed, and an upload that seemed to fail here
        would be discarded although it has been recorded.
        """
        if not names:
            return
        try:
            with self._backup_lock.for_removal(wait=False):
                self._remove_files(names)
        except BlockingIOError:
            with self._lock:
                waiting = bool(self._postponed)
                self._postponed |= names
            if not waiting:
                self._start_waiting()
        except OSError as error:
            _warn("could not check for a backup, so files were not removed", error)

    def _start_waiting(self) -> None:
        try:
            threading.Thread(target=self._remove_after_backup, daemon=True).start()
        except RuntimeError as error:
            # There are too many threads, or the server is stopping. The next start removes them.
            with self._lock:
                self._postponed.clear()
            _warn("could not wait for a backup, so files were not removed", error)

    def _remove_after_backup(self) -> None:
        # If the server stops first, the next start removes the files.
        while True:
            try:
                with self._backup_lock.for_removal(wait=True):
                    with self._lock:
                        names, self._postponed = self._postponed, set()
                    self._remove_files(names)
                return
            except OSError as error:
                # Such as too many open files. Nobody else waits while there are postponed files.
                _warn("could not wait for a backup, and will try again", error)
            time.sleep(_TRY_AGAIN_AFTER)

    def _remove_files(self, names: set[str]) -> None:
        for name in names:
            _remove_file(self._directory / name)


class Upload:
    """A file being written. Leaving the `with` block without committing discards it.

    If a request is cancelled, the block may be left while another thread is still in commit().
    """

    def __init__(
        self,
        path: Path,
        record: Callable[[str, int, Digests], None],
        reservation: Reservation,
    ) -> None:
        self._path = path
        self._record = record
        self._reservation = reservation
        self._file = path.open("xb")
        self._size = 0
        self._md5 = hashlib.md5(usedforsecurity=False)
        self._sha256 = hashlib.sha256()
        self._crc32 = 0
        self._committed = False
        # Held while committing or discarding, so that they can't both happen.
        self._finishing = threading.Lock()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        exception_traceback: TracebackType | None,
    ) -> None:
        with self._finishing:
            self._reservation.release()
            if self._committed:
                return
            # Closing writes out any buffered data, which fails if the disk is full.
            with suppress(OSError):
                self._file.close()
            _remove_file(self._path)

    def write(self, data: bytes | bytearray) -> None:
        with full_disk_refused():
            self._file.write(data)
        self._reservation.use(len(data))
        self._size += len(data)
        self._md5.update(data)
        self._sha256.update(data)
        self._crc32 = zlib.crc32(data, self._crc32)

    def digests(self) -> Digests:
        """Checksums of everything written so far."""
        return Digests(
            md5=self._md5.hexdigest(),
            sha256=self._sha256.hexdigest(),
            crc32=encode_crc32(self._crc32),
        )

    def commit(self) -> None:
        """Record the file, once it is safely on disk."""
        with self._finishing, full_disk_refused():
            # This fails if the upload has already been discarded, because the file is closed.
            self._file.flush()
            os.fsync(self._file.fileno())
            self._file.close()
            _flush_directory(self._path.parent)
            self._record(self._path.name, self._size, self.digests())
            self._committed = True


class ObjectReader:
    """Reads several files as if they were one, with only one of them open at a time."""

    def __init__(self, files: list[tuple[Path, int]], release: Callable[[], None]) -> None:
        self._files = files
        self._release: Callable[[], None] | None = release
        self._file: BinaryIO | None = None
        self._next = 0
        # What is left of the open file.
        self._remaining = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def seek(self, position: int) -> None:
        """Move to a position, counted from the start."""
        self._next = 0
        # Skip the files before it without opening them, because there can be thousands.
        while self._next < len(self._files) - 1 and position >= self._files[self._next][1]:
            position -= self._files[self._next][1]
            self._next += 1
        self._open_next()
        if self._file is not None:
            self._file.seek(position)
            self._remaining = max(0, self._remaining - position)

    def read(self, size: int = -1) -> bytes:
        """Return up to `size` bytes, and none only at the end. By default, return everything."""
        if size < 0:
            return b"".join(iter(lambda: self.read(_CHUNK), b""))
        while not self._remaining and self._next < len(self._files):
            self._open_next()
        wanted = min(size, self._remaining)
        if self._file is None or not wanted:
            return b""
        data = self._file.read(wanted)
        if not data:
            raise OSError("An object's file is shorter than its recorded size.")
        self._remaining -= len(data)
        return data

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        if self._release is not None:
            release, self._release = self._release, None
            release()

    def _open_next(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        path, self._remaining = self._files[self._next]
        self._file = path.open("rb")
        self._next += 1


def encode_crc32(value: int) -> str:
    return base64.b64encode(value.to_bytes(4, "big")).decode()


def _remove_file(path: Path) -> None:
    """Remove a file that nothing uses. If that fails, the next start tries again."""
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        _warn("could not remove a file", error)


def _warn(warning: str, error: Exception) -> None:
    _log.warning(json.dumps({"warning": warning, "error": str(error)}))


def _flush_directory(path: Path) -> None:
    """Make sure that new files in a directory are still there after a power cut."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
