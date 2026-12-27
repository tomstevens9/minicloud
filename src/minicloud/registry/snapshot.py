"""What a backup contains of this component, whether or not a server is running."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from minicloud.backup_lock import BackupLock
from minicloud.database import Database, copy_database
from minicloud.registry import schema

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
