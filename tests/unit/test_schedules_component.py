"""Schedules and their runs on their own, with a clock that the test sets."""

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from minicloud.events import ScheduleNotFound, Schedules, ScheduleSettings
from minicloud.events.queue import NewEvent, Queue
from minicloud.events.snapshot import snapshot

START = datetime(2026, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
SETTINGS = ScheduleSettings(
    expression="rate(1 minute)",
    time_zone="UTC",
    function="function",
    role="role",
    input='"<aws.scheduler.scheduled-time>"',
    description="",
    enabled=True,
    delete_when_finished=False,
)


class Setup:
    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.directory = directory
        self.now = START
        self.queue = Queue.in_directory(directory)
        self.schedules = Schedules(self.queue.database, "home-1")
        self.problems: list[str] = []
        monkeypatch.setattr("minicloud.events.schedules._now", lambda: self.now)

    def create(self, name: str = "name", **changes: Any) -> ScheduleSettings:
        settings = replace(SETTINGS, **changes)
        self.schedules.create(name, settings, "token")
        return settings

    def run_at(self, moment: datetime) -> list[str]:
        """The times of the runs that are queued then."""
        self.now = moment
        before = {event.id for event in self.queue.due(100)[0]}
        self.schedules.queue_due(lambda name, _: self.problems.append(name))
        return [
            json.loads(event.payload) for event in self.queue.due(100)[0] if event.id not in before
        ]


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    setup = Setup(tmp_path, monkeypatch)
    yield setup
    setup.queue.close()


def test_only_the_latest_missed_run_is_queued(setup: Setup) -> None:
    setup.create()
    assert setup.run_at(START) == ["2026-01-01T00:00:00Z"]
    assert setup.run_at(START + 0.9 * MINUTE) == []
    assert setup.run_at(START + 7.5 * MINUTE) == ["2026-01-01T00:07:00Z"]
    assert setup.run_at(START + 7.6 * MINUTE) == []
    assert setup.run_at(START + 8 * MINUTE) == ["2026-01-01T00:08:00Z"]


def test_clock_that_is_put_back_repeats_nothing(setup: Setup) -> None:
    setup.create()
    setup.run_at(START + 5 * MINUTE)
    assert setup.run_at(START + 2 * MINUTE) == []
    assert setup.run_at(START + 6 * MINUTE) == ["2026-01-01T00:06:00Z"]


def test_schedule_that_was_disabled_goes_on_without_what_it_missed(setup: Setup) -> None:
    settings = setup.create()
    setup.run_at(START)
    setup.schedules.update("name", replace(settings, enabled=False))
    assert setup.run_at(START + 5.5 * MINUTE) == []
    setup.schedules.update("name", settings)
    assert setup.run_at(START + 5.6 * MINUTE) == []
    assert setup.run_at(START + 6 * MINUTE) == ["2026-01-01T00:06:00Z"]


def test_schedule_created_disabled_starts_when_it_is_enabled(setup: Setup) -> None:
    settings = setup.create(enabled=False)
    assert setup.run_at(START + 5.5 * MINUTE) == []
    setup.schedules.update("name", replace(settings, enabled=True))
    assert setup.run_at(START + 5.5 * MINUTE) == ["2026-01-01T00:05:30Z"]
    assert setup.run_at(START + 6.5 * MINUTE) == ["2026-01-01T00:06:30Z"]


def test_other_changes_neither_repeat_nor_delay_a_run(setup: Setup) -> None:
    once = setup.create("once", expression="at(2026-01-01T00:01:00)")
    often = setup.create("often", expression="rate(2 minutes)")
    setup.run_at(START + 1 * MINUTE)
    for name, settings in (("once", once), ("often", often)):
        setup.schedules.update(name, replace(settings, description="new"))
    assert setup.run_at(START + 1.5 * MINUTE) == []
    assert setup.run_at(START + 2 * MINUTE) == ["2026-01-01T00:02:00Z"]


def test_finished_schedule_runs_again_at_a_new_time(setup: Setup) -> None:
    settings = setup.create(expression="at(2026-01-01T00:01:00)")
    setup.run_at(START + MINUTE)
    setup.schedules.update("name", replace(settings, expression="at(2026-01-01T00:03:00)"))
    assert setup.run_at(START + 3 * MINUTE) == ["2026-01-01T00:03:00Z"]


def test_recurring_schedule_is_deleted_after_its_last_run(setup: Setup) -> None:
    setup.create(expression="cron(0 0 1,2 1 ? 2026)", delete_when_finished=True)
    assert len(setup.run_at(START + timedelta(days=1))) == 1
    with pytest.raises(ScheduleNotFound):
        setup.schedules.get("name")


def test_schedule_whose_time_zone_is_gone_does_not_stop_others(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup.create("broken", expression="cron(0 * * * ? *)", time_zone="Europe/London")
    setup.create("good")
    with monkeypatch.context() as patch:

        def missing(name: str) -> None:
            raise KeyError(name)

        patch.setattr("minicloud.events.timetable.ZoneInfo", missing)
        assert setup.run_at(START + 60 * MINUTE) == ["2026-01-01T01:00:00Z"]
        assert setup.problems == ["broken"]
    # It makes up for the run once its time zone is back.
    setup.schedules.delete("good")
    assert setup.run_at(START + 62 * MINUTE) == ["2026-01-01T01:00:00Z"]


def test_backup_has_the_runs_that_are_waiting(setup: Setup, tmp_path: Path) -> None:
    """Unlike events of objects, they don't depend on what the copy of storage has."""
    setup.create()
    setup.run_at(START)
    setup.queue.add([NewEvent("newer", 8, "function", "{}")])
    (tmp_path / "copy").mkdir()
    with (
        snapshot(setup.directory, tmp_path / "copy", newest_event=7),
        closing(Queue.in_directory(tmp_path / "copy")) as queue,
    ):
        assert [event.role for event in queue.due(10)[0]] == ["role"]
