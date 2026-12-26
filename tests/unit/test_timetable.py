"""When schedules run, for dates that the acceptance tests can't wait for."""

from datetime import UTC, datetime, timedelta

import pytest

from minicloud.events import InvalidSchedule
from minicloud.events.timetable import parse

START = datetime(2026, 1, 1, tzinfo=UTC)
LOS_ANGELES = "America/Los_Angeles"


def runs(expression: str, count: int, start: datetime = START, zone: str = "UTC") -> list[str]:
    """The first runs after a moment, without the seconds."""
    timetable = parse(expression, zone, start)
    found: list[str] = []
    moment: datetime | None = start
    while len(found) < count and moment and (moment := timetable.after(moment)):
        found.append(f"{moment:%Y-%m-%d %H:%M}")
    return found


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        # The first four are AWS's own examples.
        ("cron(15 10 ? * 6L *)", ["2026-01-30 10:15", "2026-02-27 10:15"]),
        ("cron(0 9 ? * 3#2 *)", ["2026-01-13 09:00", "2026-02-10 09:00"]),
        # 3 January is a Saturday.
        ("cron(0 9 3W * ? *)", ["2026-01-02 09:00", "2026-02-03 09:00"]),
        (
            "cron(1/10 0 * * ? *)",
            [f"2026-01-01 00:{minute}" for minute in ("01", "11", "21", "31", "41", "51")],
        ),
        # The closest working day to 1 August is in July, and to 31 May in June.
        ("cron(0 9 1W 8 ? *)", ["2026-08-03 09:00"]),
        ("cron(0 9 31W 5-7 ? 2026)", ["2026-05-29 09:00", "2026-07-31 09:00"]),
        ("cron(0 0 L 2 ? *)", ["2026-02-28 00:00", "2027-02-28 00:00", "2028-02-29 00:00"]),
        ("cron(0 0 31 * ? *)", ["2026-01-31 00:00", "2026-03-31 00:00"]),
        # 1 January 2026 is a Thursday.
        ("cron(0 0 ? * L *)", ["2026-01-03 00:00", "2026-01-10 00:00"]),
        ("cron(0 0 ? * 1 *)", ["2026-01-04 00:00"]),
        ("cron(0 0 ? * MON-FRI *)", ["2026-01-02 00:00", "2026-01-05 00:00"]),
        ("cron(0 0 ? 1 5#5 *)", ["2026-01-29 00:00"]),
        ("cron(0 22/1 5 feb,mar ? *)", ["2026-02-05 22:00", "2026-02-05 23:00"]),
        ("cron(0 0 1 1 ? 2030/50)", ["2030-01-01 00:00", "2080-01-01 00:00"]),
        # Never again.
        ("cron(0 0 1 1 ? 2020-2025)", []),
        ("cron(0 0 30 2 ? *)", []),
        ("at(2026-06-01T12:30:00)", ["2026-06-01 12:30"]),
        ("rate(90 minutes)", ["2026-01-01 01:30", "2026-01-01 03:00"]),
        ("rate(1 days)", ["2026-01-02 00:00", "2026-01-03 00:00"]),
    ],
)
def test_runs(expression: str, expected: list[str]) -> None:
    # Those that never end have more.
    assert runs(expression, max(len(expected), 1)) == expected


def test_time_that_the_clock_skips_does_not_run() -> None:
    """AWS: "skips the schedule invocation on that day"."""
    found = runs("cron(30 2 * * ? *)", 2, datetime(2026, 3, 7, tzinfo=UTC), LOS_ANGELES)
    assert found == ["2026-03-07 10:30", "2026-03-09 09:30"]


def test_time_that_happens_twice_runs_the_second_time() -> None:
    """AWS: "runs the schedule only once, at the second", after the shift."""
    found = runs("cron(30 1 * * ? *)", 3, datetime(2026, 10, 31, tzinfo=UTC), LOS_ANGELES)
    assert found == ["2026-10-31 08:30", "2026-11-01 09:30", "2026-11-02 09:30"]


def test_clock_that_is_put_back_past_midnight() -> None:
    """Paraguay did so at midnight. The evening before then happens again."""
    start = datetime(2023, 3, 26, 3, 10, tzinfo=UTC)
    assert runs("cron(30 23 * * ? *)", 2, start, "America/Asuncion") == [
        "2023-03-26 03:30",
        "2023-03-27 03:30",
    ]


def test_days_have_24_hours_in_a_rate() -> None:
    start = datetime(2026, 3, 7, 12, tzinfo=UTC)
    assert runs("rate(1 day)", 2, start, LOS_ANGELES) == ["2026-03-08 12:00", "2026-03-09 12:00"]


@pytest.mark.parametrize("zone", ["UTC", LOS_ANGELES])
@pytest.mark.parametrize(
    "expression",
    ["cron(0/20 1-3 ? * SAT-SAT,SUN *)", "cron(30 1 * * ? *)", "rate(7 hours)"],
)
@pytest.mark.parametrize("month", [3, 11])
def test_latest_is_the_last_of_the_runs_so_far(expression: str, zone: str, month: int) -> None:
    """Both are worked out separately. The clock changes in the period that this covers."""
    start = datetime(2026, month, 1, tzinfo=UTC) - timedelta(days=2)
    timetable = parse(expression, zone, start)
    expected = timetable.latest(start)
    following = timetable.after(start)
    for quarter in range(14 * 96):
        moment = start + timedelta(minutes=15 * quarter)
        while following and following <= moment:
            expected, following = following, timetable.after(following)
        assert timetable.latest(moment) == expected


@pytest.mark.parametrize(
    "expression",
    [
        "cron(0 0 ? * ? *)",
        "cron(0 0 1 * MON *)",
        "cron(5-1 0 * * ? *)",
        "cron(*/0 0 * * ? *)",
        "cron(1- 0 * * ? *)",
        "cron(, 0 * * ? *)",
        "cron(\u0661 0 * * ? *)",
        "cron(0 0 L,1 * ? *)",
        "cron(0 0 LW * ? *)",
        "cron(0 0 * W * ? *)",
        "cron(0 0 ? * 2#6 *)",
        "cron(0 0 ? * MON-FRI#1 *)",
        "cron(0 0 * * ? 1969)",
        "rate(1000000 days)",
        "rate(\u0661 days)",
        "at(0001-01-01T00:00:00)\n",
    ],
)
def test_strange_expression_is_refused(expression: str) -> None:
    with pytest.raises(InvalidSchedule):
        parse(expression, "UTC", START)


@pytest.mark.parametrize("zone", ["", "/etc/passwd", "Europe", "a\0b", "\u00e9"])
def test_strange_time_zone_is_refused(zone: str) -> None:
    with pytest.raises(InvalidSchedule):
        parse("rate(1 day)", zone, START)


@pytest.mark.parametrize("moment", ["0001-01-01T00:00:00", "9999-12-31T23:59:59"])
def test_time_outside_the_calendar_is_refused(moment: str) -> None:
    zone = "Asia/Tokyo" if moment.startswith("0001") else LOS_ANGELES
    with pytest.raises(InvalidSchedule):
        parse(f"at({moment})", zone, START)
