"""Looking at failed events, whether or not a server is running."""

import tempfile
from contextlib import closing
from pathlib import Path

from minicloud.database import copy_database
from minicloud.events.queue import FailedEvent, Queue
from minicloud.events.snapshot import DATABASE

__all__ = ["FailedEvent", "failed_events"]


def failed_events(directory: Path) -> list[FailedEvent]:
    """The events that there will be no more attempts to deliver, oldest first.

    This reads a copy, so that it never upgrades or changes the data. Raises FileNotFoundError if
    there is none.
    """
    with tempfile.TemporaryDirectory(prefix="minicloud-") as scratch:
        copy = Path(scratch) / DATABASE
        copy_database(directory / DATABASE, copy)
        with closing(Queue(copy)) as queue:
            return queue.failed()
