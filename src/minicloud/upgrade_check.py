"""Finds out what a server would change in a data directory, without changing it.

An upgrade runs this with the new version while the old one is still in use. It upgrades copies of
the databases, so a step that fails on the real data is noticed before the server is stopped.
"""

import shutil
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path

from minicloud.database import Database, copy_database

_DATABASE = "metadata.sqlite3"


class CheckError(Exception):
    """This version can't use the data. The message is meant for the person running the command."""


def find_changes(
    data_dir: Path, components: Mapping[str, Sequence[str]], min_free: int
) -> list[str]:
    """What starting the server would change, given every component's steps. Usually nothing.

    After any of these changes, an older version can't use the data, or would ignore some of it. The
    copies are made in the directory for temporary files, where `min_free` bytes are left free.
    """
    existing = {path.parent.name: path for path in data_dir.glob(f"*/{_DATABASE}")}
    if not existing:
        raise CheckError(f"{data_dir} is not a data directory")
    if unknown := sorted(existing.keys() - components.keys()):
        # This version would leave them out of its backups, without a word.
        raise CheckError(f"this version doesn't know about: {', '.join(unknown)}")
    changes = []
    with tempfile.TemporaryDirectory(prefix="minicloud-check-") as work:
        for name, steps in components.items():
            if name not in existing:
                changes.append(f"{name}: new")
                continue
            _check_space(existing[name], Path(work), min_free)
            copy = Path(work) / name
            copy_database(existing[name], copy)
            version = _version(copy)
            # Refuses data from a newer version.
            with closing(Database(copy, steps)):
                pass
            if version != len(steps):
                changes.append(f"{name}: {version} to {len(steps)}")
            copy.unlink()
    return changes


def _version(database: Path) -> int:
    with closing(sqlite3.connect(database)) as connection:
        version: int = connection.execute("PRAGMA user_version").fetchone()[0]
    return version


def _check_space(database: Path, work: Path, min_free: int) -> None:
    log = database.with_name(f"{database.name}-wal")
    size = database.stat().st_size + (log.stat().st_size if log.exists() else 0)
    # For the copy, and for a step that writes everything again, which is in the log too.
    if shutil.disk_usage(work).free - 3 * size < min_free:
        raise CheckError(f"there is not enough space in {work.parent} to copy {database}")
