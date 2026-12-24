"""Metadata in SQLite and object data in files.

An upload is written to a new file with a random name, flushed to disk, and only then recorded in
the database. The object becomes visible, or replaces an older one, when that transaction commits.
A file the database doesn't mention is left over from an interrupted write, and is removed at
startup. Bucket names and keys are only ever stored in the database.
"""

import fcntl
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from minicloud.storage.errors import (
    BucketExists,
    BucketNotEmpty,
    BucketNotFound,
)
from minicloud.storage.models import Bucket
from minicloud.storage.names import check_bucket_name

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

_INFO_COLUMNS = "key, size, md5, crc32, content_type, content_encoding, metadata, modified_at"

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

    # Internals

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
                path.unlink()


def _require_bucket(database: sqlite3.Connection, name: str) -> None:
    if not database.execute("SELECT 1 FROM buckets WHERE name = ?", (name,)).fetchone():
        raise BucketNotFound(name)


def _now() -> int:
    """Whole seconds, which is all that the Last-Modified header can hold."""
    return int(datetime.now(UTC).timestamp())


def _to_datetime(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)
