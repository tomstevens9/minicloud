"""When a schedule runs: `rate`, `cron` and `at` expressions.

https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html
"""

import calendar
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Protocol
from zoneinfo import ZoneInfo

from minicloud.events.errors import InvalidSchedule

_UNITS = {
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
}
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
# Unlike in crontab, Sunday is 1.
_WEEKDAYS = ("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT")
_SATURDAY, _SUNDAY = 7, 1

type _Days = Callable[[int, int], Iterable[int]]
"""The days of a month, given its year and number."""


class Timetable(Protocol):
    """All moments are in UTC."""

    def first(self) -> datetime | None:
        """When a new schedule runs for the first time."""

    def after(self, moment: datetime) -> datetime | None:
        """The first run after a moment."""

    def latest(self, until: datetime) -> datetime | None:
        """The last run that isn't after a moment."""


@dataclass(frozen=True)
class _Once:
    moment: datetime

    def first(self) -> datetime | None:
        return self.moment

    def after(self, moment: datetime) -> datetime | None:
        return self.moment if self.moment > moment else None

    def latest(self, until: datetime) -> datetime | None:
        return self.moment if self.moment <= until else None


@dataclass(frozen=True)
class _Rate:
    interval: timedelta
    start: datetime

    def first(self) -> datetime | None:
        return self.start

    def after(self, moment: datetime) -> datetime | None:
        latest = self.latest(moment)
        return self.start if latest is None else latest + self.interval

    def latest(self, until: datetime) -> datetime | None:
        if until < self.start:
            return None
        return self.start + (until - self.start) // self.interval * self.interval


@dataclass(frozen=True)
class _Cron:
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: _Days
    months: tuple[int, ...]
    years: tuple[int, ...]
    zone: tzinfo
    start: datetime

    def first(self) -> datetime | None:
        return self.after(self.start)

    def after(self, moment: datetime) -> datetime | None:
        # A day early, because the clock may have been put back past midnight.
        day = moment.astimezone(self.zone).date() - timedelta(days=1)
        runs = (run for found in self._dates(day, 1) for run in self._runs(found))
        return next((run for run in runs if run > moment), None)

    def latest(self, until: datetime) -> datetime | None:
        day = until.astimezone(self.zone).date()
        runs = (run for found in self._dates(day, -1) for run in reversed(self._runs(found)))
        return next((run for run in runs if run <= until), None)

    def _dates(self, start: date, step: int) -> Iterator[date]:
        """The matching days from one onwards, or backwards if the step is -1."""
        for year in self.years[::step]:
            if (year - start.year) * step < 0:
                continue
            for month in self.months[::step]:
                for day in sorted(self.days(year, month))[::step]:
                    found = date(year, month, day)
                    if (found - start).days * step >= 0:
                        yield found

    def _runs(self, day: date) -> list[datetime]:
        """In order. Times that the clock skips are left out."""
        runs = []
        for hour in self.hours:
            for minute in self.minutes:
                local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.zone)
                moment = _to_utc(local, self.zone)
                # In the same zone, this compares what the clock shows.
                if moment.astimezone(self.zone) == local:
                    runs.append(moment)
        return runs


def parse(expression: str, zone_name: str, start: datetime) -> Timetable:
    """Read an expression for a schedule that exists since `start`, or raise InvalidSchedule."""
    zone = _zone(zone_name)
    match = re.fullmatch(r"(rate|cron|at)\((.*)\)", expression)
    if match is None:
        raise InvalidSchedule("ScheduleExpression must be rate(...), cron(...) or at(...).")
    kind, text = match.groups()
    if kind == "rate":
        return _parse_rate(text, start)
    if kind == "at":
        return _parse_at(text, zone)
    return _parse_cron(text, zone, start)


def _to_utc(local: datetime, zone: tzinfo) -> datetime:
    # When the clock is put back, a time happens twice. AWS uses the second, which is fold=1.
    return local.replace(tzinfo=zone, fold=1).astimezone(UTC)


def _zone(name: str) -> tzinfo:
    # Always available, even on a machine without a time zone database.
    if name == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    # A missing one is a KeyError. The others are for paths, and for things that aren't zones.
    except (KeyError, ValueError, OSError):
        raise InvalidSchedule(f"There is no time zone {name!a} on this server.") from None


def _parse_rate(text: str, start: datetime) -> _Rate:
    # AWS's examples include both rate(1 day) and rate(1 days). The length keeps dates in range.
    match = re.fullmatch(r"([0-9]{1,6})\s+(minute|hour|day)s?", text)
    if match is None or int(match[1]) == 0:
        raise InvalidSchedule(
            "A rate must be a whole number from 1 to 999999 and minutes, hours or days, "
            "as in rate(5 minutes)."
        )
    return _Rate(int(match[1]) * _UNITS[match[2]], start)


def _parse_at(text: str, zone: tzinfo) -> _Once:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}", text):
            raise ValueError
        # AWS doesn't say what happens to a time that the clock skips. It is an hour out here.
        return _Once(_to_utc(datetime.fromisoformat(text), zone))
    except (ValueError, OverflowError):
        raise InvalidSchedule(
            "A time must exist and have the form at(yyyy-mm-ddThh:mm:ss). "
            "ScheduleExpressionTimezone sets its time zone."
        ) from None


def _parse_cron(text: str, zone: tzinfo, start: datetime) -> _Cron:
    fields = text.upper().split()
    if len(fields) != 6:
        raise InvalidSchedule(
            "A cron expression must have six fields: minutes, hours, day of month, month, "
            "day of week and year."
        )
    minutes, hours, day, month, weekday, year = fields
    if (day == "?") == (weekday == "?"):
        raise InvalidSchedule("Exactly one of the day of month and the day of week must be ?.")
    return _Cron(
        _values(minutes, 0, 59),
        _values(hours, 0, 23),
        _days_of_month(day) if weekday == "?" else _days_of_week(weekday),
        _values(month, 1, 12, _MONTHS),
        _values(year, 1970, 2199),
        zone,
        start,
    )


def _values(field: str, first: int, last: int, names: tuple[str, ...] = ()) -> tuple[int, ...]:
    """What a field with lists, ranges and steps matches, in order."""

    def number(text: str) -> int:
        if text in names:
            return names.index(text) + first
        if re.fullmatch(r"[0-9]{1,4}", text) and first <= int(text) <= last:
            return int(text)
        raise InvalidSchedule(f"{text!a} is not valid here. It must be from {first} to {last}.")

    found: set[int] = set()
    for part in field.split(","):
        span, slash, step = part.partition("/")
        low, dash, high = span.partition("-")
        if span == "*":
            start, end = first, last
        elif dash:
            start, end = number(low), number(high)
        else:
            start = number(low)
            end = last if slash else start
        if start > end:
            raise InvalidSchedule(f"The range {span!a} is the wrong way round.")
        if slash and (not re.fullmatch(r"[0-9]{1,4}", step) or int(step) == 0):
            raise InvalidSchedule(f"The step in {part!a} must be a whole number above 0.")
        found.update(range(start, end + 1, int(step) if slash else 1))
    return tuple(sorted(found))


def _days_of_month(field: str) -> _Days:
    if field == "L":
        return lambda year, month: [_length(year, month)]
    if field.endswith("W"):
        [wanted] = _single(field.removesuffix("W"), 1, 31)
        return lambda year, month: _nearest_working_day(year, month, wanted)
    days = _values(field, 1, 31)
    return lambda year, month: [day for day in days if day <= _length(year, month)]


def _days_of_week(field: str) -> _Days:
    if field == "L":
        # The last day of the week, not of the month.
        field = "SAT"
    if field.endswith("L"):
        [weekday] = _single(field.removesuffix("L"), 1, 7, _WEEKDAYS)
        return lambda year, month: _days_on(year, month, {weekday})[-1:]
    if "#" in field:
        name, _, number = field.partition("#")
        [weekday] = _single(name, 1, 7, _WEEKDAYS)
        [nth] = _single(number, 1, 5)
        # A month may have no fifth one.
        return lambda year, month: _days_on(year, month, {weekday})[nth - 1 : nth]
    weekdays = set(_values(field, 1, 7, _WEEKDAYS))
    return lambda year, month: _days_on(year, month, weekdays)


def _single(text: str, first: int, last: int, names: tuple[str, ...] = ()) -> tuple[int, ...]:
    if not text.isalnum():
        raise InvalidSchedule("L, W and # must follow a single day, with nothing else.")
    return _values(text, first, last, names)


def _length(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _weekday(year: int, month: int, day: int) -> int:
    return date(year, month, day).isoweekday() % 7 + 1


def _days_on(year: int, month: int, weekdays: set[int]) -> list[int]:
    days = range(1, _length(year, month) + 1)
    return [day for day in days if _weekday(year, month, day) in weekdays]


def _nearest_working_day(year: int, month: int, day: int) -> list[int]:
    """The one closest to a day, in the same month."""
    last = _length(year, month)
    if day > last:
        return []
    weekday = _weekday(year, month, day)
    if weekday == _SATURDAY:
        return [day - 1 if day > 1 else day + 2]
    if weekday == _SUNDAY:
        return [day + 1 if day < last else day - 2]
    return [day]
