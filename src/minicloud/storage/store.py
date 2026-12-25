"""Metadata in SQLite and object data in files.

An object or part is written to a new file with a random name, flushed to disk, and only then
recorded in the database. It becomes visible, or replaces an older one, when that transaction
commits. A file the database doesn't mention is left over from an interrupted write, and is removed
at startup. Bucket names and keys are only ever stored in the database.

Completing a multipart upload copies nothing: the files of its parts become the object's files.
"""

import base64
import fcntl
import functools
import hashlib
import itertools
import json
import sqlite3
import time
import uuid
import zlib
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from minicloud.database import Database
from minicloud.storage import schema
from minicloud.storage.backup_lock import BackupLock
from minicloud.storage.errors import (
    BucketExists,
    BucketNotEmpty,
    BucketNotFound,
    ObjectNotFound,
    PartNotFound,
    PartsOutOfOrder,
    PartTooSmall,
    UploadNotFound,
)
from minicloud.storage.files import Files, ObjectReader, Upload, encode_crc32
from minicloud.storage.models import (
    Bucket,
    CompletedPart,
    Digests,
    Listing,
    MultipartUpload,
    ObjectInfo,
    ObjectProperties,
    Part,
    PartListing,
    UploadListing,
)
from minicloud.storage.names import check_bucket_name, check_key, check_metadata
from minicloud.storage.snapshot import BACKUP_LOCK, DATABASE, OBJECTS
from minicloud.storage.space import Space, full_disk_refused

# The smallest that any part except the last may be.
_MIN_PART = 5 * 1024 * 1024

_FIND_OBJECT = """
SELECT key, size, etag, crc32, content_type, content_encoding, metadata, modified_at
FROM objects WHERE bucket = ? AND key = ?
"""

_LIST_OBJECTS = """
SELECT key, size, etag, crc32, content_type, content_encoding, metadata, modified_at
FROM objects WHERE bucket = ? AND key >= ? AND key < ? ORDER BY key
"""

# Sorts after every key, because this byte never appears in UTF-8.
_AFTER_EVERY_KEY = b"\xff"


class DataDirectoryInUse(Exception):
    """Another server is running on the same data directory."""


class Storage:
    """Safe to use from several threads. Every method blocks on the disk."""

    def __init__(self, directory: Path, min_free: int = 0) -> None:
        """Uploads that would leave less than `min_free` bytes free on the disk are refused."""
        directory.mkdir(parents=True, exist_ok=True)
        self._lock_file = (directory / "lock").open("wb")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            raise DataDirectoryInUse from None

        try:
            self._database = Database(directory / DATABASE, schema.STEPS)
        except BaseException:
            self._lock_file.close()
            raise
        backup_lock = BackupLock(directory / BACKUP_LOCK)
        backup_lock.create()
        self._space = Space(directory, min_free)
        self._files = Files(directory / OBJECTS, self._space, backup_lock)
        self._remove_leftover_files()

    def close(self) -> None:
        self._database.close()
        self._lock_file.close()

    def check(self) -> None:
        """Raise an exception unless this component can work."""
        self._database.check()

    # Buckets

    def create_bucket(self, name: str) -> None:
        check_bucket_name(name)
        with self._database.transaction() as database:
            try:
                database.execute("INSERT INTO buckets VALUES (?, ?)", (name, _now()))
            except sqlite3.IntegrityError:
                raise BucketExists(name) from None

    def list_buckets(self) -> list[Bucket]:
        with self._database.transaction() as database:
            rows = database.execute("SELECT name, created_at FROM buckets ORDER BY name").fetchall()
        return [Bucket(name, _to_datetime(created_at)) for name, created_at in rows]

    def check_bucket(self, name: str) -> None:
        """Raise BucketNotFound unless the bucket exists."""
        with self._database.transaction() as database:
            _require_bucket(database, name)

    def delete_bucket(self, name: str) -> None:
        with self._database.transaction() as database:
            _require_bucket(database, name)
            if database.execute("SELECT 1 FROM objects WHERE bucket = ?", (name,)).fetchone():
                raise BucketNotEmpty(name)
            # An unfinished upload is not an object, so it doesn't keep the bucket.
            files = database.execute(
                "SELECT file FROM parts JOIN uploads ON upload = id WHERE bucket = ?", (name,)
            ).fetchall()
            database.execute("DELETE FROM uploads WHERE bucket = ?", (name,))
            database.execute("DELETE FROM buckets WHERE name = ?", (name,))
        self._files.remove(file for (file,) in files)

    # Objects

    def create_upload(
        self, bucket: str, key: str, properties: ObjectProperties, size: int = 0
    ) -> Upload:
        """Start writing an object. It doesn't exist until the upload is committed.

        Space is kept for `size` bytes.
        """
        check_key(key)
        check_metadata(properties.metadata)
        self.check_bucket(bucket)
        return self._files.create(
            functools.partial(self._record_object, bucket, key, properties), size
        )

    def open_object(self, bucket: str, key: str) -> tuple[ObjectInfo, ObjectReader]:
        """Return an object's details and a reader, which the caller must close.

        It keeps working if the object is replaced or deleted in the meantime.
        """
        with self._database.transaction() as database:
            info = _to_info(_find_object(database, bucket, key))
            return info, self._files.open(_object_files(database, bucket, key))

    def get_object_info(self, bucket: str, key: str) -> ObjectInfo:
        with self._database.transaction() as database:
            return _to_info(_find_object(database, bucket, key))

    def list_objects(
        self, bucket: str, *, prefix: str = "", delimiter: str = "", after: str = "", limit: int
    ) -> Listing:
        """List up to `limit` objects and common prefixes that sort later than `after`.

        With a delimiter, all the keys that have the same text between the prefix and the next
        delimiter are represented by one common prefix.
        """
        entries: list[ObjectInfo | str] = []
        start, stop = _key_range(prefix.encode(), delimiter.encode(), after.encode())
        with self._database.transaction() as database:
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
        with self._database.transaction() as database:
            _require_bucket(database, bucket)
            for key in keys:
                files += _remove_object(database, bucket, key)
        self._files.remove(files)

    # Multipart uploads

    def start_upload(self, bucket: str, key: str, properties: ObjectProperties) -> MultipartUpload:
        """Start a multipart upload. With `keep_crc32`, the object gets a composite CRC32."""
        check_key(key)
        check_metadata(properties.metadata)
        # Uploads of the same key are listed by age, and continued from an ID that may no longer
        # exist, so IDs must sort by age. The random part makes them impossible to guess.
        upload_id = f"{time.time_ns():016x}{uuid.uuid4().hex}"
        started_at = _now()
        with full_disk_refused(), self._database.transaction() as database:
            _require_bucket(database, bucket)
            # This writes next to nothing, but its parts would be refused.
            self._space.reserve(0)
            database.execute(
                "INSERT INTO uploads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    upload_id,
                    bucket,
                    key.encode(),
                    properties.content_type,
                    properties.content_encoding,
                    json.dumps(dict(properties.metadata)),
                    int(properties.keep_crc32),
                    started_at,
                ),
            )
        return MultipartUpload(key, upload_id, properties.keep_crc32, _to_datetime(started_at))

    def create_part(
        self, bucket: str, key: str, upload_id: str, number: int, size: int = 0
    ) -> Upload:
        """Start writing a part. When committed, it replaces any part with the same number.

        Space is kept for `size` bytes.
        """
        with self._database.transaction() as database:
            _find_upload(database, bucket, key, upload_id)
        return self._files.create(
            functools.partial(self._record_part, bucket, key, upload_id, number), size
        )

    def list_parts(
        self, bucket: str, key: str, upload_id: str, *, after: int = 0, limit: int
    ) -> PartListing:
        """List up to `limit` parts with numbers greater than `after`."""
        with self._database.transaction() as database:
            upload = _find_upload(database, bucket, key, upload_id)
            rows = database.execute(
                "SELECT number, size, md5, crc32, modified_at FROM parts "
                "WHERE upload = ? AND number > ? ORDER BY number LIMIT ?",
                (upload_id, after, limit + 1),
            ).fetchall()
        parts = [
            Part(number, size, md5, crc32, _to_datetime(modified_at))
            for number, size, md5, crc32, modified_at in rows[:limit]
        ]
        return PartListing(upload, parts, truncated=0 < limit < len(rows))

    def list_uploads(
        self,
        bucket: str,
        *,
        prefix: str = "",
        after: tuple[str, str | None] = ("", None),
        limit: int,
    ) -> UploadListing:
        """List up to `limit` unfinished uploads, sorted by key and then by age.

        `after` is a key, and either the ID of the upload of that key to continue from, which need
        not exist any more, or None to skip all uploads of that key.
        """
        key, upload_id = after
        start, stop = _key_range(prefix.encode(), b"", key.encode() if upload_id is None else b"")
        with self._database.transaction() as database:
            _require_bucket(database, bucket)
            rows = database.execute(
                "SELECT key, id, keep_crc32, started_at FROM uploads "
                "WHERE bucket = ? AND key >= ? AND key < ? AND (key, id) > (?, ?) "
                "ORDER BY key, id LIMIT ?",
                (bucket, start, stop, key.encode(), upload_id or "", limit + 1),
            ).fetchall()
        return UploadListing([_to_upload(row) for row in rows[:limit]], 0 < limit < len(rows))

    def abort_upload(self, bucket: str, key: str, upload_id: str) -> None:
        with self._database.transaction() as database:
            _find_upload(database, bucket, key, upload_id)
            files = _remove_upload(database, upload_id)
        self._files.remove(files)

    def complete_upload(
        self, bucket: str, key: str, upload_id: str, parts: Sequence[CompletedPart]
    ) -> ObjectInfo:
        """Make an object of the given parts, and discard any others. If this fails, do nothing."""
        with self._database.transaction() as database:
            upload = _find_upload(database, bucket, key, upload_id)
            stored = {
                number: (file, size, md5, crc32)
                for number, file, size, md5, crc32 in database.execute(
                    "SELECT number, file, size, md5, crc32 FROM parts WHERE upload = ?",
                    (upload_id,),
                )
            }
            chosen = _choose_parts(stored, parts)
            unwanted = {file for file, *_ in stored.values()} - {file for file, *_ in chosen}
            [properties] = database.execute(
                "SELECT content_type, content_encoding, metadata FROM uploads WHERE id = ?",
                (upload_id,),
            )
            _remove_upload(database, upload_id)
            etag = hashlib.md5(
                b"".join(bytes.fromhex(md5) for _, _, md5, _ in chosen), usedforsecurity=False
            )
            crc32 = zlib.crc32(b"".join(base64.b64decode(crc32) for *_, crc32 in chosen))
            row = (
                key.encode(),
                sum(size for _, size, _, _ in chosen),
                f"{etag.hexdigest()}-{len(chosen)}",
                f"{encode_crc32(crc32)}-{len(chosen)}" if upload.keep_crc32 else None,
                *properties,
                _now(),
            )
            unwanted |= set(
                _replace_object(database, bucket, row, [(file, size) for file, size, *_ in chosen])
            )
        self._files.remove(unwanted)
        return _to_info(row)

    # Internals

    def _record_object(
        self,
        bucket: str,
        key: str,
        properties: ObjectProperties,
        file: str,
        size: int,
        digests: Digests,
    ) -> None:
        """Make a finished upload visible, replacing any object with the same key."""
        row = (
            key.encode(),
            size,
            digests.md5,
            digests.crc32 if properties.keep_crc32 else None,
            properties.content_type,
            properties.content_encoding,
            json.dumps(dict(properties.metadata)),
            _now(),
        )
        with self._database.transaction() as database:
            # The bucket may have been deleted during the upload.
            _require_bucket(database, bucket)
            replaced = _replace_object(database, bucket, row, [(file, size)])
        self._files.remove(replaced)

    def _record_part(
        self,
        bucket: str,
        key: str,
        upload_id: str,
        number: int,
        file: str,
        size: int,
        digests: Digests,
    ) -> None:
        with self._database.transaction() as database:
            # The multipart upload may have been completed or aborted in the meantime.
            _find_upload(database, bucket, key, upload_id)
            replaced = database.execute(
                "DELETE FROM parts WHERE upload = ? AND number = ? RETURNING file",
                (upload_id, number),
            ).fetchall()
            database.execute(
                "INSERT INTO parts VALUES (?, ?, ?, ?, ?, ?, ?)",
                (upload_id, number, file, size, digests.md5, digests.crc32, _now()),
            )
        self._files.remove(old_file for (old_file,) in replaced)

    def _remove_leftover_files(self) -> None:
        with self._database.transaction() as database:
            rows = database.execute(
                "SELECT file FROM object_files UNION ALL SELECT file FROM parts"
            ).fetchall()
        self._files.remove_all_except({file for (file,) in rows})


def _find_object(database: sqlite3.Connection, bucket: str, key: str) -> tuple[Any, ...]:
    """Return what _to_info needs."""
    row: tuple[Any, ...] | None = database.execute(_FIND_OBJECT, (bucket, key.encode())).fetchone()
    if row is None:
        _require_bucket(database, bucket)
        raise ObjectNotFound(key)
    return row


def _object_files(database: sqlite3.Connection, bucket: str, key: str) -> list[tuple[str, int]]:
    """The names and sizes of the files that make up an object, in order."""
    return database.execute(
        "SELECT file, size FROM object_files WHERE bucket = ? AND key = ? ORDER BY position",
        (bucket, key.encode()),
    ).fetchall()


def _remove_object(database: sqlite3.Connection, bucket: str, key: str) -> list[str]:
    """Remove an object, if it exists, and return the names of its files."""
    files = _object_files(database, bucket, key)
    database.execute("DELETE FROM objects WHERE bucket = ? AND key = ?", (bucket, key.encode()))
    return [file for file, _ in files]


def _replace_object(
    database: sqlite3.Connection, bucket: str, row: tuple[Any, ...], files: list[tuple[str, int]]
) -> list[str]:
    """Store an object, described as for _to_info. Return the files of the one it replaces."""
    replaced = _remove_object(database, bucket, row[0].decode())
    database.execute("INSERT INTO objects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (bucket, *row))
    database.executemany(
        "INSERT INTO object_files VALUES (?, ?, ?, ?, ?)",
        [(bucket, row[0], position, file, size) for position, (file, size) in enumerate(files)],
    )
    return replaced


def _find_upload(
    database: sqlite3.Connection, bucket: str, key: str, upload_id: str
) -> MultipartUpload:
    row = database.execute(
        "SELECT key, id, keep_crc32, started_at FROM uploads "
        "WHERE id = ? AND bucket = ? AND key = ?",
        (upload_id, bucket, key.encode()),
    ).fetchone()
    if row is None:
        _require_bucket(database, bucket)
        raise UploadNotFound(upload_id)
    return _to_upload(row)


def _remove_upload(database: sqlite3.Connection, upload_id: str) -> list[str]:
    """Remove a multipart upload and its parts, and return the names of their files."""
    files = database.execute("SELECT file FROM parts WHERE upload = ?", (upload_id,)).fetchall()
    database.execute("DELETE FROM uploads WHERE id = ?", (upload_id,))
    return [file for (file,) in files]


def _choose_parts(
    stored: dict[int, tuple[str, int, str, str]], parts: Sequence[CompletedPart]
) -> list[tuple[str, int, str, str]]:
    """Return the file, size, MD5 and CRC32 of the parts that the client listed."""
    if any(later.number <= earlier.number for earlier, later in itertools.pairwise(parts)):
        raise PartsOutOfOrder
    chosen = []
    for part in parts:
        found = stored.get(part.number)
        if found is None or part.md5 != found[2] or part.crc32 not in (None, found[3]):
            raise PartNotFound(part.number)
        chosen.append(found)
    if any(size < _MIN_PART for _, size, _, _ in chosen[:-1]):
        raise PartTooSmall
    return chosen


def _to_upload(row: tuple[Any, ...]) -> MultipartUpload:
    key, upload_id, keep_crc32, started_at = row
    return MultipartUpload(key.decode(), upload_id, bool(keep_crc32), _to_datetime(started_at))


def _to_info(row: tuple[Any, ...]) -> ObjectInfo:
    key, size, etag, crc32, content_type, content_encoding, metadata, modified_at = row
    return ObjectInfo(
        key.decode(),
        size,
        etag,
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
