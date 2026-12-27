"""What instances there should be, in SQLite. Their files are kept by minicloud.databases.keeper."""

import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from minicloud.database import Database
from minicloud.databases import schema
from minicloud.databases.errors import InstanceExists, InstanceNotFound

DATABASE = "metadata.sqlite3"


class Goal(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    DELETED = "deleted"


@dataclass(frozen=True)
class Record:
    """An instance as it should be."""

    name: str
    resource_id: str
    directory: str
    instance_class: str
    storage: int
    user: str
    database: str | None
    port: int
    version: str
    created_at: datetime
    goal: Goal
    ready: bool
    verifier: str | None


_ALL = """
SELECT name, resource_id, directory, class, storage, user, database, port, version, created_at,
    goal, ready, verifier
FROM instances ORDER BY name
"""

_FIND = """
SELECT name, resource_id, directory, class, storage, user, database, port, version, created_at,
    goal, ready, verifier
FROM instances WHERE name = ?
"""

_ADD = """
INSERT INTO instances (name, resource_id, directory, class, storage, user, database, port, version,
    created_at, goal, ready, verifier)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


class Store:
    """Safe to use from several threads. Every method may block on the disk."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._database = Database(directory / DATABASE, schema.STEPS)

    def close(self) -> None:
        self._database.close()

    def check(self) -> None:
        self._database.check()

    def add(
        self,
        *,
        name: str,
        instance_class: str,
        storage: int,
        user: str,
        database: str | None,
        port: int,
        version: str,
        verifier: str,
    ) -> Record:
        with self._database.transaction() as rows:
            if rows.execute("SELECT 1 FROM instances WHERE name = ?", (name,)).fetchone():
                raise InstanceExists("DB instance already exists")
            rows.execute(
                _ADD,
                (
                    name,
                    # The provider expects letters and digits.
                    f"db-{uuid.uuid4().hex.upper()}",
                    uuid.uuid4().hex,
                    instance_class,
                    storage,
                    user,
                    database,
                    port,
                    version,
                    time.time_ns() // 1_000_000,
                    Goal.RUNNING,
                    False,
                    verifier,
                ),
            )
            return _find(rows, name)

    def get(self, name: str) -> Record:
        with self._database.transaction() as rows:
            return _find(rows, name)

    def all(self) -> list[Record]:
        """All instances, by name."""
        with self._database.transaction() as rows:
            found = rows.execute(_ALL)
            return [_to_record(row) for row in found]

    def change(
        self,
        name: str,
        *,
        instance_class: str | None = None,
        storage: int | None = None,
        verifier: str | None = None,
        goal: Goal | None = None,
        version: str | None = None,
    ) -> Record:
        """Change what isn't None."""
        with self._database.transaction() as rows:
            rows.execute(
                "UPDATE instances SET class = coalesce(?, class), storage = coalesce(?, storage), "
                "verifier = coalesce(?, verifier), goal = coalesce(?, goal), "
                "version = coalesce(?, version) WHERE name = ?",
                (instance_class, storage, verifier, goal, version, name),
            )
            return _find(rows, name)

    def finish_password(self, name: str, verifier: str) -> None:
        """PostgreSQL has stored it, and also everything else that a new instance needs."""
        with self._database.transaction() as rows:
            rows.execute("UPDATE instances SET ready = 1 WHERE name = ?", (name,))
            # Unless it has changed again in the meantime
            rows.execute(
                "UPDATE instances SET verifier = NULL WHERE name = ? AND verifier = ?",
                (name, verifier),
            )

    def remove(self, name: str) -> None:
        with self._database.transaction() as rows:
            rows.execute("DELETE FROM instances WHERE name = ?", (name,))


def keep_only(path: Path, wanted: Callable[[Record], bool]) -> None:
    """Remove the other instances from a copy of the database."""
    database = Database(path, schema.STEPS)
    try:
        with database.transaction() as rows:
            for row in rows.execute(_ALL).fetchall():
                record = _to_record(row)
                if not wanted(record):
                    rows.execute("DELETE FROM instances WHERE name = ?", (record.name,))
    finally:
        database.close()


def _find(rows: sqlite3.Connection, name: str) -> Record:
    row = rows.execute(_FIND, (name,)).fetchone()
    if row is None:
        raise InstanceNotFound(f"DBInstance {name} not found.")
    return _to_record(row)


def _to_record(row: tuple[Any, ...]) -> Record:
    *start, created_at, goal, ready, verifier = row
    name, resource_id, directory, instance_class, storage, user, database, port, version = start
    return Record(
        name,
        resource_id,
        directory,
        instance_class,
        storage,
        user,
        database,
        port,
        version,
        datetime.fromtimestamp(0, UTC) + timedelta(milliseconds=created_at),
        Goal(goal),
        bool(ready),
        verifier,
    )
