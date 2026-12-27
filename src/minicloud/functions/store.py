"""Functions in SQLite, and their code in files.

Code is written to a new file with a random name, and flushed to disk before it is recorded in the
database. A file that the database doesn't mention is left over, and is removed at startup.
"""

import base64
import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from minicloud.database import Database
from minicloud.functions import schema
from minicloud.functions.code import CodeFiles
from minicloud.functions.errors import FunctionExists, FunctionNotFound
from minicloud.functions.models import Function, Invocation, Outcome, Page, Settings
from minicloud.functions.settings import check_name, check_settings
from minicloud.functions.snapshot import DATABASE

_FIND = """
SELECT name, handler, role, timeout, memory, environment, code_size, code_sha256, modified_at,
    code_file
FROM functions WHERE name = ?
"""

_LIST = """
SELECT name, handler, role, timeout, memory, environment, code_size, code_sha256, modified_at,
    code_file
FROM functions WHERE name > ? ORDER BY name LIMIT ?
"""

# How many invocations of each function are kept.
_MAX_INVOCATIONS = 50


class Store:
    """Safe to use from several threads. Every method may block on the disk."""

    def __init__(self, directory: Path, min_free: int) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._database = Database(directory / DATABASE, schema.STEPS)
        self.code = CodeFiles(directory, min_free)
        with self._database.transaction() as database:
            known = {name for (name,) in database.execute("SELECT code_file FROM functions")}
        self.code.remove_all_except(known)

    def close(self) -> None:
        self._database.close()

    def check(self) -> None:
        self._database.check()

    def create(self, name: str, settings: Settings, code: bytes) -> Function:
        check_name(name)
        check_settings(settings)
        # Checked again below. This avoids unpacking code that can't be used.
        with self._database.transaction() as database:
            _check_unused(database, name)
        file = self.code.add(code)
        try:
            with self._database.transaction() as database:
                _check_unused(database, name)
                database.execute(
                    "INSERT INTO functions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        name,
                        settings.handler,
                        settings.role,
                        settings.timeout,
                        settings.memory,
                        json.dumps(dict(settings.environment)),
                        file,
                        len(code),
                        _checksum(code),
                        _now(),
                    ),
                )
                return _find(database, name)[0]
        except BaseException:
            self.code.remove(file)
            raise

    def get(self, name: str) -> Function:
        with self._database.transaction() as database:
            return _find(database, name)[0]

    def list_functions(self, *, after: str, limit: int) -> Page[Function]:
        """List functions whose names sort after `after`."""
        with self._database.transaction() as database:
            rows = database.execute(_LIST, (after, limit + 1)).fetchall()
        return Page([_to_function(row) for row in rows[:limit]], len(rows) > limit)

    def update_code(self, name: str, code: bytes) -> Function:
        self.get(name)
        file = self.code.add(code)
        try:
            with self._database.transaction() as database:
                _, old_file = _find(database, name)
                database.execute(
                    "UPDATE functions SET code_file = ?, code_size = ?, code_sha256 = ?, "
                    "modified_at = ? WHERE name = ?",
                    (file, len(code), _checksum(code), _now(), name),
                )
                function, _ = _find(database, name)
        except BaseException:
            self.code.remove(file)
            raise
        self.code.remove(old_file)
        return function

    def update_settings(self, name: str, change: Callable[[Settings], Settings]) -> Function:
        """Replace a function's settings with what `change` makes of them."""
        with self._database.transaction() as database:
            settings = change(_find(database, name)[0].settings)
            check_settings(settings)
            database.execute(
                "UPDATE functions SET handler = ?, role = ?, timeout = ?, memory = ?, "
                "environment = ?, modified_at = ? WHERE name = ?",
                (
                    settings.handler,
                    settings.role,
                    settings.timeout,
                    settings.memory,
                    json.dumps(dict(settings.environment)),
                    _now(),
                    name,
                ),
            )
            return _find(database, name)[0]

    def delete(self, name: str) -> None:
        with self._database.transaction() as database:
            _, file = _find(database, name)
            database.execute("DELETE FROM functions WHERE name = ?", (name,))
        self.code.remove(file)

    def record_invocation(self, name: str, request_id: str, outcome: Outcome) -> None:
        """Keep the log of an invocation, unless the function has been deleted in the meantime."""
        with self._database.transaction() as database:
            database.execute(
                "INSERT INTO invocations (function, request_id, failed, log, ended_at) "
                "SELECT name, ?, ?, ?, ? FROM functions WHERE name = ?",
                (request_id, outcome.failed, outcome.log, _now(), name),
            )
            database.execute(
                "DELETE FROM invocations WHERE function = ? AND position <= ("
                "SELECT position FROM invocations WHERE function = ? "
                "ORDER BY position DESC LIMIT 1 OFFSET ?)",
                (name, name, _MAX_INVOCATIONS),
            )

    def recent_invocations(self, name: str) -> list[Invocation]:
        with self._database.transaction() as database:
            rows = database.execute(
                "SELECT request_id, failed, log, ended_at FROM invocations WHERE function = ? "
                "ORDER BY position DESC",
                (name,),
            ).fetchall()
        return [
            Invocation(request_id, bool(failed), log, _to_datetime(ended_at))
            for request_id, failed, log, ended_at in rows
        ]

    def hold(self, name: str) -> tuple[Function, str]:
        """A function and its code file, which is kept until code.let_go() is called."""
        with self._database.transaction() as database:
            function, file = _find(database, name)
            # Inside the transaction, so that the file can't be removed in between.
            self.code.hold(file)
        return function, file


def _check_unused(database: sqlite3.Connection, name: str) -> None:
    if database.execute("SELECT 1 FROM functions WHERE name = ?", (name,)).fetchone():
        raise FunctionExists(f"There is already a function named {name}.")


def _find(database: sqlite3.Connection, name: str) -> tuple[Function, str]:
    row = database.execute(_FIND, (name,)).fetchone()
    if row is None:
        raise FunctionNotFound(f"There is no function named {name}.")
    return _to_function(row), row[-1]


def _to_function(row: tuple[Any, ...]) -> Function:
    name, handler, role, timeout, memory, environment, code_size, code_sha256, modified_at, _ = row
    return Function(
        name,
        Settings(handler, role, timeout, memory, json.loads(environment)),
        code_size,
        code_sha256,
        _to_datetime(modified_at),
    )


def _checksum(code: bytes) -> str:
    return base64.b64encode(hashlib.sha256(code).digest()).decode()


def _to_datetime(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(0, UTC) + timedelta(milliseconds=milliseconds)


def _now() -> int:
    return time.time_ns() // 1_000_000
