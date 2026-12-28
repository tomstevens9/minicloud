"""What a backup contains of this component, whether or not a server is running."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from minicloud.database import Database, copy_database
from minicloud.events import schema
from minicloud.verification import Findings, checked_database

DATABASE = "metadata.sqlite3"


@contextmanager
def snapshot(
    directory: Path, scratch: Path, newest_event: int
) -> Iterator[dict[str, tuple[Path, int]]]:
    """The component's files, by their name in the directory, with their sizes.

    `scratch` is an empty directory to work in. Raises FileNotFoundError if there is no data.

    Take this after the storage component's. An event that moves here in the meantime is then in
    both, and its ID shows that. The other way round, it would be in neither. `newest_event` is the
    number of the last one that storage's copy knows of. Later ones are left out, because their
    objects are not in the backup.
    """
    copy = scratch / DATABASE
    copy_database(directory / DATABASE, copy)
    # Runs of schedules have the number 0, so they are always kept.
    # Refuses data from a newer version, which may need more than this knows about.
    with closing(Database(copy, schema.STEPS)) as database, database.transaction() as rows:
        rows.execute("DELETE FROM events WHERE number > ?", (newest_event,))
    yield {DATABASE: (copy, copy.stat().st_size)}


def verify(directory: Path, findings: Findings) -> None:
    """Check what a backup of this component was restored to."""
    with checked_database(directory / DATABASE, schema.STEPS, findings):
        pass
