"""Schedules run their functions on time, and survive crashes, backups and upgrades.

SPEC.md: "a schedule created with `boto3` invokes its function on time, continues after a restart,
and stops when deleted. What happens to runs missed while the server was down is documented and
tested."

Reference:
- https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html
- https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-context-attributes.html
- https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-delete.html
- https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-targets-templated.html (role)
- https://docs.aws.amazon.com/lambda/latest/dg/with-eventbridge-scheduler.html

The shortest interval is a minute, so these tests are slow. Each one checks several schedules at
the same time.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest
from mypy_boto3_s3 import S3Client
from mypy_boto3_scheduler import EventBridgeSchedulerClient

if TYPE_CHECKING:
    from conftest import Installation, Record, Server

# Written by the server from milestone 6. It has the function "record", which stores its events in
# the bucket "records", and an event that has failed for the last time.
MILESTONE_6 = Path(__file__).parent / "data" / "milestone-6"

# Long enough for a run that should not happen to be noticed.
SETTLE_SECONDS = 3
MINUTE = timedelta(minutes=1)
# It has no daylight saving, and is 5 hours and 45 minutes ahead of UTC.
KATHMANDU = "Asia/Kathmandu"

FAILING = """
import recording

def handler(event, context):
    recording.record(event)
    raise RuntimeError("no luck")
"""

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(400)]


@pytest.fixture
def records(s3: S3Client) -> str:
    """A bucket for what functions record."""
    name = f"records-{uuid.uuid4().hex}"
    s3.create_bucket(Bucket=name)
    return name


def label(name: str) -> dict[str, str]:
    """An event that says which schedule it came from, and the time that the run was due."""
    return {"schedule": name, "due": "<aws.scheduler.scheduled-time>"}


def due_times(found: list[Record], name: str) -> list[datetime]:
    """When the runs of a schedule were due, in order. An event may arrive more than once."""
    events = [record.event for record in found]
    due = {event["due"] for event in events if event["schedule"] == name}
    assert all(moment.endswith("Z") for moment in due)
    return sorted(datetime.fromisoformat(moment) for moment in due)


def wait_for_runs(
    server: Server, bucket: str, name: str, count: int, within_seconds: float
) -> list[datetime]:
    deadline = time.monotonic() + within_seconds
    while len(due := due_times(server.records(bucket), name)) < count:
        assert time.monotonic() < deadline, f"{len(due)} of {count} runs of {name!r}"
        time.sleep(0.2)
    return due


def assert_on_time(found: list[Record]) -> None:
    """AWS: "invoke their targets with 60 second precision". Starting a container takes longer."""
    for record in found:
        late = record.time - datetime.fromisoformat(record.event["due"]).timestamp()
        assert 0 <= late < 60 + 10


def at(moment: datetime) -> str:
    return f"at({moment:%Y-%m-%dT%H:%M:%S})"


def soon(seconds: float) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=seconds)


# On time


def test_interval_repeats_until_the_schedule_is_deleted_or_disabled(
    server: Server, scheduler: EventBridgeSchedulerClient, records: str
) -> None:
    function = server.deploy_recording(records)
    names = {
        name: server.schedule(function, "rate(1 minute)", label(name))
        for name in ("kept", "deleted", "disabled")
    }
    # AWS: without a start date, it "starts invoking the target immediately".
    for name in names:
        wait_for_runs(server, records, name, 1, within_seconds=60)
    scheduler.delete_schedule(Name=names["deleted"])
    current = scheduler.get_schedule(Name=names["disabled"])
    scheduler.update_schedule(
        Name=names["disabled"],
        ScheduleExpression=current["ScheduleExpression"],
        FlexibleTimeWindow=current["FlexibleTimeWindow"],
        Target=current["Target"],
        State="DISABLED",
    )

    first, second = wait_for_runs(server, records, "kept", 2, within_seconds=130)[:2]
    time.sleep(SETTLE_SECONDS)

    found = server.records(records)
    scheduler.delete_schedule(Name=names["kept"])
    assert second - first == MINUTE
    assert_on_time(found)
    assert len(due_times(found, "deleted")) == 1
    assert len(due_times(found, "disabled")) == 1


def test_set_times_are_in_the_time_zone_of_the_schedule(
    server: Server, scheduler: EventBridgeSchedulerClient, records: str
) -> None:
    function = server.deploy_recording(records)
    # At least 10 seconds away, so that the schedules exist by then.
    due = soon(10).replace(second=0) + MINUTE
    local = due.astimezone(ZoneInfo(KATHMANDU))
    expression = f"cron({local.minute} {local.hour} {local.day} {local.month} ? {local.year})"
    server.schedule(function, expression, label("local"), ScheduleExpressionTimezone=KATHMANDU)
    # The same time in UTC is hours away.
    server.schedule(function, expression, label("elsewhere"))
    weekday = f"{due:%a}".upper()
    server.schedule(function, f"cron({due.minute} {due.hour} ? * {weekday} *)", label("weekday"))
    server.schedule(function, at(local), label("once"), ScheduleExpressionTimezone=KATHMANDU)

    for name in ("local", "weekday", "once"):
        assert wait_for_runs(server, records, name, 1, within_seconds=140) == [due]
    time.sleep(SETTLE_SECONDS)
    found = server.records(records)
    assert_on_time(found)
    assert {record.event["schedule"] for record in found} == {"local", "weekday", "once"}


def test_one_time_schedule_runs_once_and_is_deleted_if_asked(
    server: Server, scheduler: EventBridgeSchedulerClient, records: str
) -> None:
    function = server.deploy_recording(records)
    due = soon(4)
    kept = server.schedule(function, at(due), label("kept"))
    temporary = server.schedule(
        function, at(due), label("temporary"), ActionAfterCompletion="DELETE"
    )

    for name in ("kept", "temporary"):
        assert wait_for_runs(server, records, name, 1, within_seconds=80) == [due]
    time.sleep(SETTLE_SECONDS)

    assert len(server.records(records)) == 2
    assert scheduler.get_schedule(Name=kept)["ScheduleExpression"] == at(due)
    # AWS doesn't say how soon it is deleted.
    deadline = time.monotonic() + 60
    while scheduler.list_schedules(NamePrefix=temporary)["Schedules"]:
        assert time.monotonic() < deadline, "the schedule was not deleted"
        time.sleep(0.5)


def test_one_time_schedule_in_the_past_runs_at_once(server: Server, records: str) -> None:
    """AWS doesn't say what happens, so this is our own rule. See "Decisions made" in SPEC.md."""
    due = soon(-3600)
    server.schedule(server.deploy_recording(records), at(due), label("late"))

    assert wait_for_runs(server, records, "late", 1, within_seconds=30) == [due]
    time.sleep(SETTLE_SECONDS)
    assert len(server.records(records)) == 1


def test_changed_schedule_runs_at_its_new_time(
    server: Server, scheduler: EventBridgeSchedulerClient, records: str
) -> None:
    name = server.schedule(
        server.deploy_recording(records), "at(2099-01-01T00:00:00)", label("changed")
    )
    current = scheduler.get_schedule(Name=name)
    due = soon(4)
    scheduler.update_schedule(
        Name=name,
        ScheduleExpression=at(due),
        FlexibleTimeWindow=current["FlexibleTimeWindow"],
        Target=current["Target"],
    )

    assert wait_for_runs(server, records, "changed", 1, within_seconds=80) == [due]


# What the function is given


def test_without_input_the_function_gets_an_empty_event(
    server: Server, scheduler: EventBridgeSchedulerClient, records: str
) -> None:
    """AWS: "If you don't enter a payload, EventBridge Scheduler uses an empty event"."""
    function = server.deploy_recording(records)
    role = server.create_scheduler_role(function.name)
    scheduler.create_schedule(
        Name=f"schedule-{uuid.uuid4().hex}",
        ScheduleExpression=at(soon(3)),
        FlexibleTimeWindow={"Mode": "OFF"},
        Target={
            "Arn": f"arn:aws:lambda:home-1:000000000000:function:{function.name}",
            "RoleArn": f"arn:aws:iam::000000000000:role/{role}",
        },
    )
    assert server.wait_for_records(records, 1, within_seconds=80)[0].event == {}


# Failures


def test_failing_run_is_retried_and_then_kept(installation: Installation) -> None:
    """The same as for other events. It also shows that keywords in the input are replaced."""
    event = {
        "schedule": "<aws.scheduler.schedule-arn>",
        "execution": "<aws.scheduler.execution-id>",
        "attempt": "attempt <aws.scheduler.attempt-number>",
        "other": "<aws.scheduler.unknown> <b>",
    }
    with installation.run(retry_delay=1) as server:
        server.client().create_bucket(Bucket="records")
        function = server.deploy_recording("records", FAILING)
        name = server.schedule(function, at(soon(3)), event)

        failed = installation.wait_for_failed_event(within_seconds=90)

        given = [record.event for record in server.records("records")]
        assert failed["function"] == function.name
        assert failed["attempts"] == 3
        assert failed["event"] == given[-1]
        assert [entry["attempt"] for entry in given] == ["attempt 1", "attempt 2", "attempt 3"]
        # "The unique ID that EventBridge Scheduler assigns for each attempted invocation"
        assert len({entry["execution"] for entry in given}) == 3
        arn = f"arn:aws:scheduler:home-1:000000000000:schedule/default/{name}"
        assert {entry["schedule"] for entry in given} == {arn}
        assert {entry["other"] for entry in given} == {"<aws.scheduler.unknown> <b>"}


def test_run_that_its_role_does_not_allow_is_kept_as_failed(installation: Installation) -> None:
    """The role is checked for each run, so that taking away a permission has an effect."""
    with installation.run(retry_delay=1) as server:
        server.client().create_bucket(Bucket="records")
        function = server.deploy_recording("records")
        name = server.schedule(function, at(soon(5)), label("refused"))
        role = server.scheduler().get_schedule(Name=name)["Target"]["RoleArn"].split("/")[-1]
        server.iam().delete_role_policy(RoleName=role, PolicyName="policy")

        failed = installation.wait_for_failed_event(within_seconds=90)

        assert failed["function"] == function.name
        assert failed["event"]["schedule"] == "refused"
        assert server.records("records") == []


# Restarts, backups and upgrades


def test_missed_runs_are_made_up_for_once_after_a_restart(installation: Installation) -> None:
    """AWS is never down, so this is our own rule. See "Decisions made" in SPEC.md.

    However many runs a schedule has missed, it runs once as soon as the server is back, for the
    latest of them. Then it goes on as if nothing had happened.
    """
    with installation.run() as server:
        server.client().create_bucket(Bucket="records")
        function = server.deploy_recording("records")
        server.schedule(function, "rate(1 minute)", label("interval"))
        [first] = wait_for_runs(server, "records", "interval", 1, within_seconds=60)
        once = first + timedelta(seconds=45)
        deleted = server.schedule(function, at(once), label("deleted"))
        server.scheduler().delete_schedule(Name=deleted)
        server.schedule(function, at(once), label("disabled"), State="DISABLED")
        # It is killed as soon as the last request is acknowledged.
        server.schedule(function, at(once), label("once"))
        server.kill()
    assert datetime.now(UTC) < once

    # It misses two runs of the interval.
    time.sleep((first + 2 * MINUTE + timedelta(seconds=5) - datetime.now(UTC)).total_seconds())
    with installation.run() as server:
        missed = wait_for_runs(server, "records", "interval", 2, within_seconds=20)
        assert missed == [first, first + 2 * MINUTE]
        assert wait_for_runs(server, "records", "once", 1, within_seconds=20) == [once]

        due = wait_for_runs(server, "records", "interval", 3, within_seconds=130)
        assert due == [first, first + 2 * MINUTE, first + 3 * MINUTE]
        found = server.records("records")
        assert due_times(found, "once") == [once]
        assert {record.event["schedule"] for record in found} == {"interval", "once"}
    assert installation.failed_events() == []


def test_schedules_are_in_a_backup(installation: Installation, tmp_path: Path) -> None:
    command = [sys.executable, "-m", "minicloud"]
    backup, data_dir = tmp_path / "backup", tmp_path / "restored"
    with installation.run() as server:
        server.client().create_bucket(Bucket="records")
        due = soon(8)
        name = server.schedule(server.deploy_recording("records"), at(due), label("once"))
        original: Any = server.scheduler().get_schedule(Name=name)
        subprocess.run(
            [*command, "backup", "--data-dir", installation.data_dir, backup], check=True
        )
        assert datetime.now(UTC) < due, "the backup took too long for this test"
    subprocess.run([*command, "restore", "--data-dir", data_dir, backup], check=True)

    with type(installation)(data_dir, tmp_path / "restored.log").run() as server:
        restored: Any = server.scheduler().get_schedule(Name=name)
        del original["ResponseMetadata"], restored["ResponseMetadata"]
        assert restored == original
        assert wait_for_runs(server, "records", "once", 1, within_seconds=80) == [due]


def test_data_from_milestone_6_is_kept(installation: Installation) -> None:
    shutil.copytree(MILESTONE_6, installation.data_dir, dirs_exist_ok=True)
    before = installation.failed_events()
    assert [event["function"] for event in before] == ["broken"]

    with installation.run() as server:
        s3 = server.client()
        assert (
            s3.get_object(Bucket="uploads", Key="old")["Body"].read() == b"written by milestone 6"
        )
        assert server.scheduler().list_schedules()["Schedules"] == []
        role = server.create_scheduler_role("record")
        server.scheduler().create_schedule(
            Name="new",
            ScheduleExpression="at(2099-01-01T00:00:00)",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": "arn:aws:lambda:home-1:000000000000:function:record",
                "RoleArn": f"arn:aws:iam::000000000000:role/{role}",
                "Input": '"from a schedule"',
            },
        )

    # Now the directory has already been upgraded.
    with installation.run() as server:
        current = server.scheduler().get_schedule(Name="new")
        server.scheduler().update_schedule(
            Name="new",
            ScheduleExpression=at(soon(3)),
            FlexibleTimeWindow=current["FlexibleTimeWindow"],
            Target=current["Target"],
        )
        found = server.wait_for_records("records", 1, within_seconds=80)
        assert found[0].event == "from a schedule"
    assert installation.failed_events() == before
