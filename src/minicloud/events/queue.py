"""The queue in SQLite. An event is removed when it has been delivered."""

import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from minicloud.database import Database
from minicloud.events import schema
from minicloud.events.errors import EventNotFound
from minicloud.events.snapshot import DATABASE

_FAILED = (
    "SELECT id, function, payload, attempts, error, log, schedule, position, queued_at, failed_at "
    "FROM events WHERE failed_at IS NOT NULL"
)


@dataclass(frozen=True)
class NewEvent:
    id: str
    number: int
    function: str
    payload: str


@dataclass(frozen=True)
class QueuedEvent:
    id: str
    function: str
    payload: str
    attempts: int
    """How many have failed."""
    role: str | None
    """For a run of a schedule, the role that has to allow it."""


@dataclass(frozen=True)
class FailedEvent:
    """An event that there will be no more attempts to deliver."""

    id: str
    function: str
    payload: str
    attempts: int
    error: str
    log: str
    """The end of what the function wrote in the last attempt."""
    schedule: str | None
    """The name of the schedule that it is a run of, if it is one."""
    position: int
    """In the queue, which never changes."""
    queued_at: datetime
    failed_at: datetime


class Queue:
    """Safe to use from several threads. Every method blocks on the disk."""

    def __init__(self, path: Path) -> None:
        self.database = Database(path, schema.STEPS)
        """For the schedules, which have to be in the same one."""

    @classmethod
    def in_directory(cls, directory: Path) -> "Queue":
        directory.mkdir(parents=True, exist_ok=True)
        return cls(directory / DATABASE)

    def close(self) -> None:
        self.database.close()

    def check(self) -> None:
        """Raise an exception unless this component can work."""
        self.database.check()

    def add(self, events: Iterable[NewEvent]) -> None:
        """Add events, except those that are in the queue already."""
        with self.database.transaction() as database:
            database.executemany(
                "INSERT INTO events (id, number, function, payload, queued_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (id) DO NOTHING",
                [
                    (event.id, event.number, event.function, event.payload, _now())
                    for event in events
                ],
            )

    def due(self, limit: int) -> tuple[list[QueuedEvent], float | None]:
        """Events that it is time to deliver, including any that are being delivered.

        Those that have waited for another attempt come first, and then the oldest. Also returns how
        many seconds it is until another is due, or None if none is waiting for its time.
        """
        # Only one look at the clock, or an event could become due unnoticed between two.
        now = _now()
        columns = "SELECT id, function, payload, attempts, role FROM events WHERE failed_at IS NULL"
        with self.database.transaction() as database:
            # Each of these reads only the rows that it returns, however long the queue is.
            rows = database.execute(
                f"{columns} AND due_at > 0 AND due_at <= ? ORDER BY due_at, position LIMIT ?",
                (now, limit),
            ).fetchall()
            rows += database.execute(
                f"{columns} AND due_at = 0 ORDER BY position LIMIT ?", (limit - len(rows),)
            ).fetchall()
            [due_at] = database.execute(
                "SELECT min(due_at) FROM events WHERE failed_at IS NULL AND due_at > ?", (now,)
            ).fetchone()
        return [QueuedEvent(*row) for row in rows], (due_at and (due_at - now) / 1000)

    def remove(self, event_id: str) -> None:
        with self.database.transaction() as database:
            database.execute("DELETE FROM events WHERE id = ?", (event_id,))

    def postpone(self, event_id: str, seconds: float) -> None:
        """Try again later, without counting this as an attempt."""
        with self.database.transaction() as database:
            database.execute("UPDATE events SET due_at = ? WHERE id = ?", (_now(seconds), event_id))

    def record_failure(
        self, event_id: str, error: str, log: str, retry_after: float | None, payload: str
    ) -> None:
        """Count a failed attempt. Without `retry_after`, it was the last.

        `payload` is what the function was given. It is kept if there are no more attempts.
        """
        failed_at = _now() if retry_after is None else None
        with self.database.transaction() as database:
            database.execute(
                "UPDATE events SET attempts = attempts + 1, error = ?, log = ?, due_at = ?, "
                "failed_at = ?, payload = coalesce(?, payload) WHERE id = ?",
                (
                    error,
                    log,
                    _now(retry_after or 0),
                    failed_at,
                    payload if retry_after is None else None,
                    event_id,
                ),
            )

    def failed(self, *, after: int = 0, limit: int | None = None) -> list[FailedEvent]:
        """Oldest first, starting after a position in the queue."""
        with self.database.transaction() as database:
            rows = database.execute(
                f"{_FAILED} AND position > ? ORDER BY position LIMIT ?",
                # SQLite takes a negative number to mean all of them.
                (after, -1 if limit is None else limit),
            ).fetchall()
        return [_to_failed_event(row) for row in rows]

    def get_failed(self, event_id: str) -> FailedEvent:
        with self.database.transaction() as database:
            row = database.execute(f"{_FAILED} AND id = ?", (event_id,)).fetchone()
        if row is None:
            raise EventNotFound
        return _to_failed_event(row)

    def retry(self, event_id: str) -> None:
        """Forget that an event has failed, so that it is due now and gets all its attempts."""
        with self.database.transaction() as database:
            changed = database.execute(
                "UPDATE events SET attempts = 0, due_at = 0, error = NULL, log = NULL, "
                "failed_at = NULL WHERE id = ? AND failed_at IS NOT NULL",
                (event_id,),
            )
            if not changed.rowcount:
                raise EventNotFound

    def delete_failed(self, event_id: str) -> None:
        with self.database.transaction() as database:
            deleted = database.execute(
                "DELETE FROM events WHERE id = ? AND failed_at IS NOT NULL", (event_id,)
            )
            if not deleted.rowcount:
                raise EventNotFound


def _to_failed_event(row: tuple[Any, ...]) -> FailedEvent:
    event_id, function, payload, attempts, error, log, schedule, position, queued_at, failed_at = (
        row
    )
    return FailedEvent(
        event_id,
        function,
        payload,
        attempts,
        error,
        log,
        schedule,
        position,
        _to_datetime(queued_at),
        _to_datetime(failed_at),
    )


def _now(later: float = 0) -> int:
    return time.time_ns() // 1_000_000 + int(later * 1000)


def _to_datetime(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(milliseconds / 1000, UTC)
