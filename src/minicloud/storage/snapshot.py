"""What a backup contains of this component, whether or not a server is running."""

from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path

from minicloud.backup_lock import BackupLock
from minicloud.database import Database, copy_database
from minicloud.storage import schema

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
