"""The code of functions: zip files, and directories that they have been unpacked to.

The zip files are the real copy. What is unpacked is removed whenever the server starts, because it
is not flushed to the disk, and is made again when it is needed. All names are random.

The contents are untrusted. Containers only read them, but the server unpacks them.
"""

import errno
import json
import logging
import os
import shutil
import stat
import struct
import threading
import uuid
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import IO

from minicloud.backup_lock import BackupLock
from minicloud.functions.errors import CodeTooLarge, InvalidSetting, NoSpaceForCode
from minicloud.functions.snapshot import BACKUP_LOCK, CODE

_log = logging.getLogger("minicloud.functions")

_MAX_UNPACKED = 250 * 1024 * 1024
# Not a limit of AWS's, but empty files take up space on the disk too.
_MAX_FILES = 50_000
_CHUNK = 1024 * 1024
# A name is too long, or is used for both a file and a directory.
_BAD_NAME = {errno.ENAMETOOLONG, errno.EEXIST, errno.ENOTDIR, errno.EISDIR}


class CodeFiles:
    def __init__(self, directory: Path, min_free: int) -> None:
        self._zips = directory / CODE
        self._zips.mkdir(exist_ok=True)
        self._unpacked = directory / "unpacked"
        if self._unpacked.exists():
            shutil.rmtree(self._unpacked)
        self._unpacked.mkdir()
        self._min_free = min_free
        self._backup_lock = BackupLock(directory / BACKUP_LOCK)
        self._backup_lock.create()
        self._unpacking = threading.Lock()
        # Protects the two below.
        self._lock = threading.Lock()
        self._users: Counter[str] = Counter()
        self._unwanted: set[str] = set()

    def add(self, contents: bytes) -> str:
        """Check and store a zip file. Return its name once it is safely on the disk."""
        size = _check(contents)
        if shutil.disk_usage(self._zips).free - size - len(contents) < self._min_free:
            raise NoSpaceForCode("There is not enough free disk space for the code.")
        name = uuid.uuid4().hex
        try:
            # First, because this finds any damage.
            with self._unpacking:
                self._unpack(BytesIO(contents), name)
            with (self._zips / name).open("xb") as file:
                file.write(contents)
                file.flush()
                os.fsync(file.fileno())
            _flush_directory(self._zips)
        except BaseException:
            self._delete(name)
            raise
        return name

    def hold(self, name: str) -> None:
        """Keep a file, even if it is removed, until it is let go."""
        with self._lock:
            self._users[name] += 1

    def let_go(self, name: str) -> None:
        with self._lock:
            self._users[name] -= 1
            if self._users[name]:
                return
            del self._users[name]
            if name not in self._unwanted:
                return
            self._unwanted.remove(name)
        self._delete(name)

    def unpacked(self, name: str) -> Path:
        """The directory with the contents of a zip file that is being held."""
        path = self._unpacked / name
        with self._unpacking:
            if not path.exists():
                with (self._zips / name).open("rb") as file:
                    self._unpack(file, name)
        return path

    def remove(self, name: str) -> None:
        """Remove a file that the database no longer mentions."""
        with self._lock:
            if self._users[name]:
                self._unwanted.add(name)
                return
        self._delete(name)

    def remove_all_except(self, known: set[str]) -> None:
        for name in {path.name for path in self._zips.iterdir()} - known:
            self._delete(name)

    def _unpack(self, file: IO[bytes], name: str) -> None:
        """Unpack to a temporary name first, so that a directory is always complete."""
        partial = self._unpacked / f"{name}.partial"
        try:
            with _damage_refused(), zipfile.ZipFile(file) as archive:
                _extract(archive, partial)
            partial.rename(self._unpacked / name)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise

    def _delete(self, name: str) -> None:
        """Never raises. What can't be removed now is removed when the server next starts."""
        shutil.rmtree(self._unpacked / name, ignore_errors=True)
        try:
            self._delete_zip(name, wait=False)
        except BlockingIOError:
            # A backup may be about to copy it. If the server stops first, the next start does this.
            threading.Thread(target=self._delete_after_backup, args=(name,), daemon=True).start()
        except OSError as error:
            _warn(error)

    def _delete_after_backup(self, name: str) -> None:
        try:
            self._delete_zip(name, wait=True)
        except OSError as error:
            _warn(error)

    def _delete_zip(self, name: str, *, wait: bool) -> None:
        with self._backup_lock.for_removal(wait=wait):
            (self._zips / name).unlink(missing_ok=True)


def _warn(error: Exception) -> None:
    _log.warning(json.dumps({"warning": "could not remove code", "error": str(error)}))


@contextmanager
def _damage_refused() -> Iterator[None]:
    try:
        yield
    # RuntimeError is for encryption, and the last two for damage that zipfile doesn't expect, such
    # as names that aren't valid UTF-8.
    except (
        zipfile.BadZipFile,
        zlib.error,
        EOFError,
        RuntimeError,
        ValueError,
        struct.error,
    ) as error:
        raise InvalidSetting(f"The code is not a valid zip file: {error}") from error


def _check(contents: bytes) -> int:
    """Refuse anything that can't be unpacked safely. Return how much space it needs."""
    with _damage_refused(), zipfile.ZipFile(BytesIO(contents)) as archive:
        entries = archive.infolist()
    if len(entries) > _MAX_FILES:
        raise CodeTooLarge(f"The code may have {_MAX_FILES} files.")
    size = sum(entry.file_size for entry in entries)
    if size > _MAX_UNPACKED:
        raise CodeTooLarge(f"The code may have {_MAX_UNPACKED} bytes when it is unpacked.")
    for entry in entries:
        _check_entry(entry)
    return size


def _check_entry(entry: zipfile.ZipInfo) -> None:
    # With the others, Python decompresses a whole block at once, whatever size the entry claims to
    # have. A few hundred bytes could fill the memory.
    if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise InvalidSetting(
            f"The code may be compressed only with the deflate method, unlike {entry.filename!a}."
        )
    kind = stat.S_IFMT(entry.external_attr >> 16)
    if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise InvalidSetting(
            f"The code may contain only files and directories, unlike {entry.filename!a}."
        )
    parts = entry.filename.removesuffix("/").split("/")
    if any(part in ("", ".", "..") or len(part.encode(errors="replace")) > 255 for part in parts):
        raise InvalidSetting(f"The code has a file with the invalid name {entry.filename!a}.")


def _extract(archive: zipfile.ZipFile, directory: Path) -> None:
    """Every name has been checked. Containers run as another user, who must be able to read."""
    directory.mkdir()
    directory.chmod(0o755)
    for entry in archive.infolist():
        path = directory / entry.filename
        try:
            _make_directories(directory, path if entry.is_dir() else path.parent)
            if entry.is_dir():
                continue
            # Not "xb", because the last of several files with the same name counts.
            with archive.open(entry) as source, path.open("wb") as target:
                shutil.copyfileobj(source, target, _CHUNK)
        except (OSError, UnicodeError) as error:
            if isinstance(error, OSError) and error.errno not in _BAD_NAME:
                raise
            raise InvalidSetting(
                f"The code can't have a file with the name {entry.filename!a}."
            ) from error
        path.chmod(0o755 if entry.external_attr >> 16 & 0o111 else 0o644)


def _make_directories(root: Path, path: Path) -> None:
    missing = []
    while path != root and not path.is_dir():
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        directory.mkdir()
        directory.chmod(0o755)


def _flush_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
