"""What a backup contains of this component, whether or not a server is running."""

import base64
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from minicloud.backup_lock import BackupLock
from minicloud.database import Database, copy_database
from minicloud.functions import schema
from minicloud.verification import FileDigest, Findings, checked_database

DATABASE = "metadata.sqlite3"
CODE = "code"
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
            code = rows.execute("SELECT code_file, code_size FROM functions").fetchall()
        files = {f"{CODE}/{name}": (directory / CODE / name, size) for name, size in code}
        yield {DATABASE: (copy, copy.stat().st_size), **files}


def verify(directory: Path, findings: Findings) -> None:
    """Check what a backup of this component was restored to."""
    with checked_database(directory / DATABASE, schema.STEPS, findings) as rows:
        for name, file, size, sha256 in rows.execute(
            "SELECT name, code_file, code_size, code_sha256 FROM functions"
        ):
            findings.checked["functions"] += 1
            try:
                found = FileDigest(directory / CODE / file)
            except OSError as error:
                findings.problems.append(f"the code of {name} can't be read: {error}")
                continue
            if (found.size, base64.b64encode(found.sha256.digest()).decode()) != (size, sha256):
                findings.problems.append(f"the code of {name} doesn't match its checksum")
