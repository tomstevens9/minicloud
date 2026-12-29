"""Schedules in SQLite, next to the queue that their runs go to.

A run enters the queue in the same transaction that moves its schedule on, so a crash can neither
lose nor repeat it.
"""

import json
import re
import sqlite3
import traceback
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from minicloud.database import Database
from minicloud.events.errors import InvalidSchedule, ScheduleExists, ScheduleNotFound
from minicloud.events.keywords import fill_in_run
from minicloud.events.timetable import Timetable, parse
from minicloud.identity import ACCOUNT

GROUP = "default"

_NAME = re.compile(r"[0-9A-Za-z_.-]{1,64}")
_TOKEN = re.compile(r"[0-9A-Za-z_-]{1,64}")
_MAX_EXPRESSION = 256
_MAX_ZONE = 50
_MAX_DESCRIPTION = 512
_MAX_INPUT = 256 * 1024
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)
_BATCH = 100
# How long to leave a schedule alone if its next run can't be worked out.
_PAUSE_AFTER_ERROR = timedelta(minutes=1)


@dataclass(frozen=True)
class ScheduleSettings:
    expression: str
    time_zone: str
    function: str
    role: str
    """The name of the role that has to allow invoking the function."""
    input: str | None
    """JSON for the function. Keywords in it are replaced for each run."""
    description: str
    enabled: bool
    delete_when_finished: bool


@dataclass(frozen=True)
class Schedule:
    name: str
    settings: ScheduleSettings
    created_at: datetime
    modified_at: datetime


@dataclass(frozen=True)
class SchedulePage:
    entries: list[Schedule]
    truncated: bool


class Schedules:
    """Safe to use from several threads. Every method blocks on the disk."""

    def __init__(self, database: Database, region: str) -> None:
        self._database = database
        self._region = region
        self._announce: Callable[[], None] = lambda: None

    def announce_changes(self, announce: Callable[[], None]) -> None:
        """Call this whenever a schedule may be due earlier than before."""
        self._announce = announce

    def arn(self, name: str, group: str = GROUP) -> str:
        return f"arn:aws:scheduler:{self._region}:{ACCOUNT}:schedule/{group}/{name}"

    def create(self, name: str, settings: ScheduleSettings, token: str) -> None:
        """Do nothing if the same request, which `token` identifies, has succeeded before."""
        check_schedule_name(name)
        if not _TOKEN.fullmatch(token):
            raise InvalidSchedule("ClientToken is not valid.")
        now = _now()
        first = _check(settings, now).first() if settings.enabled else None
        with self._database.transaction() as database:
            row = database.execute(
                "SELECT token, settings FROM schedules WHERE name = ?", (name,)
            ).fetchone()
            if row is not None:
                if row[0] == token and _from_json(row[1]) == settings:
                    return
                raise ScheduleExists(f"There is already a schedule named {name}.")
            database.execute(
                "INSERT INTO schedules (name, token, created_at, modified_at, started_at, "
                "next_due, settings) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, token, *[_to_number(now)] * 3, _to_number(first), _to_json(settings)),
            )
        self._announce()

    def get(self, name: str) -> Schedule:
        with self._database.transaction() as database:
            return _find(database, name)

    def list_schedules(
        self, *, prefix: str = "", enabled: bool | None = None, after: str = "", limit: int
    ) -> SchedulePage:
        """List schedules whose names sort after `after`."""
        with self._database.transaction() as database:
            rows = database.execute(
                "SELECT name, created_at, modified_at, settings FROM schedules "
                "WHERE name > ? AND substr(name, 1, ?) = ? "
                "AND json_extract(settings, '$.enabled') IN (?, ?) "
                "ORDER BY name LIMIT ?",
                # Both values, unless only one was asked for.
                (after, len(prefix), prefix, enabled is not False, enabled is True, limit + 1),
            ).fetchall()
        return SchedulePage([_to_schedule(row) for row in rows[:limit]], len(rows) > limit)

    def update(self, name: str, settings: ScheduleSettings) -> None:
        """Replace all of a schedule's settings.

        Unless its times change, it goes on where it was. Runs that it missed while it was disabled
        are not made up for, except that of a one-time schedule, which has no others.
        """
        now = _now()
        timetable = _check(settings, now)
        with self._database.transaction() as database:
            before = _find(database, name).settings
            [started_at, last_due, next_due] = database.execute(
                "SELECT started_at, last_due, next_due FROM schedules WHERE name = ?", (name,)
            ).fetchone()
            same_times = (settings.expression, settings.time_zone) == (
                before.expression,
                before.time_zone,
            )
            if not same_times:
                last_due = None
            if not settings.enabled:
                next_due = None
            elif not (same_times and before.enabled):
                if last_due is None:
                    # It has never run at these times, so it starts now.
                    started_at = _to_number(now)
                    following = timetable.first()
                else:
                    following = _parse(settings, _to_datetime(started_at)).after(now)
                next_due = _to_number(following)
            database.execute(
                "UPDATE schedules SET modified_at = ?, started_at = ?, last_due = ?, "
                "next_due = ?, settings = ? WHERE name = ?",
                (_to_number(now), started_at, last_due, next_due, _to_json(settings), name),
            )
        self._announce()

    def delete(self, name: str) -> None:
        with self._database.transaction() as database:
            _find(database, name)
            database.execute("DELETE FROM schedules WHERE name = ?", (name,))

    def queue_due(self, report: Callable[[str, str], None]) -> float | None:
        """Put the runs that are due in the queue. Return how many seconds it is until the next.

        A schedule that has missed several gets only the latest. `report` is told about any whose
        times can't be worked out, with its name and the traceback. They don't stop the others.
        """
        now = _now()
        with self._database.transaction() as database:
            rows = database.execute(
                "SELECT name, started_at, last_due FROM schedules "
                "WHERE next_due <= ? ORDER BY next_due LIMIT ?",
                (_to_number(now), _BATCH),
            ).fetchall()
            for name, started_at, previous in rows:
                settings = _find(database, name).settings
                try:
                    timetable = _parse(settings, _to_datetime(started_at))
                    due, following = timetable.latest(now), timetable.after(now)
                except Exception:  # noqa: BLE001
                    # For example, the machine's time zones may have been removed. Anything that is
                    # raised here would stop every other schedule too.
                    report(name, traceback.format_exc())
                    database.execute(
                        "UPDATE schedules SET next_due = ? WHERE name = ?",
                        (_to_number(now + _PAUSE_AFTER_ERROR), name),
                    )
                    continue
                # The times may have changed with the machine's time zones.
                last_due = previous
                if due is not None and (previous is None or _to_number(due) > previous):
                    self._queue_run(database, name, settings, due)
                    last_due = _to_number(due)
                if following is None and settings.delete_when_finished:
                    database.execute("DELETE FROM schedules WHERE name = ?", (name,))
                else:
                    database.execute(
                        "UPDATE schedules SET last_due = ?, next_due = ? WHERE name = ?",
                        (last_due, _to_number(following), name),
                    )
            [next_due] = database.execute("SELECT min(next_due) FROM schedules").fetchone()
        return None if next_due is None else max(0, (next_due - _to_number(_now())) / 1000)

    def _queue_run(
        self, database: sqlite3.Connection, name: str, settings: ScheduleSettings, due: datetime
    ) -> None:
        # AWS: without input, a function gets "an empty event".
        payload = "{}" if settings.input is None else settings.input
        database.execute(
            "INSERT INTO events (id, number, function, payload, queued_at, schedule, role) "
            "VALUES (?, 0, ?, ?, ?, ?, ?)",
            (
                str(uuid.uuid4()),
                settings.function,
                fill_in_run(payload, self.arn(name), due),
                _to_number(_now()),
                name,
                settings.role,
            ),
        )


def check_schedule_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise InvalidSchedule(
            "A name must have 1 to 64 characters, which may be letters, digits and _.-"
        )


def _check(settings: ScheduleSettings, start: datetime) -> Timetable:
    if len(settings.expression) > _MAX_EXPRESSION:
        raise InvalidSchedule(f"ScheduleExpression may have {_MAX_EXPRESSION} characters.")
    if len(settings.time_zone) > _MAX_ZONE:
        raise InvalidSchedule(f"ScheduleExpressionTimezone may have {_MAX_ZONE} characters.")
    if len(settings.description) > _MAX_DESCRIPTION:
        raise InvalidSchedule(f"Description may have {_MAX_DESCRIPTION} characters.")
    if settings.input is not None:
        if len(settings.input.encode()) > _MAX_INPUT:
            raise InvalidSchedule(f"Input may have {_MAX_INPUT} bytes.")
        try:
            json.loads(settings.input)
        # The last is for deeply nested documents.
        except (ValueError, RecursionError):
            raise InvalidSchedule("Input must be valid JSON.") from None
    return _parse(settings, start)


def _parse(settings: ScheduleSettings, start: datetime) -> Timetable:
    return parse(settings.expression, settings.time_zone, start)


def _find(database: sqlite3.Connection, name: str) -> Schedule:
    row = database.execute(
        "SELECT name, created_at, modified_at, settings FROM schedules WHERE name = ?", (name,)
    ).fetchone()
    if row is None:
        raise ScheduleNotFound(f"There is no schedule named {name!a}.")
    return _to_schedule(row)


def _to_schedule(row: tuple[Any, ...]) -> Schedule:
    name, created_at, modified_at, settings = row
    return Schedule(name, _from_json(settings), _to_datetime(created_at), _to_datetime(modified_at))


def _to_json(settings: ScheduleSettings) -> str:
    return json.dumps(asdict(settings))


def _from_json(document: str) -> ScheduleSettings:
    return ScheduleSettings(**json.loads(document))


def _now() -> datetime:
    """Without anything that the database would lose."""
    now = datetime.now(UTC)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def _to_number(moment: datetime | None) -> int | None:
    return None if moment is None else (moment - _EPOCH) // _MILLISECOND


def _to_datetime(milliseconds: int) -> datetime:
    return _EPOCH + milliseconds * _MILLISECOND
