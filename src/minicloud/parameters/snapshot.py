"""What a backup contains of this component, whether or not a server is running."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from minicloud.database import Database, copy_database
from minicloud.parameters import schema
from minicloud.verification import Findings, checked_database

DATABASE = "metadata.sqlite3"


@contextmanager
def snapshot(directory: Path, scratch: Path) -> Iterator[dict[str, tuple[Path, int]]]:
    """The component's files, by their name in the directory, with their sizes.

    `scratch` is an empty directory to work in. Raises FileNotFoundError if there is no data.
    """
    copy = scratch / DATABASE
    copy_database(directory / DATABASE, copy)
    # Refuses data from a newer version, which may need more than this knows about.
    with closing(Database(copy, schema.STEPS)):
        pass
    yield {DATABASE: (copy, copy.stat().st_size)}


def verify(directory: Path, findings: Findings) -> None:
    """Check what a backup of this component was restored to."""
    with checked_database(directory / DATABASE, schema.STEPS, findings):
        pass
