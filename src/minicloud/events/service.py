"""Takes events from the storage component and from schedules, and runs their functions.

An event is always in at least one of two databases. Storage records it together with the object.
This component copies it to its own queue, and only then does storage forget it. It leaves the
queue when its function has succeeded. After a crash, the worst that can happen is that a function
runs again for the same event.
"""

import asyncio
import json
import logging
import sqlite3
import time
import traceback
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from minicloud.events.keywords import fill_in_attempt
from minicloud.events.message import object_created
from minicloud.events.queue import FailedEvent, NewEvent, Queue, QueuedEvent
from minicloud.events.schedules import Schedules
from minicloud.functions import Functions, FunctionsError, FunctionsUnavailable, Outcome
from minicloud.identity import Identity, Service
from minicloud.storage import Storage

_log = logging.getLogger("minicloud.events")

_MAX_ATTEMPTS = 3
_BATCH = 100
_MAX_ERROR = 1000
# The queue is looked at this often even if nothing seems to be due, in case the clock is changed.
_MAX_PAUSE = 60
_PAUSE_AFTER_ERROR = 5


class _NotAllowed(Exception):
    """A schedule's role doesn't allow its run."""


class Events:
    def __init__(
        self,
        directory: Path,
        identity: Identity,
        storage: Storage,
        functions: Functions,
        region: str,
        retry_delay: float = 60,
    ) -> None:
        """The second attempt comes `retry_delay` seconds after the first fails, and the third
        after twice as long again."""
        self._queue = Queue.in_directory(directory)
        self.schedules = Schedules(self._queue.database, region)
        self._identity = identity
        self._storage = storage
        self._functions = functions
        self._region = region
        self._retry_delay = retry_delay
        self._wake = asyncio.Event()
        self._announce: Callable[[], None] = lambda: None
        self._dispatcher: asyncio.Task[None] | None = None
        # By the ID of the event that each is delivering.
        self._deliveries: dict[str, asyncio.Task[None]] = {}
        # The IDs of events that are in the queue, or have left it, but storage may still have.
        self._moved: set[str] = set()
        # No function is started before this, by the monotonic clock.
        self._resume_at = 0.0

    def close(self) -> None:
        self._queue.close()

    def check(self) -> None:
        """Raise an exception unless this component can work."""
        self._queue.check()

    def failed(self, *, after: int = 0, limit: int) -> list[FailedEvent]:
        """Events that there will be no more attempts to deliver, oldest first.

        They start after the event with the position `after`.
        """
        return self._queue.failed(after=after, limit=limit)

    def get_failed(self, event_id: str) -> FailedEvent:
        return self._queue.get_failed(event_id)

    def retry(self, event_id: str) -> None:
        """Deliver a failed event as if it were new, with the same number of attempts."""
        self._queue.retry(event_id)
        self._announce()

    def delete_failed(self, event_id: str) -> None:
        self._queue.delete_failed(event_id)

    def start(self) -> None:
        """Deliver events until told to stop. The API must be ready for functions to use."""
        loop = asyncio.get_running_loop()

        def announce() -> None:
            # An upload may finish after the loop has closed. The next start finds its event.
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._wake.set)

        self._announce = announce
        self._storage.announce_events(announce)
        self.schedules.announce_changes(announce)
        self._dispatcher = asyncio.create_task(self._dispatch())

    async def stop(self) -> None:
        """Stop the functions that are running for events. The next start runs them again."""
        if self._dispatcher is None:
            return
        tasks = [self._dispatcher]
        self._dispatcher.cancel()
        await asyncio.wait(tasks)
        deliveries = list(self._deliveries.values())
        for task in deliveries:
            task.cancel()
        if deliveries:
            await asyncio.wait(deliveries)

    async def _dispatch(self) -> None:
        while True:
            self._wake.clear()
            # Taking turns, so that neither endless uploads nor a problem in storage stops events
            # that are in the queue already.
            pause = min(
                [
                    await self._or_pause(step)
                    for step in (self._queue_schedules, self._collect, self._start_deliveries)
                ]
            )
            with suppress(TimeoutError):
                async with asyncio.timeout(pause):
                    await self._wake.wait()

    async def _or_pause(self, step: Callable[[], Awaitable[float]]) -> float:
        """How long to wait after a step of the dispatcher, which an error doesn't stop."""
        try:
            return await step()
        except Exception:  # noqa: BLE001
            # Nothing starts the dispatcher again, so no more events would be delivered.
            _write_log(exception=traceback.format_exc())
            return _PAUSE_AFTER_ERROR

    async def _queue_schedules(self) -> float:
        """Queue the runs of schedules that are due. Return how long it is until the next."""
        seconds = await run_in_threadpool(
            self.schedules.queue_due,
            lambda name, problem: _write_log(schedule=name, exception=problem),
        )
        return _MAX_PAUSE if seconds is None else min(seconds, _MAX_PAUSE)

    async def _collect(self) -> float:
        """Move some new events from storage to the queue. Return how long to wait before more."""
        return 0 if await run_in_threadpool(self._move) == _BATCH else _MAX_PAUSE

    def _move(self) -> int:
        events = self._storage.pending_events(_BATCH)
        if events:
            self._queue.add(
                NewEvent(
                    event.id, event.number, event.function, object_created(event, self._region)
                )
                for event in events
                if event.id not in self._moved
            )
            # If storage can't forget them, the queue may, once they have been delivered.
            self._moved = {event.id for event in events}
            self._storage.discard_events(events)
            self._moved = set()
        return len(events)

    async def _start_deliveries(self) -> float:
        """Start as many as may run at once. Return how long to wait before looking again."""
        patience = self._resume_at - time.monotonic()
        if patience > 0:
            return patience
        limit = self._functions.max_running
        # Not those running afterwards. One that ends in the meantime may still be in the list.
        busy = set(self._deliveries)
        if len(busy) >= limit:
            # When a delivery ends, it wakes the dispatcher.
            return _MAX_PAUSE
        # Some of these may be running already, but that leaves enough others.
        due, seconds = await run_in_threadpool(self._queue.due, limit)
        waiting = [event for event in due if event.id not in busy]
        for event in waiting[: limit - len(busy)]:
            self._deliveries[event.id] = asyncio.create_task(self._deliver(event))
        return _MAX_PAUSE if seconds is None else min(seconds, _MAX_PAUSE)

    async def _deliver(self, event: QueuedEvent) -> None:
        try:
            store, entry = await self._attempt(event)
            await self._store_result(event, store)
            _write_log(**entry)
        finally:
            del self._deliveries[event.id]
            self._wake.set()

    async def _store_result(self, event: QueuedEvent, store: Callable[[], None]) -> None:
        """Keep trying, because the function would run again if the queue didn't know the result."""
        while True:
            try:
                return await run_in_threadpool(store)
            except Exception:  # noqa: BLE001
                # Not only errors of the database: there may be too little memory for a thread.
                _write_log(event=event.id, exception=traceback.format_exc())
                await asyncio.sleep(_PAUSE_AFTER_ERROR)

    async def _attempt(self, event: QueuedEvent) -> tuple[Callable[[], None], dict[str, object]]:
        """Run the function. Return what stores the result in the queue, and what to log then."""
        started = time.monotonic()
        # Never the error's message or the function's log, which may contain anything.
        entry: dict[str, object] = {
            "event": event.id,
            "function": event.function,
            "attempt": event.attempts + 1,
        }
        error, log = None, ""
        payload = event.payload
        if event.role is not None:
            payload = fill_in_attempt(payload, event.attempts + 1)
        try:
            if event.role is not None:
                await run_in_threadpool(self._check_role, event.role, event.function)
            outcome = await self._functions.invoke(
                event.function,
                self._functions.arn(event.function),
                payload.encode(),
                event.id,
                wait=True,
            )
        except (FunctionsUnavailable, OSError, sqlite3.Error) as problem:
            # A problem with this machine says nothing about the function, so it doesn't count.
            entry |= {"result": "postponed", "exception": str(problem)}
            # The next event would most likely have the same problem. This is short, in case the
            # problem is only with this one.
            pause = min(self._retry_delay, _PAUSE_AFTER_ERROR)
            self._resume_at = time.monotonic() + pause
            return partial(self._queue.postpone, event.id, self._retry_delay), entry
        except _NotAllowed as problem:
            entry["error"] = "AccessDeniedException"
            error = f"AccessDeniedException: {problem}"
        except FunctionsError as problem:
            entry["error"] = type(problem).__name__
            error = f"{type(problem).__name__}: {problem}"
        except Exception as problem:  # noqa: BLE001
            # The attempt has to count, or the event would be tried again without end.
            entry["exception"] = traceback.format_exc()
            error = type(problem).__name__
        else:
            log = outcome.log.decode(errors="replace")
            if outcome.failed:
                entry["error"], error = _describe(outcome)

        entry["milliseconds"] = round((time.monotonic() - started) * 1000, 1)
        if error is None:
            entry["result"] = "succeeded"
            return partial(self._queue.remove, event.id), entry
        final = event.attempts + 1 >= _MAX_ATTEMPTS
        retry_after = None if final else self._retry_delay * 2**event.attempts
        entry["result"] = "failed" if final else "retrying"
        store = partial(
            self._queue.record_failure, event.id, error[:_MAX_ERROR], log, retry_after, payload
        )
        return store, entry

    def _check_role(self, role: str, function: str) -> None:
        action = "lambda:InvokeFunction"
        if not self._identity.role_allows(
            role, Service.SCHEDULER, action, self._functions.arn(function)
        ):
            raise _NotAllowed(f"The schedule's role {role} doesn't allow {action} on {function}")


def _describe(outcome: Outcome) -> tuple[str, str]:
    """The type of a function's error, and the type with the message."""
    try:
        details = json.loads(outcome.payload)
        kind = _printable(str(details["errorType"]))
        return kind[:100], f"{kind}: {_printable(str(details['errorMessage']))}"
    except (ValueError, KeyError, TypeError, RecursionError):
        return "Unknown", "Unknown"


def _printable(text: str) -> str:
    """JSON can hold halves of characters, which SQLite can't store."""
    return text.encode(errors="replace").decode()


def _write_log(**entry: object) -> None:
    moment = datetime.now(UTC).isoformat(timespec="milliseconds")
    _log.info(json.dumps({"time": moment, **entry}))
