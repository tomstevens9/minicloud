"""Random operations, a kill, a restart and a comparison, a few times over in one data directory.

Whatever happens in a case follows from its seed, except for what depends on time: which of two
simultaneous requests comes first, what the server does in the background, and kills in the middle
of something. The plan of a case that failed has every operation, and names the points where
processes were stopped, so it can be repeated even if the seed isn't enough.
"""

from __future__ import annotations

import itertools
import shutil
import signal
import threading
import time
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from crashing.choices import Choices
from crashing.observe import (
    access_key,
    check_files,
    delivered_keys,
    observe,
    unsettled,
)
from crashing.operations import SETUP, Key, Operation, Refused, State, expect, suggest, visible
from crashing.podman import MODES
from crashing.server import (
    Clients,
    Launched,
    Order,
    Problem,
    Server,
    Unanswered,
    free_ports,
)

# What each component of the server has. A backup copies them one after the other.
_COMPONENTS = (
    {"bucket", "object", "upload", "event"},
    {"user", "role", "policy", "access_key"},
    {"function"},
    {"parameter"},
    {"repository", "image"},
    {"schedule", "run"},
)
_CYCLES = 6


@dataclass(frozen=True)
class Kill:
    """When and how the server is stopped while it works."""

    before: int
    """The number of the operation from which the points are counted."""
    order: Order
    outside: bool = False
    """Whether to send the signal `order.within` seconds after the start of the operation instead,
    wherever the server is then."""


@dataclass(frozen=True)
class Cycle:
    """From one start of the server to the next."""

    operations: Sequence[Operation] = ()
    kill: Kill | None = None
    """Without it, the server is stopped normally in the end."""
    start: Order | None = None
    """Where the first attempt to start the server is stopped."""
    podman: str = "works"
    layer_delay: int = 3600


@dataclass
class Result:
    seed: str
    problem: str | None = None
    log: str = ""
    cycles: list[Cycle] = field(default_factory=list)
    """What happened, up to the problem."""
    kills: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    """The signal, the operation and the point, for every process that was stopped."""


def to_plain(cycles: Sequence[Cycle]) -> list[dict[str, Any]]:
    return [asdict(cycle) for cycle in cycles]


def from_plain(document: Sequence[dict[str, Any]]) -> list[Cycle]:
    def order(given: dict[str, Any] | None) -> Order | None:
        return Order(**given) if given else None

    return [
        Cycle(
            **{
                **given,
                "start": order(given["start"]),
                "kill": given["kill"]
                and Kill(**{**given["kill"], "order": Order(**given["kill"]["order"])}),
            }
        )
        for given in document
    ]


def run_case(seed: str, directory: Path, plan: Sequence[Cycle] | None = None) -> Result:
    """Run what follows from the seed, or repeat a plan. The directory must be empty."""
    case = _Case(seed, directory)
    count = _CYCLES if plan is None else len(plan)
    try:
        for number in range(count):
            choices = Choices(f"{seed}/{number}")
            cycle = plan[number] if plan else _suggest_start(choices, first=number == 0)
            case.start(cycle)
            if plan is None:
                last = number == count - 1
                cycle = _suggest_cycle(choices, cycle, case.state, number, last=last)
            case.work(cycle)
            if number == count - 1 and cycle.kill:
                # A plan that was shortened. This checks what is left.
                case.start(Cycle())
                case.work(Cycle())
    except Problem as problem:
        case.result.problem = str(problem)
        case.result.log = case.server.log_end() if case.server else ""
    except Exception as error:
        error.add_note(f"in the case with the seed {seed}")
        raise
    finally:
        case.close()
    return case.result


# Making up cases


def _suggest_order(choices: Choices, most: int) -> Order:
    how = choices.weighted({"SIGKILL": 8, "SIGTERM": 1, "SIGINT": 1})
    within = choices.number(0, 3000) / 1_000_000 if choices.chance(20) else 0
    if choices.chance(50):
        # Where most depends on the order.
        what = choices.weighted({"commit": 5, "rename": 1, "unlink": 2, "fsync": 3})
        point = f"{what} {choices.one_of(['before', 'after'])}"
        return Order(choices.number(1, 3), how, point, within)
    return Order(choices.number(1, most), how, within=within)


def _suggest_start(choices: Choices, *, first: bool) -> Cycle:
    """The first start also makes the databases, which takes many more steps."""
    start = _suggest_order(choices, 60 if first else 12) if choices.chance(30) else None
    podman = choices.weighted(dict(zip(MODES, (3, 1, 2), strict=True)))
    return Cycle(start=start, podman=podman, layer_delay=1 if choices.chance(15) else 3600)


def _suggest_cycle(
    choices: Choices, cycle: Cycle, state: State, number: int, *, last: bool
) -> Cycle:
    operations: list[Operation] = []

    def add(operation: Operation) -> None:
        nonlocal state
        operations.append(operation)
        for each in operation.get("operations", [operation]):
            if each["do"] not in _SPECIAL:
                state = expect(state, each) or state

    if number == 0:
        for operation in SETUP:
            add(operation)
    count = len(operations) + choices.number(3, 14)
    while len(operations) < count:
        token = f"t{number}-{len(operations)}"
        kind = choices.weighted({"one": 30, "together": 5, "backup": 2, "finish backup": 1})
        if kind == "together":
            # Not those that depend on what happened before, or on the time.
            groups = ("objects", "identity", "parameters", "images")
            together = [
                suggest(choices, state, f"{token}-{each}", *groups)
                for each in range(choices.number(2, 3))
            ]
            add({"do": "together", "operations": together})
        elif kind == "backup":
            how = choices.weighted({"PAUSE": 3, "SIGKILL": 1})
            order = asdict(Order(choices.number(1, 60), how)) if choices.chance(80) else None
            restore = asdict(_suggest_order(choices, 80)) if choices.chance(30) else None
            add({"do": "start_backup", "name": token, "order": order, "restore": restore})
        elif kind == "finish backup":
            add({"do": "finish_backups"})
        elif cycle.layer_delay == 1 and choices.chance(15):
            add({"do": "rest"})
        else:
            add(suggest(choices, state, token))
    if last:
        return replace(cycle, operations=operations)
    if choices.chance(50):
        # In every kind of operation as often, however rare it is.
        kinds = {each["do"]: place for place, each in enumerate(operations)}
        place = kinds[choices.one_of(sorted(kinds.keys() - {"start_backup", "finish_backups"}))]
        point = choices.one_of(["commit before", "commit after", "unlink before", "unlink after"])
        how = choices.weighted({"SIGKILL": 8, "SIGTERM": 1, "SIGINT": 1})
        kill = Kill(place, Order(choices.number(1, 2), how, point))
        return replace(cycle, operations=operations, kill=kill)
    # Not from too late. If the server never gets to the point, it is stopped when it is idle.
    kill = Kill(
        choices.number(0, len(operations) * 2 // 3), _suggest_order(choices, 24), choices.chance(12)
    )
    if kill.outside:
        within = choices.number(0, 30_000) / 1_000_000
        kill = replace(kill, order=replace(kill.order, within=within))
    return replace(cycle, operations=operations, kill=kill)


_SPECIAL = {"together", "start_backup", "finish_backups"}


# Running them


@dataclass
class _Backup:
    process: Launched
    file: Path
    restore: Order | None
    since: int
    """The position in the history when it started."""
    delivered: set[Key] | None = None
    """What had been delivered when it ended."""


class _Case:
    def __init__(self, seed: str, directory: Path) -> None:
        self.result = Result(seed)
        self.server: Server | None = None
        self._directory = directory
        self._data_dir = directory / "data"
        self._ports = free_ports()
        self._clients = Clients(self._ports[0])
        # Every state that the server may be in. There are several only after requests that weren't
        # answered, or that were sent at the same time.
        self._candidates: list[State] = [{}]
        # What the server may have had at any time, for backups.
        self._history: list[State] = [{}]
        self._since = 0
        """The position in it when the last backup started."""
        self._backups: list[_Backup] = []
        self._backed_up = False

    @property
    def state(self) -> State:
        [state] = self._candidates
        return state

    def start(self, cycle: Cycle) -> None:
        """Start the server, and check that it has everything that it should have."""
        self.result.cycles.append(replace(cycle, operations=()))
        order = cycle.start
        while True:
            self.server = Server(
                self._directory / "server", self._data_dir, self._ports, order, cycle.layer_delay
            )
            self.server.set_podman_mode(cycle.podman)
            healthy = self.server.wait_until_healthy()
            # Some things start in the background, so it can also be stopped once it is healthy.
            self.server.order(None)
            if healthy and not self.server.stopped_at():
                break
            if order is None or not (stopped := self.server.stopped_at()):
                raise Problem("the server doesn't start")
            self._replace_last(start=self._found(self.server, order, "start"))
            self._check_exit(self.server, order.how, stopped[0])
            order = None
        self._backed_up = any(backup.delivered is None for backup in self._backups)
        self._compare()

    def work(self, cycle: Cycle) -> None:
        """Do what the cycle says, and then stop the server."""
        server, kill = self._running(), cycle.kill
        self._replace_last(operations=cycle.operations, kill=kill)
        current = "nothing"
        timer = None
        for number, operation in enumerate(cycle.operations):
            if kill and number == kill.before:
                how = signal.Signals[kill.order.how]
                if kill.outside:
                    timer = threading.Timer(kill.order.within, server.signal, [how])
                    timer.start()
                else:
                    server.order(kill.order)
            if not self._works():
                break
            current = operation["do"]
            self._perform(operation, cycle)
        if timer:
            timer.join()
        if kill is None:
            self._finish()
            return
        if not kill.outside and not server.stopped_at():
            # It has nothing to do.
            server.order(None)
            server.signal(signal.Signals[kill.order.how])
        point = (server.stopped_at() or ("idle", 0))[0]
        self._check_exit(server, kill.order.how, point)
        if server.stopped_at():
            order = self._found(server, kill.order, current)
            self._replace_last(kill=replace(kill, order=order))
        else:
            where = "at any moment" if kill.outside else "idle"
            self.result.kills[kill.order.how, current, where] += 1

    def _finish(self) -> None:
        self._stop_backups()
        self._compare()
        server = self._running()
        server.signal(signal.SIGTERM)
        self._check_exit(server, "SIGTERM", "the end")

    def close(self) -> None:
        for process in [self.server, *(backup.process for backup in self._backups)]:
            if process:
                process.kill()

    def _running(self) -> Server:
        if self.server is None:
            raise RuntimeError("the server has not been started")
        return self.server

    def _works(self) -> bool:
        """Whether nothing has told the server to stop."""
        server = self._running()
        return server.running and not server.stopped_at()

    def _replace_last(self, **changes: Any) -> None:
        self.result.cycles[-1] = replace(self.result.cycles[-1], **changes)

    def _found(self, process: Launched, order: Order, doing: str) -> Order:
        """The same order, but by the name of the point where the process was stopped."""
        point, count = process.stopped_at() or ("", 0)
        self.result.kills[order.how, doing, point] += 1
        return replace(order, count=count, point=point)

    def _check_exit(self, server: Server, how: str, point: str) -> None:
        status = server.wait()
        # With Ctrl+C, Python ends as if by the signal.
        expected = {"SIGKILL": (-9,), "SIGTERM": (0,), "SIGINT": (0, -2, 130)}[how]
        if status not in expected:
            raise Problem(f"the server ended with {status} after {how} at {point}")

    # Operations

    def _perform(self, operation: Operation, cycle: Cycle) -> None:
        if operation["do"] == "start_backup":
            self._start_backup(operation)
        elif operation["do"] == "finish_backups":
            self._stop_backups()
        elif operation["do"] == "together":
            self._perform_together(operation["operations"])
        else:
            answer = self._ask(operation)
            # If no image uses a layer for a second, the server may remove it. AWS is more patient.
            unlucky = operation["do"] == "push_image" and cycle.layer_delay == 1
            if not (answer is False and unlucky):
                self._learn([(operation, answer)])
            if "schedule" in operation["do"]:
                while self._works() and unsettled(self._data_dir):
                    time.sleep(0.01)

    def _perform_together(self, operations: Sequence[Operation]) -> None:
        with ThreadPoolExecutor(len(operations)) as pool:
            answers = list(pool.map(self._ask, operations))
        self._learn(list(zip(operations, answers, strict=True)))

    def _ask(self, operation: Operation) -> bool | None:
        """Whether it was done, or None if that isn't known."""
        try:
            self._clients.perform(operation)
        except Refused as error:
            self._refusal = str(error)
            return False
        except Unanswered as error:
            # The process may still be ending.
            deadline = time.monotonic() + 5
            while self._works():
                if time.monotonic() > deadline:
                    raise Problem(f"{operation} failed: {error}") from None
                time.sleep(0.01)
            return None
        return True

    def _learn(self, answers: Sequence[tuple[Operation, bool | None]]) -> None:
        """Work out what states are possible after these simultaneous operations."""
        possible: list[State] = []
        for state in self._candidates:
            for order in itertools.permutations(answers):
                for after, consistent in _outcomes(state, order):
                    # What was only there before the last backup is there again.
                    if after not in self._history[self._since :]:
                        self._history.append(after)
                    if consistent and after not in possible:
                        possible.append(after)
        if not possible:
            described = [(operation, _ANSWERS[answer]) for operation, answer in answers]
            raise Problem(f"the wrong answer: {described}, {getattr(self, '_refusal', '')}")
        self._candidates = possible

    # Comparisons

    def _compare(self) -> None:
        """Find out which of the possible states the server is in."""
        server = self._running()
        found = observe(server, self._clients)
        differences = []
        for state in self._candidates:
            seen = visible(state)
            labels = self._labels(seen, found)
            named = {_rename(key, labels): value for key, value in found.items()}
            if named == seen:
                self._remember(labels, found)
                self._candidates = [state]
                self._history.append(state)
                break
            differences.append(_difference(seen, named))
        else:
            raise Problem("the server has the wrong data: " + min(differences, key=len))
        waiting = [backup for backup in self._backups if backup.delivered is None]
        if not waiting:
            check_files(self._data_dir, postponed=self._backed_up)
        for backup in self._backups[:]:
            if backup not in waiting:
                self._backups.remove(backup)
                self._check_backup(backup)

    def _labels(self, seen: dict[Key, Any], found: dict[Key, Any]) -> dict[Key, Key]:
        """Which things are those whose IDs the client never got, because the server was killed."""
        known: dict[str, Collection[str]] = {
            "upload": self._clients.uploads,
            "access_key": self._clients.access_keys,
        }
        labels: dict[Key, Key] = {}
        for key, value in seen.items():
            if key[0] in known and key[1] not in known[key[0]]:
                for other, same in found.items():
                    unknown = other[0] == key[0] and other[1].startswith("?")
                    if unknown and other not in labels and same == value:
                        labels[other] = key
                        break
        return labels

    def _remember(self, labels: dict[Key, Key], found: dict[Key, Any]) -> None:
        for (kind, unknown), (_, label) in labels.items():
            thing_id = unknown.removeprefix("?")
            if kind == "upload":
                upload = found[kind, unknown]
                self._clients.uploads[label] = (upload["bucket"], upload["key"], thing_id)
            else:
                self._clients.access_keys[label] = access_key(self._data_dir, thing_id)

    # Backups

    def _start_backup(self, operation: Operation) -> None:
        # Another one would wait until the first has finished.
        self._stop_backups()
        order = Order(**operation["order"]) if operation["order"] else None
        restore = Order(**operation["restore"]) if operation["restore"] else None
        name, since = operation["name"], len(self._history)
        # What was added last may only be a state on the way to these.
        self._history += self._candidates
        self._since = since
        file = self._directory / f"{name}.backup"
        arguments: list[str | Path] = [
            "backup",
            "--data-dir",
            self._data_dir,
            "--min-free-mib",
            "100",
            file,
        ]
        process = Launched(self._directory / name, arguments, order)
        self._backups.append(_Backup(process, file, restore, since))
        self._backed_up = True
        if order:
            while process.running and not process.stopped_at():
                time.sleep(0.005)

    def _stop_backups(self) -> None:
        for backup in self._backups:
            if backup.delivered is None:
                backup.process.resume()
                status = backup.process.wait()
                stopped = [each for each in backup.process.points() if each["stop"]]
                killed = status == -signal.SIGKILL and stopped
                if killed:
                    self.result.kills["SIGKILL", "backup", stopped[0]["point"]] += 1
                elif stopped:
                    self.result.kills["PAUSE", "backup", stopped[0]["point"]] += 1
                if status and not killed:
                    raise Problem(f"a backup failed: {backup.process.log_end()}")
                backup.delivered = delivered_keys(self._running().delivered)

    def _check_backup(self, backup: _Backup) -> None:
        """Restore it, and find a moment since it was started for each component's data."""
        if not backup.file.exists():
            if not any(point["stop"] for point in backup.process.points()):
                raise Problem("a backup that succeeded isn't there")
            # It was killed.
            return
        directory = self._directory / f"{backup.file.stem}-restored"
        directory.mkdir()
        data_dir = directory / "data"
        ports = free_ports()
        clients = Clients(ports[0])
        clients.uploads, clients.access_keys = self._clients.uploads, self._clients.access_keys
        server = self._restore(backup, directory, data_dir, ports)
        try:
            found = observe(server, clients)
            check_files(data_dir)
            self._compare_backup(found, self._history[backup.since :], backup.delivered or set())
        except Problem as problem:
            raise Problem(f"in a restored backup, {problem}") from None
        finally:
            server.kill()
        backup.file.unlink()
        shutil.rmtree(directory)

    def _restore(
        self, backup: _Backup, directory: Path, data_dir: Path, ports: tuple[int, int]
    ) -> Server:
        order = backup.restore
        while True:
            process = Launched(
                directory / "restore", ["restore", "--data-dir", data_dir, backup.file], order
            )
            status = process.wait()
            stopped = process.stopped_at()
            if not stopped and status:
                raise Problem(f"a backup can't be restored: {process.log_end()}")
            if stopped and order:
                self._found(process, order, "restore")
            if data_dir.exists() and any(data_dir.iterdir()):
                server = Server(directory / "server", data_dir, ports)
                # The events stay in the queue.
                server.set_podman_mode("unavailable")
                if server.wait_until_healthy():
                    # Even if restoring was interrupted, everything has to be there.
                    return server
                if not stopped or "was interrupted" not in server.log_end():
                    raise Problem(f"the server doesn't start: {server.log_end()}")
            if not stopped:
                raise Problem("restoring a backup restored nothing")
            shutil.rmtree(data_dir, ignore_errors=True)
            order = None

    def _compare_backup(
        self, found: dict[Key, Any], history: Sequence[State], delivered: set[Key]
    ) -> None:
        moments = [visible(state) for state in history]
        for kinds in _COMPONENTS:
            part = {key: value for key, value in found.items() if key[0] in kinds}
            differences = []
            for moment in moments:
                expected = {key: value for key, value in moment.items() if key[0] in kinds}
                # What had been delivered need not be in the queue any more.
                optional = {key for key in expected if key in delivered and key not in part}
                expected = {key: value for key, value in expected.items() if key not in optional}
                if part == expected:
                    break
                differences.append(_difference(expected, part))
            else:
                raise Problem("there is the wrong data: " + min(differences, key=len))


_ANSWERS = {True: "done", False: "refused", None: "no answer"}


def _outcomes(
    state: State, answers: Sequence[tuple[Operation, bool | None]]
) -> Iterator[tuple[State, bool]]:
    """The states that these operations can lead to, one after the other, and on the way there.

    Also says of each whether it is one that all of them can end in, given the answers.
    """
    if not answers:
        yield state, True
        return
    (operation, answer), *others = answers
    after = expect(state, operation)
    if after is not None and answer is not False:
        yield from _outcomes(after, others)
    if answer is None or (answer is False and after is None):
        yield from _outcomes(state, others)
    if after is not None and answer:
        yield state, False


def _rename(key: Key, labels: dict[Key, Key]) -> Key:
    return labels.get(key, key)


def _difference(expected: dict[Key, Any], found: dict[Key, Any]) -> str:
    lines = []
    for key in sorted(expected.keys() | found.keys()):
        if key not in found:
            lines.append(f"{key} is missing: {expected[key]}")
        elif key not in expected:
            lines.append(f"{key} should not be there: {found[key]}")
        elif expected[key] != found[key]:
            lines.append(f"{key} should be {expected[key]}, not {found[key]}")
    return "; ".join(lines)
