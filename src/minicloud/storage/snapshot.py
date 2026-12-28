"""What a backup contains of this component, whether or not a server is running."""

import base64
import hashlib
import zlib
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path

from minicloud.backup_lock import BackupLock
from minicloud.database import Database, copy_database
from minicloud.storage import schema
from minicloud.verification import FileDigest, Findings, checked_database

DATABASE = "metadata.sqlite3"
OBJECTS = "objects"
BACKUP_LOCK = "backup-lock"


@contextmanager
def snapshot(directory: Path, scratch: Path) -> Iterator[dict[str, tuple[Path, int]]]:
    """Files that belong together, by their name in the directory, with their sizes.

    They stay as they are until the block ends. `scratch` is an empty directory to work in.
    Raises FileNotFoundError if there is no data, or if no server that knows about backups has
    used it.
    """
    with BackupLock(directory / BACKUP_LOCK).for_backup():
        copy = scratch / DATABASE
        copy_database(directory / DATABASE, copy)
        with closing(Database(copy, schema.STEPS)) as database, database.transaction() as rows:
            objects = rows.execute(
                "SELECT file, size FROM object_files UNION ALL SELECT file, size FROM parts"
            ).fetchall()
        files = {f"{OBJECTS}/{name}": (directory / OBJECTS / name, size) for name, size in objects}
        yield {DATABASE: (copy, copy.stat().st_size), **files}


def newest_event(files: Mapping[str, tuple[Path, int]]) -> int:
    """The number of the last event that had been recorded when `snapshot` made these files.

    It counts events that have been discarded since they were recorded. 0 if there were none.
    """
    copy, _ = files[DATABASE]
    with closing(Database(copy, schema.STEPS)) as database, database.transaction() as rows:
        # SQLite keeps this for AUTOINCREMENT.
        row = rows.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
    return row[0] if row else 0


def verify(directory: Path, findings: Findings) -> None:
    """Check what a backup of this component was restored to."""
    with checked_database(directory / DATABASE, schema.STEPS, findings) as rows:
        for bucket, key, size, etag, crc32 in rows.execute(
            "SELECT bucket, key, size, etag, crc32 FROM objects ORDER BY bucket, key"
        ):
            files = rows.execute(
                "SELECT file FROM object_files WHERE bucket = ? AND key = ? ORDER BY position",
                (bucket, key),
            )
            name = f"the object {key.decode(errors='replace')!r} in {bucket}"
            findings.checked["objects"] += 1
            _check_files(directory, name, [file for (file,) in files], size, etag, crc32, findings)
        for upload, number, file, size, md5, crc32 in rows.execute(
            "SELECT upload, number, file, size, md5, crc32 FROM parts"
        ):
            name = f"part {number} of the unfinished upload {upload}"
            findings.checked["parts of unfinished uploads"] += 1
            _check_files(directory, name, [file], size, md5, crc32, findings)


def _check_files(
    directory: Path,
    name: str,
    files: list[str],
    size: int,
    etag: str,
    crc32: str | None,
    findings: Findings,
) -> None:
    """Compare files with what was recorded when they were stored."""
    try:
        found = [FileDigest(directory / OBJECTS / file) for file in files]
    except OSError as error:
        findings.problems.append(f"{name} can't be read: {error}")
        return
    if "-" in etag:
        # A multipart upload made it, so these are checksums of its parts' checksums.
        md5 = hashlib.md5(b"".join(part.md5.digest() for part in found), usedforsecurity=False)
        actual_etag = f"{md5.hexdigest()}-{len(found)}"
        crc32s = b"".join(part.crc32.to_bytes(4, "big") for part in found)
        actual_crc32 = f"{_encode(zlib.crc32(crc32s))}-{len(found)}"
    elif len(found) == 1:
        actual_etag, actual_crc32 = found[0].md5.hexdigest(), _encode(found[0].crc32)
    else:
        findings.problems.append(f"{name} has {len(found)} files instead of 1")
        return
    if (sum(part.size for part in found), actual_etag) != (size, etag) or (
        crc32 not in (None, actual_crc32)
    ):
        findings.problems.append(f"{name} doesn't match its checksum")


def _encode(crc32: int) -> str:
    return base64.b64encode(crc32.to_bytes(4, "big")).decode()
