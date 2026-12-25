"""A SQLite database that upgrades itself, for any component that keeps data.

The version is kept in SQLite's `user_version`. A component describes its tables as a list of
steps, each of which brings a database to the next version, starting from 0. Never change a step
that has been released: add another one. New databases go through every step too, so upgrading is
tested all the time.
"""

import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path


class NewerDataDirectory(Exception):
    """The data was written by a newer version of minicloud, which this one can't understand."""


class Database:
    """Safe to use from several threads. One transaction happens at a time."""

    def __init__(self, path: Path, steps: Sequence[str]) -> None:
        self._lock = threading.Lock()
        self._connection = _open(path, steps)

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Everything in the block is stored durably when it ends, or nothing if it raises."""
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
                self._connection.execute("COMMIT")
            except BaseException:
                # SQLite ends the transaction itself after some errors, such as a full disk.
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise


def _open(path: Path, steps: Sequence[str]) -> sqlite3.Connection:
    """Open a database and upgrade it. Each step happens completely or not at all."""
    database = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        # Before anything else, because nothing may be changed in a newer database.
        [version] = database.execute("PRAGMA user_version").fetchone()
        if version > len(steps):
            raise NewerDataDirectory
        database.execute("PRAGMA journal_mode = WAL")
        # Flush every transaction to disk before reporting success.
        database.execute("PRAGMA synchronous = FULL")
        database.execute("PRAGMA foreign_keys = ON")
        for number, step in enumerate(steps[version:], version + 1):
            # Closing the connection after an error undoes the transaction.
            database.executescript(
                f"BEGIN IMMEDIATE; {step} PRAGMA user_version = {number:d}; COMMIT;"
            )
    except BaseException:
        database.close()
        raise
    return database
