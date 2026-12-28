"""What a backup contains of this component, whether or not a server is running."""

import hashlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from minicloud.backup_lock import BackupLock
from minicloud.database import Database, copy_database
from minicloud.registry import schema
from minicloud.verification import FileDigest, Findings, checked_database

DATABASE = "metadata.sqlite3"
LAYERS = "layers"
BACKUP_LOCK = "backup-lock"


@contextmanager
def snapshot(directory: Path, scratch: Path) -> Iterator[dict[str, tuple[Path, int]]]:
    """Files that belong together, by their name in the directory, with their sizes.

    They stay as they are until the block ends. `scratch` is an empty directory to work in.
    Raises FileNotFoundError if there is no data.
    """
    with BackupLock(directory / BACKUP_LOCK).for_backup():
        copy = scratch / DATABASE
        copy_database(directory / DATABASE, copy)
        with closing(Database(copy, schema.STEPS)) as database, database.transaction() as rows:
            layers = rows.execute("SELECT file, size FROM layers").fetchall()
        files = {f"{LAYERS}/{name}": (directory / LAYERS / name, size) for name, size in layers}
        yield {DATABASE: (copy, copy.stat().st_size), **files}


def verify(directory: Path, findings: Findings) -> None:
    """Check what a backup of this component was restored to."""
    with checked_database(directory / DATABASE, schema.STEPS, findings) as rows:
        for digest, file, size in rows.execute("SELECT digest, file, size FROM layers"):
            findings.checked["image layers"] += 1
            try:
                found = FileDigest(directory / LAYERS / file)
            except OSError as error:
                findings.problems.append(f"the layer {digest} can't be read: {error}")
                continue
            if (found.size, f"sha256:{found.sha256.hexdigest()}") != (size, digest):
                findings.problems.append(f"the layer {digest} doesn't match its checksum")
        for digest, manifest in rows.execute("SELECT digest, manifest FROM images"):
            findings.checked["images"] += 1
            if f"sha256:{hashlib.sha256(manifest).hexdigest()}" != digest:
                findings.problems.append(f"the image {digest} doesn't match its checksum")
