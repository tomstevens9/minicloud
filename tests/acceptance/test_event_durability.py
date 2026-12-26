"""Events and notification settings survive crashes, backups and upgrades.

SPEC.md: "The event is recorded durably with the object write, then delivered at least once", and
"an event queued before the server is killed is delivered after it restarts". The rest comes from
its "Requirements for every milestone".
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from conftest import Installation

# Written by the server from milestone 5. It has the object "old" in the bucket "photos", and the
# function "copy", which copies the objects in an event from there to the bucket "copies". That
# bucket doesn't exist yet.
MILESTONE_5 = Path(__file__).parent / "data" / "milestone-5"
COPY = "arn:aws:lambda:home-1:000000000000:function:copy"

# Waits in the middle of the first invocation, until the test kills the server.
INTERRUPTED = """
import time
import recording

def handler(event, context):
    if recording.record(event, "started") == 1:
        time.sleep(30)
    recording.record(event, "finished")
"""
FAILING = """
import recording

def handler(event, context):
    recording.record(event)
    raise RuntimeError("no luck")
"""

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(300)]


def test_queued_event_is_delivered_after_the_server_was_killed(installation: Installation) -> None:
    with installation.run(max_functions=1) as server:
        s3 = server.client()
        for name in ("uploads", "records", "waiting"):
            s3.create_bucket(Bucket=name)
        server.notify("uploads", server.deploy_recording("records"))
        # While this one runs, the event has to stay in the queue.
        with server.deploy_waiting("waiting").start("waiting"):
            s3.put_object(Bucket="uploads", Key="key", Body=b"")
            assert server.records("records") == []
            server.kill()

    with installation.run() as server:
        assert server.wait_for_records("records", 1)[0].key == "key"


def test_no_event_is_lost_when_the_server_is_killed_after_an_upload(
    installation: Installation,
) -> None:
    """It is killed as soon as the last upload is acknowledged."""
    keys = {f"key-{number}" for number in range(5)}
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="uploads")
        s3.create_bucket(Bucket="records")
        server.notify("uploads", server.deploy_recording("records"))
        for key in keys:
            s3.put_object(Bucket="uploads", Key=key, Body=b"")
        server.kill()

    with installation.run() as server:
        deadline = time.monotonic() + 30
        while {record.key for record in server.records("records")} != keys:
            assert time.monotonic() < deadline, "an event was lost"
            time.sleep(0.2)


def test_interrupted_invocation_is_run_again(installation: Installation) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="uploads")
        s3.create_bucket(Bucket="records")
        server.notify("uploads", server.deploy_recording("records", INTERRUPTED))
        s3.put_object(Bucket="uploads", Key="key", Body=b"")
        server.wait_for_records("records", 1)
        server.kill()

    with installation.run() as server:
        found = server.wait_for_records("records", 3)
        assert [record.note for record in found] == ["started", "started", "finished"]
        assert found[0].event == found[1].event == found[2].event
    assert installation.failed_events() == []


def test_failed_attempts_are_remembered_after_a_crash(installation: Installation) -> None:
    """Otherwise, an event that always fails could be retried for ever."""
    with installation.run(retry_delay=3) as server:
        s3 = server.client()
        s3.create_bucket(Bucket="uploads")
        s3.create_bucket(Bucket="records")
        server.notify("uploads", server.deploy_recording("records", FAILING))
        s3.put_object(Bucket="uploads", Key="key", Body=b"")
        # By the second attempt, the first has certainly been counted.
        server.wait_for_records("records", 2)
        server.kill()

    with installation.run(retry_delay=3) as server:
        assert installation.wait_for_failed_event()["attempts"] == 3
        # The second attempt may have been interrupted, in which case it doesn't count.
        assert len(server.records("records")) in (3, 4)


def test_notifications_and_events_are_in_a_backup(
    installation: Installation, tmp_path: Path
) -> None:
    command = [sys.executable, "-m", "minicloud"]
    backup, data_dir = tmp_path / "backup", tmp_path / "restored"
    with installation.run(max_functions=1) as server:
        s3 = server.client()
        for name in ("uploads", "records", "waiting"):
            s3.create_bucket(Bucket=name)
        server.notify("uploads", server.deploy_recording("records"), prefix="a")
        original = s3.get_bucket_notification_configuration(Bucket="uploads")
        with server.deploy_waiting("waiting").start("waiting") as invocation:
            s3.put_object(Bucket="uploads", Key="a-queued", Body=b"")
            subprocess.run(
                [*command, "backup", "--data-dir", installation.data_dir, backup], check=True
            )
            invocation.finish()
    subprocess.run([*command, "restore", "--data-dir", data_dir, backup], check=True)

    with type(installation)(data_dir, tmp_path / "restored.log").run() as server:
        s3 = server.client()
        restored = s3.get_bucket_notification_configuration(Bucket="uploads")
        assert restored["LambdaFunctionConfigurations"] == original["LambdaFunctionConfigurations"]
        assert server.wait_for_records("records", 1)[0].key == "a-queued"
        s3.put_object(Bucket="uploads", Key="a-new", Body=b"")
        server.wait_for_records("records", 2)
        assert {record.key for record in server.records("records")} == {"a-queued", "a-new"}


def test_data_from_milestone_5_is_kept(installation: Installation) -> None:
    shutil.copytree(MILESTONE_5, installation.data_dir, dirs_exist_ok=True)

    with installation.run() as server:
        s3 = server.client()
        assert "LambdaFunctionConfigurations" not in s3.get_bucket_notification_configuration(
            Bucket="photos"
        )
        assert s3.get_object(Bucket="photos", Key="old")["Body"].read() == b"written by milestone 5"
        s3.create_bucket(Bucket="copies")
        s3.put_bucket_notification_configuration(
            Bucket="photos",
            NotificationConfiguration={
                "LambdaFunctionConfigurations": [
                    {"LambdaFunctionArn": COPY, "Events": ["s3:ObjectCreated:*"]}
                ]
            },
        )

    # Now the directory has already been upgraded.
    with installation.run() as server:
        s3 = server.client()
        s3.put_object(Bucket="photos", Key="new", Body=b"written by milestone 6")
        s3.get_waiter("object_exists").wait(
            Bucket="copies", Key="new", WaiterConfig={"Delay": 1, "MaxAttempts": 30}
        )
        copy = s3.get_object(Bucket="copies", Key="new")["Body"].read()
        assert copy == b"written by milestone 6"
