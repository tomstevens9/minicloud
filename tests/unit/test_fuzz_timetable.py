"""Properties of schedules. A simple model says whether a schedule runs in a certain minute."""

import calendar
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from fuzzing import given, usually
from hypothesis import example
from hypothesis import strategies as st

from minicloud.events import InvalidSchedule
from minicloud.events.timetable import parse

MINUTE = timedelta(minutes=1)
WEEKDAYS = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"]
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

# With clocks that change by an hour, by half of one, at midnight, over a day, or not at all.
ZONES = ["America/Los_Angeles", "Europe/London", "Australia/Lord_Howe", "America/Asuncion"]
ZONES += ["Pacific/Apia", "Asia/Kolkata", "Africa/Casablanca", "UTC"]
# Moments when those clocks change. Most random ones would be far from any.
CHANGES = [
    ("America/Los_Angeles", datetime(2026, 3, 8, 10, tzinfo=UTC)),
    ("America/Los_Angeles", datetime(2026, 11, 1, 9, tzinfo=UTC)),
    ("Europe/London", datetime(2026, 3, 29, 1, tzinfo=UTC)),
    ("Europe/London", datetime(2026, 10, 25, 1, tzinfo=UTC)),
    ("Australia/Lord_Howe", datetime(2026, 4, 4, 15, tzinfo=UTC)),
    ("Australia/Lord_Howe", datetime(2026, 10, 3, 15, 30, tzinfo=UTC)),
    ("America/Asuncion", datetime(2023, 3, 26, 3, tzinfo=UTC)),
    ("America/Asuncion", datetime(2023, 10, 1, 4, tzinfo=UTC)),
    ("Pacific/Apia", datetime(2011, 12, 30, 10, tzinfo=UTC)),
]
zones = st.sampled_from(ZONES)
moments = st.datetimes(datetime(1975, 1, 1), datetime(2150, 1, 1), timezones=st.just(UTC))
places = st.tuples(zones, moments) | st.builds(
    lambda change, minutes: (change[0], change[1] + minutes * MINUTE),
    st.sampled_from(CHANGES),
    st.integers(-250, 100),
)


@dataclass(frozen=True)
class Field:
    """A field of an expression, and what it matches."""

    text: str
    matches: Callable[[datetime], bool]


def numbers(
    first: int, last: int, value: Callable[[datetime], int], names: list[str] | None = None
) -> st.SearchStrategy[Field]:
    """Lists, ranges and steps."""

    def write(number: int, by_name: bool) -> str:
        return names[number - first] if names and by_name else str(number)

    def part(low: int, high: int, step: int, kind: str, by_name: bool) -> tuple[str, set[int]]:
        low, high = min(low, high), max(low, high)
        start, end = write(low, by_name), write(high, by_name)
        return {
            "*": ("*", set(range(first, last + 1))),
            "*/": (f"*/{step}", set(range(first, last + 1, step))),
            "a": (start, {low}),
            "a/": (f"{start}/{step}", set(range(low, last + 1, step))),
            "a-b": (f"{start}-{end}", set(range(low, high + 1))),
            "a-b/": (f"{start}-{end}/{step}", set(range(low, high + 1, step))),
        }[kind]

    def field(parts: list[tuple[str, set[int]]]) -> Field:
        found = set().union(*(values for _, values in parts))
        return Field(",".join(text for text, _ in parts), lambda local: value(local) in found)

    limits = st.integers(first, last)
    kinds = st.sampled_from(["*", "*/", "a", "a/", "a-b", "a-b/"])
    parts = st.builds(part, limits, limits, st.integers(1, 70), kinds, st.booleans())
    return st.lists(parts, min_size=1, max_size=3).map(field)


def days_in(local: datetime) -> int:
    return calendar.monthrange(local.year, local.month)[1]


def weekday(local: datetime) -> int:
    return local.isoweekday() % 7 + 1


def is_nearest_working_day(local: datetime, wanted: int) -> bool:
    if wanted > days_in(local):
        return False
    working = [
        day for day in range(1, days_in(local) + 1) if local.replace(day=day).isoweekday() <= 5
    ]
    return local.day == min(working, key=lambda day: abs(day - wanted))


days_of_month = st.one_of(
    numbers(1, 31, lambda local: local.day),
    st.just(Field("L", lambda local: local.day == days_in(local))),
    # The first and last days, because the closest one may then be in another month.
    (st.sampled_from([1, 28, 30, 31]) | st.integers(1, 31)).map(
        lambda day: Field(f"{day}W", lambda local: is_nearest_working_day(local, day))
    ),
)
days_of_week = st.one_of(
    numbers(1, 7, weekday, WEEKDAYS),
    st.just(Field("L", lambda local: weekday(local) == 7)),
    st.integers(1, 7).map(
        lambda day: Field(
            f"{day}L", lambda local: weekday(local) == day and local.day > days_in(local) - 7
        )
    ),
    st.builds(
        lambda day, nth: Field(
            f"{WEEKDAYS[day - 1]}#{nth}",
            lambda local: weekday(local) == day and (local.day - 1) // 7 + 1 == nth,
        ),
        st.integers(1, 7),
        st.integers(1, 5),
    ),
)
anything = Field("?", lambda _: True)
every_day = Field("*", lambda _: True)
days = st.one_of(
    st.tuples(days_of_month, st.just(anything)), st.tuples(st.just(anything), days_of_week)
)


def cron(
    minutes: Field, hours: Field, days: tuple[Field, Field], months: Field, years: Field
) -> Field:
    fields = [minutes, hours, days[0], months, days[1], years]
    return Field(
        f"cron({' '.join(field.text for field in fields)})",
        lambda local: all(field.matches(local) for field in fields),
    )


every = st.just(Field("*", lambda _: True))
# Often enough that a run is near, and sometimes with any field.
crons = st.builds(
    cron,
    numbers(0, 59, lambda local: local.minute),
    every | numbers(0, 23, lambda local: local.hour),
    usually(
        st.sampled_from([(every_day, anything), (anything, every_day)]),
        days,
    ),
    usually(every, numbers(1, 12, lambda local: local.month, MONTHS)),
    usually(every, numbers(1970, 2199, lambda local: local.year)),
)


def runs_at(cron: Field, moment: datetime, zone: ZoneInfo) -> bool:
    """Of a time that happens twice, only the second one counts."""
    if moment.second or moment.microsecond:
        return False
    local = moment.astimezone(zone)
    is_last = local.replace(fold=1).astimezone(UTC) == moment
    return is_last and cron.matches(local.replace(tzinfo=None))


# Until 2011, Newfoundland put its clocks back at 0:01, so the evening before happened again.
late = Field("cron(30 23 * * ? *)", lambda local: (local.hour, local.minute) == (23, 30))


@given(crons, places)
@example(late, ("America/St_Johns", datetime(2010, 11, 7, 2, 30, tzinfo=UTC)))
def test_next_run_matches_and_none_is_missed(cron: Field, place: tuple[str, datetime]) -> None:
    zone, moment = place
    timetable = parse(cron.text, zone, moment)
    following = timetable.after(moment)
    assert timetable.first() == following
    if following:
        assert following > moment
        assert runs_at(cron, following, ZoneInfo(zone))
    # Looking at every minute until then could take years.
    minute = moment.replace(second=0, microsecond=0) + MINUTE
    for _ in range(300):
        if minute == following:
            break
        assert not runs_at(cron, minute, ZoneInfo(zone)), minute
        minute += MINUTE


@given(days, st.datetimes(datetime(1975, 1, 1), datetime(2150, 1, 1)))
def test_days_are_those_of_the_model(days: tuple[Field, Field], start: datetime) -> None:
    of_month, of_week = days
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=UTC)
    expression = f"cron(0 0 {of_month.text} * {of_week.text} *)"
    timetable = parse(expression, "UTC", midnight)
    following = timetable.after(midnight)
    for number in range(1, 400):
        day = midnight + timedelta(days=number)
        runs = of_month.matches(day) and of_week.matches(day)
        assert runs == (day == following), day
        if following and runs:
            following = timetable.after(following)


@given(crons, places)
def test_latest_run_agrees_with_the_next(cron: Field, place: tuple[str, datetime]) -> None:
    zone, moment = place
    timetable = parse(cron.text, zone, moment)
    latest = timetable.latest(moment)
    if latest:
        assert latest <= moment
        assert runs_at(cron, latest, ZoneInfo(zone))
        assert timetable.after(latest) == timetable.after(moment)
    following = timetable.after(moment)
    if following:
        assert timetable.latest(following) == following
        assert timetable.latest(following - timedelta(microseconds=1)) == latest


@given(
    st.integers(1, 999_999),
    st.sampled_from(["minute", "hour", "day"]),
    st.sampled_from(["", "s"]),
    moments,
    st.timedeltas(timedelta(0), timedelta(days=100_000)),
)
def test_rate_runs_after_every_interval(
    number: int, unit: str, plural: str, start: datetime, later: timedelta
) -> None:
    interval = number * timedelta(**{f"{unit}s": 1})
    timetable = parse(f"rate({number} {unit}{plural})", "UTC", start)
    assert timetable.first() == start
    assert timetable.latest(start - MINUTE) is None
    moment = start + later
    latest, following = timetable.latest(moment), timetable.after(moment)
    assert latest and following
    assert latest <= moment < following == latest + interval
    assert (latest - start) % interval == timedelta(0)


@given(st.datetimes(datetime(1975, 1, 1), datetime(2150, 1, 1)), zones, moments)
def test_at_runs_once_at_its_local_time(local: datetime, zone: str, moment: datetime) -> None:
    local = local.replace(microsecond=0)
    timetable = parse(f"at({local.isoformat()})", zone, moment)
    run = timetable.first()
    assert run
    if run.astimezone(ZoneInfo(zone)).replace(tzinfo=None) != local:
        # The clock skips this time.
        there = local.replace(tzinfo=ZoneInfo(zone))
        assert there.astimezone(UTC).astimezone(there.tzinfo).replace(tzinfo=None) != local
    assert timetable.after(moment) == (run if run > moment else None)
    assert timetable.latest(moment) == (run if run <= moment else None)


# Nearly valid expressions

parts = st.sampled_from(
    [
        "*",
        "?",
        "0",
        "1",
        "31",
        "60",
        "2026",
        "L",
        "W",
        "15W",
        "MON",
        "mon#1",
        "2#5",
        "1/2",
        "*/0",
        "1-5",
        "5-1",
        "1,2",
        ",",
        "-",
        "/",
        "#",
        "L-1",
        "LW",
        "99999",
        "\u0661",
        "\u00b2",
        "\u017f",
    ]
)
expressions = st.one_of(
    st.builds("{}({})".format, st.sampled_from(["rate", "cron", "at", "CRON", ""]), st.text()),
    st.lists(parts, max_size=8).map(lambda fields: f"cron({' '.join(fields)})"),
    st.lists(parts, min_size=2, max_size=2).map(lambda days: f"cron(0 0 {days[0]} * {days[1]} *)"),
    st.builds("at({})".format, st.datetimes().map(datetime.isoformat)),
    st.builds("rate({} {})".format, parts, st.sampled_from(["day", "days", "week", "Days", ""])),
    st.text(),
)


@given(expressions, zones | st.text(), moments)
@example("at(0001-01-01T00:00:00)", "Asia/Kolkata", datetime(2026, 1, 1, tzinfo=UTC))
@example("at(9999-12-31T23:59:59)", "America/Los_Angeles", datetime(2026, 1, 1, tzinfo=UTC))
def test_any_expression_is_refused_or_works(expression: str, zone: str, moment: datetime) -> None:
    try:
        timetable = parse(expression, zone, moment)
    except InvalidSchedule:
        return
    following, latest = timetable.after(moment), timetable.latest(moment)
    assert following is None or following > moment
    assert latest is None or latest <= moment
