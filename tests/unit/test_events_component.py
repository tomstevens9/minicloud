"""The events component on its own, for failures that the acceptance tests can't easily cause.

Nothing here runs a container: the test decides how each invocation ends.
"""

import asyncio
import errno
import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import pytest
from idle_services import make_services

from minicloud import events, storage
from minicloud.__main__ import main
from minicloud.databases import Databases
from minicloud.events import EventNotFound, Events, failed_events
from minicloud.events.queue import NewEvent, Queue, QueuedEvent
from minicloud.functions import Functions, FunctionsUnavailable, Outcome
from minicloud.identity import AccessKey, Identity
from minicloud.parameters import Parameters
from minicloud.registry import Registry
from minicloud.storage import (
    Notification,
    ObjectCreated,
    ObjectNotFound,
    ObjectProperties,
    Storage,
)

type Files = Mapping[str, tuple[Path, int]]

SUCCESS = Outcome(b"null", False, b"")
FAILURE = Outcome(b'{"errorType": "E", "errorMessage": "why"}', True, b"the log")


class FakeFunctions(Functions):
    """Notes every invocation, and ends it as the test says."""

    def __init__(self, directory: Path, identity: Identity, max_running: int = 10) -> None:
        super().__init__(
            directory,
            identity,
            "home-1",
            directory / "api",
            directory / "databases",
            0,
            max_running,
        )
        self.keys: list[str] = []
        self.finish: Callable[[], Awaitable[Outcome]] = self.succeed

    async def succeed(self) -> Outcome:
        return SUCCESS

    async def _invoke(self, name: str, arn: str, event: bytes, request_id: str) -> Outcome:
        assert name == "function"
        assert arn == "arn:aws:lambda:home-1:000000000000:function:function"
        assert request_id
        self.keys.append(json.loads(event)["Records"][0]["s3"]["object"]["key"])
        return await self.finish()


class Setup:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.identity = Identity(AccessKey("admin", "secret"), directory / "identity")
        self.storage = Storage(directory / "storage")
        self.storage.create_bucket("bucket")
        self.storage.set_notifications("bucket", [Notification("id", "function")])
        self.functions = FakeFunctions(directory / "functions", self.identity, max_running=2)

    def put(self, *keys: str) -> None:
        for key in keys:
            with self.storage.create_upload("bucket", key, ObjectProperties("a/b")) as upload:
                upload.commit()

    def events(self, retry_delay: float = 0.01) -> Events:
        return Events(
            self.directory / "events",
            self.identity,
            self.storage,
            self.functions,
            "home-1",
            retry_delay,
        )

    def queued(self) -> list[QueuedEvent]:
        """What is still to be delivered now, or as soon as a server starts."""
        queue = Queue.in_directory(self.directory / "events")
        try:
            return queue.due(100)[0]
        finally:
            queue.close()

    def run(self, until: Callable[[], bool], retry_delay: float = 0.01) -> None:
        """Deliver events until something is true, and then stop normally."""

        async def deliver() -> None:
            events = self.events(retry_delay)
            events.start()
            try:
                async with asyncio.timeout(10):
                    while not until():
                        await asyncio.sleep(0.005)
            finally:
                await events.stop()
                events.close()

        asyncio.run(deliver())


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Setup]:
    setup = Setup(tmp_path)
    yield setup
    setup.functions.close()
    setup.storage.close()
    setup.identity.close()


def test_no_more_run_at_once_than_may(setup: Setup) -> None:
    running, most, finished = 0, 0, 0

    async def finish() -> Outcome:
        nonlocal running, most, finished
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        finished += 1
        return SUCCESS

    setup.functions.finish = finish
    keys = [f"key-{number}" for number in range(9)]
    setup.put(*keys)
    setup.run(lambda: finished == 9)

    assert most == 2
    assert sorted(setup.functions.keys) == keys


@pytest.mark.parametrize(
    "problem",
    [
        FunctionsUnavailable("Podman is not installed"),
        OSError(errno.ENOSPC, "No space left on device"),
        sqlite3.OperationalError("database is locked"),
    ],
)
def test_problem_with_the_machine_does_not_use_up_the_attempts(
    setup: Setup, problem: Exception
) -> None:
    outcomes = iter([False] * 5)

    async def finish() -> Outcome:
        if next(outcomes, True):
            return SUCCESS
        raise problem

    setup.functions.finish = finish
    setup.put("key")
    setup.run(lambda: len(setup.functions.keys) == 6)

    assert failed_events(setup.directory / "events") == []


def test_interrupted_attempt_does_not_count(setup: Setup) -> None:
    async def finish() -> Outcome:
        await asyncio.sleep(60)
        return SUCCESS

    setup.functions.finish = finish
    setup.put("key")
    setup.run(lambda: bool(setup.functions.keys))

    [event] = setup.queued()
    assert event.attempts == 0


def test_event_copied_before_a_crash_is_not_duplicated(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The crash comes after it reached the queue, and before storage forgot it."""
    crashed = False

    def crash(_: object) -> None:
        nonlocal crashed
        crashed = True
        raise OSError

    async def never_finish() -> Outcome:
        await asyncio.sleep(60)
        return SUCCESS

    setup.functions.finish = never_finish
    setup.put("key")
    with monkeypatch.context() as patch:
        patch.setattr(setup.storage, "discard_events", crash)
        setup.run(lambda: crashed)
    assert len(setup.queued()) == 1
    assert len(setup.storage.pending_events(10)) == 1

    setup.functions.keys.clear()
    setup.functions.finish = setup.functions.succeed
    setup.run(lambda: bool(setup.functions.keys))
    assert setup.functions.keys == ["key"]
    assert setup.storage.pending_events(10) == []


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b'{"errorType": "E", "errorMessage": "why"}', "E: why"),
        # Half of a character, which a function can put in its error but SQLite can't store.
        (rb'{"errorType": "E", "errorMessage": "\ud800"}', "E: ?"),
        (b"[]", "Unknown"),
    ],
)
def test_last_failure_is_described(setup: Setup, payload: bytes, expected: str) -> None:
    async def finish() -> Outcome:
        return Outcome(payload, True, b"the log \xff")

    setup.functions.finish = finish
    setup.put("key")
    setup.run(lambda: bool(failed_events(setup.directory / "events")))

    [event] = failed_events(setup.directory / "events")
    assert (event.attempts, event.error, event.log) == (3, expected, "the log \ufffd")
    assert event.queued_at <= event.failed_at


def test_upload_after_the_server_has_stopped_is_not_lost(setup: Setup) -> None:
    """A request can still be finishing. If waking the queue failed, the object would be deleted."""
    setup.run(lambda: True)
    setup.put("late")
    assert setup.storage.get_object_info("bucket", "late").size == 0

    setup.run(lambda: bool(setup.functions.keys))
    assert setup.functions.keys == ["late"]


def test_waiting_events_do_not_hide_new_ones(setup: Setup) -> None:
    """Events that wait for another attempt don't take up the places of those that can run."""

    async def fail() -> Outcome:
        return FAILURE

    setup.functions.finish = fail
    setup.put("a", "b", "c")
    # Until the failures are stored too. An interrupted attempt would be made again.
    setup.run(lambda: len(setup.functions.keys) == 3 and setup.queued() == [], retry_delay=60)
    setup.put("d")
    setup.run(lambda: "d" in setup.functions.keys, retry_delay=60)
    assert setup.functions.keys == ["a", "b", "c", "d"]


def test_event_that_finishes_while_the_queue_is_read_is_not_repeated(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dispatcher then has a list in which the event is still due."""
    release = threading.Event()
    removed = threading.Event()

    async def finish() -> Outcome:
        if setup.functions.keys == ["slow"]:
            while not release.is_set():
                await asyncio.sleep(0.001)
        return SUCCESS

    due, remove = Queue.due, Queue.remove

    def slow_due(queue: Queue, limit: int) -> tuple[list[QueuedEvent], float | None]:
        found = due(queue, limit)
        if setup.functions.keys == ["slow"] and not release.is_set():
            release.set()
            removed.wait(5)
            # Let the delivery end too.
            time.sleep(0.05)
        return found

    def noted_remove(queue: Queue, event_id: str) -> None:
        remove(queue, event_id)
        removed.set()

    monkeypatch.setattr(Queue, "due", slow_due)
    monkeypatch.setattr(Queue, "remove", noted_remove)
    setup.functions.finish = finish
    setup.put("slow")

    uploaded = False

    def until() -> bool:
        nonlocal uploaded
        if setup.functions.keys == ["slow"] and not uploaded:
            # Makes the dispatcher read the queue again. Only once: each upload is an event.
            uploaded = True
            setup.put("next")
        return "next" in setup.functions.keys

    setup.run(until)
    assert setup.functions.keys == ["slow", "next"]


def test_events_are_delivered_while_uploads_continue(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is always another event by the time that the last ones have been moved."""
    most, uploads = 200, 0
    pending_events = setup.storage.pending_events

    def upload_first(limit: int) -> list[ObjectCreated]:
        nonlocal uploads
        if uploads < most:
            uploads += 1
            setup.put(f"key-{uploads}")
        return pending_events(limit)

    monkeypatch.setattr(setup.storage, "pending_events", upload_first)
    uploads_before_the_first = []

    async def finish() -> Outcome:
        uploads_before_the_first.append(uploads)
        return SUCCESS

    setup.functions.finish = finish
    setup.run(lambda: bool(uploads_before_the_first))
    assert uploads_before_the_first[0] < most


@pytest.mark.parametrize(
    ("method", "outcome", "attempts"), [("remove", SUCCESS, 1), ("record_failure", FAILURE, 3)]
)
def test_function_is_not_repeated_because_its_result_could_not_be_stored(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, method: str, outcome: Outcome, attempts: int
) -> None:
    monkeypatch.setattr("minicloud.events.service._PAUSE_AFTER_ERROR", 0.01)
    problems, stored = 5, 0
    original = getattr(Queue, method)

    def full(*arguments: object) -> None:
        nonlocal problems, stored
        if problems:
            problems -= 1
            raise sqlite3.OperationalError("database or disk is full")
        original(*arguments)
        stored += 1

    async def finish() -> Outcome:
        return outcome

    monkeypatch.setattr(Queue, method, full)
    setup.functions.finish = finish
    setup.put("key")
    setup.run(lambda: stored == attempts)
    assert setup.functions.keys == ["key"] * attempts


def test_backlog_does_not_hurry_a_machine_that_cannot_run_functions(setup: Setup) -> None:
    """Otherwise every waiting event would try Podman, and write to the log, in one go."""

    async def finish() -> Outcome:
        raise FunctionsUnavailable("Podman is not installed")

    setup.functions.finish = finish
    setup.put(*(f"key-{number}" for number in range(10)))
    started = time.monotonic()
    setup.run(lambda: time.monotonic() > started + 0.5, retry_delay=60)
    assert len(setup.functions.keys) == 2


def test_retry_that_becomes_due_while_the_queue_is_read_is_not_missed(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Here each look at the clock comes 20 ms after the last, so a retry after 30 ms becomes due
    between two of them. The next look would otherwise be a minute later."""
    now = 1_000_000

    def clock(later: float = 0) -> int:
        nonlocal now
        now += 20
        return now + int(later * 1000)

    async def fail() -> Outcome:
        return FAILURE

    monkeypatch.setattr("minicloud.events.queue._now", clock)
    setup.functions.finish = fail
    setup.put("key")
    setup.run(lambda: len(setup.functions.keys) == 2, retry_delay=0.03)


def test_storage_that_cannot_forget_events_does_not_stop_or_repeat_them(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("minicloud.events.service._PAUSE_AFTER_ERROR", 0.01)
    refused = 0

    def refuse(_: object) -> None:
        nonlocal refused
        refused += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(setup.storage, "discard_events", refuse)
    setup.put("a", "b")
    enough: list[int] = []

    def until() -> bool:
        if not enough and {"a", "b"} <= set(setup.functions.keys):
            enough.append(refused + 5)
        return bool(enough) and refused >= enough[0]

    setup.run(until)
    assert sorted(setup.functions.keys) == ["a", "b"]


def test_backup_has_exactly_the_events_of_the_objects_in_it(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One event moves to the queue, and another object is uploaded, between the copies of the two
    databases. The first event must not be lost, and the second belongs to a missing object."""

    async def never_finish() -> Outcome:
        await asyncio.sleep(60)
        return SUCCESS

    setup.functions.finish = never_finish
    setup.events().close()
    # A backup expects every component to have been used.
    Databases(setup.directory / "databases", tmp_path / "sockets", "home-1").close()
    with closing(Parameters(setup.directory / "parameters", "home-1")) as parameters:
        make_services(setup.directory, setup.identity, parameters).close()
    Registry(setup.directory / "registry", "home-1", "127.0.0.1:9000").close()
    setup.put("early")
    copied = 0

    def then_upload(
        snapshot: Callable[..., AbstractContextManager[Files]],
    ) -> Callable[..., AbstractContextManager[Files]]:
        @contextmanager
        def wrapped(*arguments: Any) -> Iterator[Files]:
            nonlocal copied
            with snapshot(*arguments) as files:
                copied += 1
                if copied == 1:
                    setup.put("later")
                    setup.run(lambda: setup.storage.pending_events(1) == [])
                yield files

        return wrapped

    monkeypatch.setattr(storage, "snapshot", then_upload(storage.snapshot))
    monkeypatch.setattr(events, "snapshot", then_upload(events.snapshot))
    # The command changes it for the whole process.
    monkeypatch.setattr(os, "umask", lambda _: 0)
    backup, restored = tmp_path / "backup", tmp_path / "restored"
    for command, directory in (("backup", setup.directory), ("restore", restored)):
        monkeypatch.setattr(
            sys, "argv", ["minicloud", command, "--data-dir", str(directory), str(backup)]
        )
        main()

    with closing(Storage(restored / "storage")) as objects:
        assert objects.get_object_info("bucket", "early").size == 0
        with pytest.raises(ObjectNotFound):
            objects.get_object_info("bucket", "later")
        waiting = [event.key for event in objects.pending_events(10)]
    with closing(Queue.in_directory(restored / "events")) as queue:
        queued, _ = queue.due(10)
    waiting += [json.loads(event.payload)["Records"][0]["s3"]["object"]["key"] for event in queued]
    assert set(waiting) == {"early"}


def test_only_schedules_have_keywords(setup: Setup) -> None:
    """The name of an object may look like one."""
    key = "<aws.scheduler.attempt-number>"
    setup.functions.finish = lambda: asyncio.sleep(0, FAILURE)
    setup.put(key)
    setup.run(lambda: bool(failed_events(setup.directory / "events")))
    assert setup.functions.keys == [quote_plus(key)] * 3


def test_only_failed_events_can_be_retried_or_deleted(setup: Setup) -> None:
    """Otherwise, one that is waiting could lose its count of attempts, or disappear."""
    queue = Queue.in_directory(setup.directory / "events")
    queue.add([NewEvent(name, 1, "function", "{}") for name in ("waiting", "failed")])
    queue.record_failure("waiting", "error", "log", 60, "{}")
    for _ in range(3):
        queue.record_failure("failed", "error", "log", None, "{}")

    for name in ("waiting", "missing"):
        for change in (queue.retry, queue.delete_failed, queue.get_failed):
            with pytest.raises(EventNotFound):
                change(name)

    assert queue.due(10)[0] == []
    queue.retry("failed")
    [event] = queue.due(10)[0]
    assert (event.id, event.attempts) == ("failed", 0)
    assert queue.failed() == []
    queue.close()


def test_retried_event_does_not_wait_for_the_next_look_at_the_queue(setup: Setup) -> None:
    setup.functions.finish = lambda: asyncio.sleep(0, FAILURE)
    setup.put("key")

    async def deliver() -> None:
        events = setup.events()
        events.start()
        async with asyncio.timeout(10):
            while not (failed := events.failed(limit=1)):
                await asyncio.sleep(0.01)
            setup.functions.finish = setup.functions.succeed
            # From another thread, as in the console.
            await asyncio.to_thread(events.retry, failed[0].id)
            while len(setup.functions.keys) < 4:
                await asyncio.sleep(0.01)
        await events.stop()
        events.close()

    asyncio.run(deliver())
    assert setup.functions.keys == ["key"] * 4
