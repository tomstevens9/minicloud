"""Runs `python -m minicloud`, and stops it just before or after it changes something on the disk.

    python launcher.py DIRECTORY [ARGUMENT...]

This keeps test hooks out of the program itself. It wraps the functions of Python that change files
and databases. Each call from minicloud's code is two points, before and after it, and a write has
another in the middle. The file `order` in the directory says at which point to stop, and how. It
can be replaced at any time. Every point that is passed is added to the file `points`.
"""

import faulthandler
import functools
import json
import os
import runpy
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from unittest import mock

_PAUSE = "PAUSE"


class Points:
    def __init__(self, directory: Path) -> None:
        self._order_path = directory / "order"
        self._resume = directory / "resume"
        self._record = os.open(directory / "points", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        spec = find_spec("minicloud")
        if spec is None or spec.origin is None:
            raise RuntimeError("minicloud is not installed")
        self._source = Path(spec.origin).parent
        self._lock = threading.Lock()
        self._order: dict[str, Any] = {}
        self._passed = 0

    def around[T](self, what: str, call: Callable[[], T]) -> T:
        place = self._place()
        if place is None:
            return call()
        self.reach(f"{place} {what} before")
        result = call()
        self.reach(f"{place} {what} after")
        return result

    def write(self, file: Any, data: Any) -> int:
        """Write in two halves, with a point in between where the first is certainly in the file."""
        place = self._place()
        if place is None or not isinstance(data, bytes | bytearray) or len(data) < 2:
            return self.around("write", lambda: int(file.write(data)))
        self.reach(f"{place} write before")
        view = memoryview(data)
        half = len(view) // 2
        file.write(view[:half])
        # Otherwise it would only be in this process's memory.
        self.reach(f"{place} write halfway", file.flush)
        file.write(view[half:])
        self.reach(f"{place} write after")
        return len(view)

    def reach(self, point: str, prepare: Callable[[], None] = lambda: None) -> None:
        with self._lock:
            order = json.loads(self._order_path.read_bytes())
            if order != self._order:
                self._order, self._passed = order, 0
            wanted = order.get("point")
            counts = wanted is None or f" {point}".endswith(f" {wanted}")
            self._passed += counts
            stop = counts and self._passed == order.get("count")
            entry = {"order": order.get("number"), "point": point, "stop": stop}
            os.write(self._record, json.dumps(entry).encode() + b"\n")
            if stop:
                prepare()
                self._stop(order["how"], order.get("within", 0))

    def _stop(self, how: str, within: float) -> None:
        if how == _PAUSE:
            while not self._resume.exists():
                time.sleep(0.002)
        elif within:
            # In the middle of whatever comes next.
            threading.Thread(target=_send_later, args=(how, within), daemon=True).start()
        else:
            _send(how)

    def _place(self) -> str | None:
        """The function of minicloud that is doing this, such as storage/files.py:commit."""
        frame = sys._getframe(2)
        while frame is not None:
            path = Path(frame.f_code.co_filename)
            # What every component uses says nothing about where this is.
            if path.is_relative_to(self._source) and path.name != "database.py":
                return f"{path.relative_to(self._source)}:{frame.f_code.co_name}"
            if frame.f_back is None:
                break
            frame = frame.f_back
        return None


def _send(how: str) -> None:
    os.kill(os.getpid(), signal.Signals[how])


def _send_later(how: str, seconds: float) -> None:
    time.sleep(seconds)
    _send(how)


class WatchedFile:
    def __init__(self, file: Any, points: Points) -> None:
        self._file = file
        self._points = points

    def __getattr__(self, name: str) -> Any:
        return getattr(self._file, name)

    def __enter__(self) -> "WatchedFile":
        return self

    def __exit__(self, *_: object) -> None:
        self._file.close()

    def write(self, data: Any) -> int:
        return self._points.write(self._file, data)

    def flush(self) -> None:
        self._points.around("flush", self._file.flush)


def watch(points: Points) -> None:
    """Wrap everything that minicloud uses to change files and databases."""
    for name in ("fsync", "link", "mkdir", "rename", "rmdir", "unlink"):
        mock.patch.object(os, name, _watched(points, name, getattr(os, name))).start()

    open_file, touch = Path.open, Path.touch

    def open_and_watch(path: Path, mode: str = "r", *arguments: Any, **options: Any) -> Any:
        if not set(mode) & set("wxa+"):
            return open_file(path, mode, *arguments, **options)
        file = points.around("open", lambda: open_file(path, mode, *arguments, **options))
        return WatchedFile(file, points)

    mock.patch.object(Path, "open", open_and_watch).start()
    mock.patch.object(Path, "touch", _watched(points, "touch", touch)).start()

    class WatchedDatabase(sqlite3.Connection):
        _changes_before = 0

        def execute(self, sql: str, *parameters: Any) -> sqlite3.Cursor:
            run = functools.partial(super().execute, sql, *parameters)
            if sql.startswith("BEGIN"):
                self._changes_before = self.total_changes
            # Most transactions only read.
            if sql == "COMMIT" and self.total_changes != self._changes_before:
                return points.around("commit", run)
            if sql.startswith("PRAGMA wal_checkpoint"):
                return points.around("checkpoint", run)
            return run()

        def executescript(self, sql: str) -> sqlite3.Cursor:
            return points.around("upgrade", functools.partial(super().executescript, sql))

        def backup(self, *arguments: Any, **options: Any) -> None:
            points.around("copy", functools.partial(super().backup, *arguments, **options))

    connect = functools.partial(sqlite3.connect, factory=WatchedDatabase)
    mock.patch.object(sqlite3, "connect", connect).start()


def _watched(points: Points, name: str, function: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(function)
    def watched(*arguments: Any, **options: Any) -> Any:
        return points.around(name, lambda: function(*arguments, **options))

    return watched


def _end_with(parent: int) -> None:
    """Leave no server behind if whoever started this has gone."""
    while os.getppid() == parent:
        time.sleep(1)
    _send("SIGKILL")


if __name__ == "__main__":
    faulthandler.enable()
    # Shells start background jobs with Ctrl+C ignored, and children inherit that.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    threading.Thread(target=_end_with, args=(os.getppid(),), daemon=True).start()
    watch(Points(Path(sys.argv[1])))
    sys.argv = ["minicloud", *sys.argv[2:]]
    runpy.run_module("minicloud", run_name="__main__")
