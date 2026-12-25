"""Metadata in SQLite and object data in files.

An upload is written to a new file with a random name, flushed to disk, and only then recorded in
the database. The object becomes visible, or replaces an older one, when that transaction commits.
A file the database doesn't mention is left over from an interrupted write, and is removed at
startup. Bucket names and keys are only ever stored in the database.
"""

import base64
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import threading
import uuid
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, Self

from minicloud.storage.errors import BucketExists, BucketNotEmpty, BucketNotFound, ObjectNotFound
from minicloud.storage.models import Bucket, Digests, Listing, ObjectInfo, ObjectProperties
from minicloud.storage.names import check_bucket_name, check_key, check_metadata

_log = logging.getLogger("minicloud.storage")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS buckets (
    name TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL
) STRICT;

-- Keys are stored as UTF-8 bytes, because S3 sorts them that way.
CREATE TABLE IF NOT EXISTS objects (
    bucket TEXT NOT NULL REFERENCES buckets (name),
    key BLOB NOT NULL,
    file TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    md5 TEXT NOT NULL,
    crc32 TEXT,
    content_type TEXT NOT NULL,
    content_encoding TEXT,
    metadata TEXT NOT NULL,
    modified_at INTEGER NOT NULL,
    PRIMARY KEY (bucket, key)
) STRICT;
"""

_FIND_OBJECT = """
SELECT file, key, size, md5, crc32, content_type, content_encoding, metadata, modified_at
FROM objects WHERE bucket = ? AND key = ?
"""

_LIST_OBJECTS = """
SELECT key, size, md5, crc32, content_type, content_encoding, metadata, modified_at
FROM objects WHERE bucket = ? AND key >= ? AND key < ? ORDER BY key
"""

# Sorts after every key, because this byte never appears in UTF-8.
_AFTER_EVERY_KEY = b"\xff"


class DataDirectoryInUse(Exception):
    """Another server is running on the same data directory."""


class Storage:
    """Safe to use from several threads. Every method blocks on the disk."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._files = directory / "objects"
        self._files.mkdir(exist_ok=True)

        self._lock_file = (directory / "lock").open("wb")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            raise DataDirectoryInUse from None

        self._lock = threading.Lock()
        self._database = sqlite3.connect(
            directory / "metadata.sqlite3", isolation_level=None, check_same_thread=False
        )
        self._database.execute("PRAGMA journal_mode = WAL")
        # Flush every transaction to disk before reporting success.
        self._database.execute("PRAGMA synchronous = FULL")
        self._database.execute("PRAGMA foreign_keys = ON")
        self._database.executescript(_SCHEMA)
        self._remove_leftover_files()

    def close(self) -> None:
        with self._lock:
            self._database.close()
        self._lock_file.close()

    # Buckets

    def create_bucket(self, name: str) -> None:
        check_bucket_name(name)
        with self._transaction() as database:
            try:
                database.execute("INSERT INTO buckets VALUES (?, ?)", (name, _now()))
            except sqlite3.IntegrityError:
                raise BucketExists(name) from None

    def list_buckets(self) -> list[Bucket]:
        with self._transaction() as database:
            rows = database.execute("SELECT name, created_at FROM buckets ORDER BY name").fetchall()
        return [Bucket(name, _to_datetime(created_at)) for name, created_at in rows]

    def check_bucket(self, name: str) -> None:
        """Raise BucketNotFound unless the bucket exists."""
        with self._transaction() as database:
            _require_bucket(database, name)

    def delete_bucket(self, name: str) -> None:
        with self._transaction() as database:
            _require_bucket(database, name)
            if database.execute("SELECT 1 FROM objects WHERE bucket = ?", (name,)).fetchone():
                raise BucketNotEmpty(name)
            database.execute("DELETE FROM buckets WHERE name = ?", (name,))

    # Objects

    def create_upload(self, bucket: str, key: str, properties: ObjectProperties) -> "Upload":
        """Start writing an object. It doesn't exist until the upload is committed."""
        check_key(key)
        check_metadata(properties.metadata)
        self.check_bucket(bucket)
        return Upload(self, self._files / uuid.uuid4().hex, bucket, key, properties)

    def open_object(self, bucket: str, key: str) -> tuple[ObjectInfo, BinaryIO]:
        """Return an object's details and an open file, which the caller must close.

        The file stays readable if the object is replaced or deleted in the meantime.
        """
        with self._transaction() as database:
            row = _find_object(database, bucket, key)
            return _to_info(row[1:]), (self._files / row[0]).open("rb")

    def get_object_info(self, bucket: str, key: str) -> ObjectInfo:
        with self._transaction() as database:
            return _to_info(_find_object(database, bucket, key)[1:])

    def list_objects(
        self, bucket: str, *, prefix: str = "", delimiter: str = "", after: str = "", limit: int
    ) -> Listing:
        """List up to `limit` objects and common prefixes that sort later than `after`.

        With a delimiter, all the keys that have the same text between the prefix and the next
        delimiter are represented by one common prefix.
        """
        entries: list[ObjectInfo | str] = []
        start, stop = _key_range(prefix.encode(), delimiter.encode(), after.encode())
        with self._transaction() as database:
            _require_bucket(database, bucket)
            while limit > 0 and start < stop:
                # Each pass ends at a common prefix, so that the keys inside it are skipped
                # and not read.
                for row in database.execute(_LIST_OBJECTS, (bucket, start, stop)):
                    if len(entries) == limit:
                        return Listing(entries, truncated=True)
                    group = _common_prefix(row[0], prefix.encode(), delimiter.encode())
                    if group is not None:
                        entries.append(group.decode())
                        start = _after_all_starting_with(group)
                        break
                    entries.append(_to_info(row))
                else:
                    break
        return Listing(entries, truncated=False)

    def delete_objects(self, bucket: str, keys: Iterable[str]) -> None:
        """Delete all the keys or, if this fails, none. Missing keys are not an error."""
        files = []
        with self._transaction() as database:
            _require_bucket(database, bucket)
            for key in keys:
                files += database.execute(
                    "DELETE FROM objects WHERE bucket = ? AND key = ? RETURNING file",
                    (bucket, key.encode()),
                ).fetchall()
        for (name,) in files:
            _remove_file(self._files / name)

    # Internals

    def _record_object(self, upload: "Upload", size: int, digests: Digests) -> None:
        """Make a finished upload visible, replacing any object with the same key."""
        properties = upload.properties
        where = (upload.bucket, upload.key.encode())
        with self._transaction() as database:
            # The bucket may have been deleted during the upload.
            _require_bucket(database, upload.bucket)
            replaced = database.execute(
                "SELECT file FROM objects WHERE bucket = ? AND key = ?", where
            ).fetchone()
            database.execute(
                "INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    *where,
                    upload.path.name,
                    size,
                    digests.md5,
                    digests.crc32 if properties.keep_crc32 else None,
                    properties.content_type,
                    properties.content_encoding,
                    json.dumps(dict(properties.metadata)),
                    _now(),
                ),
            )
        if replaced:
            _remove_file(self._files / replaced[0])

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._database.execute("BEGIN IMMEDIATE")
            try:
                yield self._database
                self._database.execute("COMMIT")
            except BaseException:
                # SQLite ends the transaction itself after some errors, such as a full disk.
                if self._database.in_transaction:
                    self._database.execute("ROLLBACK")
                raise

    def _remove_leftover_files(self) -> None:
        known = {name for (name,) in self._database.execute("SELECT file FROM objects")}
        for path in self._files.iterdir():
            if path.name not in known:
                _remove_file(path)


class Upload:
    """An object being written. Leaving the `with` block without committing discards it.

    If a request is cancelled, the block may be left while another thread is still in commit().
    """

    def __init__(
        self, storage: Storage, path: Path, bucket: str, key: str, properties: ObjectProperties
    ) -> None:
        self.path = path
        self.bucket = bucket
        self.key = key
        self.properties = properties
        self._storage = storage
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
            if self._committed:
                return
            # Closing writes out any buffered data, which fails if the disk is full.
            with suppress(OSError):
                self._file.close()
            _remove_file(self.path)

    def write(self, data: bytes | bytearray) -> None:
        self._file.write(data)
        self._size += len(data)
        self._md5.update(data)
        self._sha256.update(data)
        self._crc32 = zlib.crc32(data, self._crc32)

    def digests(self) -> Digests:
        """Checksums of everything written so far."""
        return Digests(
            md5=self._md5.hexdigest(),
            sha256=self._sha256.hexdigest(),
            crc32=base64.b64encode(self._crc32.to_bytes(4, "big")).decode(),
        )

    def commit(self) -> None:
        """Make the object visible, once it is safely on disk."""
        with self._finishing:
            # This fails if the upload has already been discarded, because the file is closed.
            self._file.flush()
            os.fsync(self._file.fileno())
            self._file.close()
            _flush_directory(self.path.parent)
            self._storage._record_object(self, self._size, self.digests())
            self._committed = True


def _remove_file(path: Path) -> None:
    """Remove a file that no object uses. If that fails, the next start tries again."""
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        _log.warning(json.dumps({"warning": "could not remove a file", "error": str(error)}))


def _flush_directory(path: Path) -> None:
    """Make sure that new files in a directory are still there after a power cut."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _find_object(database: sqlite3.Connection, bucket: str, key: str) -> tuple[Any, ...]:
    """Return the object's file name, followed by what _to_info needs."""
    row: tuple[Any, ...] | None = database.execute(_FIND_OBJECT, (bucket, key.encode())).fetchone()
    if row is None:
        _require_bucket(database, bucket)
        raise ObjectNotFound(key)
    return row


def _to_info(row: tuple[Any, ...]) -> ObjectInfo:
    key, size, md5, crc32, content_type, content_encoding, metadata, modified_at = row
    return ObjectInfo(
        key.decode(),
        size,
        md5,
        crc32,
        content_type,
        content_encoding,
        json.loads(metadata),
        _to_datetime(modified_at),
    )


def _key_range(prefix: bytes, delimiter: bytes, after: bytes) -> tuple[bytes, bytes]:
    """The first key to consider when listing, and the first one that is out of range."""
    start = prefix
    if after:
        # A zero byte makes the smallest key that is greater than `after`.
        start = max(start, after + b"\0")
        # If `after` is in a group, that group's common prefix sorts before it, or is equal to it,
        # so the whole group has been dealt with.
        group = _common_prefix(after, prefix, delimiter)
        if group is not None:
            start = _after_all_starting_with(group)
    return start, _after_all_starting_with(prefix)


def _common_prefix(key: bytes, prefix: bytes, delimiter: bytes) -> bytes | None:
    if not delimiter or not key.startswith(prefix):
        return None
    position = key.find(delimiter, len(prefix))
    return None if position < 0 else key[: position + len(delimiter)]


def _after_all_starting_with(prefix: bytes) -> bytes:
    """The smallest value that sorts after every key with this prefix."""
    if not prefix:
        return _AFTER_EVERY_KEY
    # UTF-8 never contains the byte 0xff, so the last byte can always be increased.
    return prefix[:-1] + bytes([prefix[-1] + 1])


def _require_bucket(database: sqlite3.Connection, name: str) -> None:
    if not database.execute("SELECT 1 FROM buckets WHERE name = ?", (name,)).fetchone():
        raise BucketNotFound(name)


def _now() -> int:
    """Whole seconds, which is all that the Last-Modified header can hold."""
    return int(datetime.now(UTC).timestamp())


def _to_datetime(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)
