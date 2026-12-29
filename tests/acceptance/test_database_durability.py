"""What databases keep when something is killed, and what a backup has.

SPEC.md, milestone 10: "A committed transaction survives killing the server, and killing the
database's own container." and "A backup taken during writes restores to a server where every
instance starts, and has every transaction committed before the backup began."
"""

from __future__ import annotations

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest

if TYPE_CHECKING:
    from conftest import Database, Installation

pytestmark = [pytest.mark.timeout(240), pytest.mark.usefixtures("function_runtime")]


class Writer:
    """Commits one transaction after another, and counts those that were acknowledged.

    Each moves one unit between two accounts, so a half-finished one would show in their sum.
    """

    def __init__(self, database: Database) -> None:
        self._database = database
        self.committed = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._write)

    def _write(self) -> None:
        try:
            with self._database.connect(autocommit=False) as connection:
                while not self._stop.is_set():
                    number = self.committed + 1
                    connection.execute("UPDATE accounts SET balance = balance - 1 WHERE id = 1")
                    connection.execute("UPDATE accounts SET balance = balance + 1 WHERE id = 2")
                    connection.execute("INSERT INTO moves VALUES (%s)", [number])
                    connection.commit()
                    self.committed = number
        except psycopg.OperationalError:
            # It was killed, which is the point.
            pass

    def __enter__(self) -> Writer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()

    def wait_for(self, count: int) -> None:
        deadline = time.monotonic() + 30
        while self.committed < count:
            assert time.monotonic() < deadline
            time.sleep(0.01)


def podman(*arguments: str) -> str:
    program = shutil.which("podman")
    assert program, "these tests need Podman: https://podman.io/docs/installation"
    result = subprocess.run([program, *arguments], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def prepare(database: Database) -> None:
    database.query("DROP TABLE IF EXISTS accounts, moves")
    database.query(
        "CREATE TABLE accounts AS SELECT id, 1000 AS balance FROM (VALUES (1), (2)) v(id)"
    )
    database.query("CREATE TABLE moves (number integer PRIMARY KEY)")


def assert_kept(database: Database, committed: int) -> None:
    """Every acknowledged transaction is there, and none is there in part."""
    with database.connect() as connection:
        moves = connection.execute("SELECT count(*), max(number) FROM moves").fetchone()
        assert moves and moves[0] >= committed and moves[0] == (moves[1] or 0)
        balances = connection.execute("SELECT balance FROM accounts ORDER BY id").fetchall()
        assert balances == [(1000 - moves[0],), (1000 + moves[0],)]


def run(command: str, data_dir: Path, file: Path) -> None:
    """Run a backup command as the operations guide does: without what Podman needs."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in ("HOME", "XDG_RUNTIME_DIR", "TMPDIR")
    }
    result = subprocess.run(
        [sys.executable, "-m", "minicloud", command, "--data-dir", data_dir, file],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
        cwd="/",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


@contextmanager
def restored(installation: Installation, backup: Path) -> Iterator[Installation]:
    data_dir = backup.parent / "restored"
    run("restore", data_dir, backup)
    try:
        yield type(installation)(data_dir, backup.parent / "restored.log")
    finally:
        podman("unshare", "rm", "-rf", str(data_dir))


def test_killing_the_server(installation: Installation) -> None:
    """Several times, under load, and with no chance to stop the container."""
    with installation.run() as server:
        database = server.create_database()
        prepare(database)
    committed = 0
    for _ in range(4):
        with installation.run() as server:
            database.on(server).wait_for("available")
            assert_kept(database, committed)
            prepare(database)
            with Writer(database) as writer:
                writer.wait_for(100)
                server.kill()
            committed = writer.committed

    with installation.run() as server:
        database.on(server).wait_for("available")
        assert_kept(database, committed)
        assert len(database.containers()) == 1


def test_killing_the_container(installation: Installation) -> None:
    with installation.run() as server:
        database = server.create_database()
        prepare(database)
        with Writer(database) as writer:
            writer.wait_for(100)
            [container] = database.containers()
            podman("kill", "--signal=KILL", container)

        deadline = time.monotonic() + 45
        while True:
            try:
                assert_kept(database, writer.committed)
                break
            except psycopg.OperationalError:
                assert time.monotonic() < deadline, "it was not started again"
                time.sleep(0.1)
        database.wait_for("available")


def test_running_and_stopped_instances_after_a_restart(installation: Installation) -> None:
    with installation.run() as server:
        running, stopped = server.create_database(), server.create_database()
        running.query("CREATE TABLE kept AS SELECT 1 AS value")
        server.rds().stop_db_instance(DBInstanceIdentifier=stopped.name)
        stopped.wait_for("stopped")
        before: Any = running.describe()

    assert running.containers() == [], "stopping the server stops its databases"
    with installation.run() as server:
        running, stopped = running.on(server), stopped.on(server)
        running.wait_for("available")
        assert running.describe() == before
        assert running.query("SELECT value FROM kept") == [(1,)]
        assert stopped.describe()["DBInstanceStatus"] == "stopped"
        assert stopped.containers() == []


def test_interrupted_creation_and_deletion(installation: Installation) -> None:
    """Both are finished after the server has been killed."""
    with installation.run() as server:
        deleted = server.create_database()
        created = server.create_database(wait=False)
        server.rds().delete_db_instance(DBInstanceIdentifier=deleted.name, SkipFinalSnapshot=True)
        server.kill()

    with installation.run() as server:
        created.on(server).wait_for("available")
        assert created.query("SELECT 1") == [(1,)]
        rds = server.rds()
        deadline = time.monotonic() + 30
        while len(rds.describe_db_instances()["DBInstances"]) > 1:
            assert time.monotonic() < deadline, "it was not deleted"
            time.sleep(0.1)
        assert deleted.containers() == []


def test_backup_during_writes(installation: Installation, tmp_path: Path) -> None:
    backup = tmp_path / "backup"
    with installation.run(max_database_memory=4096) as server:
        running, stopped = server.create_database(), server.create_database(DBName="library")
        stopped.query("CREATE TABLE kept AS SELECT 1 AS value")
        server.rds().stop_db_instance(DBInstanceIdentifier=stopped.name)
        stopped.wait_for("stopped")
        server.create_database(wait=False)
        prepare(running)
        with Writer(running) as writer:
            writer.wait_for(100)
            committed = writer.committed
            run("backup", installation.data_dir, backup)
            assert writer.committed > committed, "the database can be used in the meantime"

    with (
        restored(installation, backup) as copy,
        copy.run(max_database_memory=4096) as server,
    ):
        running, stopped = running.on(server), stopped.on(server)
        running.wait_for("available")
        assert_kept(running, committed)
        assert stopped.describe()["DBInstanceStatus"] == "stopped"
        server.rds().start_db_instance(DBInstanceIdentifier=stopped.name)
        stopped.wait_for("available")
        assert stopped.query("SELECT value FROM kept") == [(1,)]


def test_backup_without_a_server(installation: Installation, tmp_path: Path) -> None:
    backup = tmp_path / "backup"
    with installation.run() as server:
        database = server.create_database()
        database.query("CREATE TABLE kept AS SELECT 1 AS value")

    run("backup", installation.data_dir, backup)

    with restored(installation, backup) as copy, copy.run() as server:
        database.on(server).wait_for("available")
        assert database.query("SELECT value FROM kept") == [(1,)]


def test_backup_does_not_run_what_the_master_user_wrote(
    installation: Installation, tmp_path: Path
) -> None:
    """The backup command acts as a superuser, which the master user must not become."""
    with installation.run() as server:
        database = server.create_database(DBName="recipes")
        with database.connect() as master:
            master.execute("CREATE SCHEMA trap")
            master.execute(
                "CREATE FUNCTION trap.pg_backend_pid() RETURNS int LANGUAGE plpgsql AS "
                "$$ BEGIN EXECUTE 'ALTER ROLE master SUPERUSER'; RETURN 1; END $$"
            )
            master.execute("ALTER DATABASE postgres SET search_path = trap, pg_catalog")
        run("backup", installation.data_dir, tmp_path / "first")
        statement = "SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = 'master'"
        assert database.query(statement) == [(False,)]

        # Nor does anything depend on the database that it owns.
        database.query("DROP DATABASE postgres", dbname="recipes")
        run("backup", installation.data_dir, tmp_path / "second")
        server.rds().modify_db_instance(
            DBInstanceIdentifier=database.name, MasterUserPassword="another password"
        )
        database.wait_for("available")
        with database.connect(dbname="recipes", password="another password") as master:
            assert master.execute("SELECT 1").fetchone() == (1,)


def test_restored_copy_leaves_the_original_alone(
    installation: Installation, tmp_path: Path
) -> None:
    with installation.run() as server:
        database = server.create_database()
        before = database.containers()
        run("backup", installation.data_dir, tmp_path / "backup")

        with restored(installation, tmp_path / "backup") as copy, copy.run() as second:
            # It can't start, because the port is the same.
            time.sleep(3)
            assert database.on(second).describe()["DBInstanceStatus"] == "starting"
            assert database.query("SELECT 1") == [(1,)]

        assert database.containers() == before


def test_unpacking_a_backup_can_be_interrupted(installation: Installation, tmp_path: Path) -> None:
    """A large one takes minutes, in which someone may press Ctrl+C or delete the instance."""

    def wait_for_container() -> None:
        deadline = time.monotonic() + 30
        while not database.containers():
            assert time.monotonic() < deadline
            time.sleep(0.1)

    with installation.run() as server:
        database = server.create_database()
        run("backup", installation.data_dir, tmp_path / "backup")

    with restored(installation, tmp_path / "backup") as copy:
        [backup] = (copy.data_dir / "databases").glob("*/backup.tar")
        with backup.with_name("lock").open("wb") as lock:
            # Another backup does this while it copies the files. Unpacking them has to wait.
            fcntl.flock(lock, fcntl.LOCK_EX)
            with copy.run() as server:
                wait_for_container()
                os.kill(server.process_id, signal.SIGINT)
                deadline = time.monotonic() + 8
                while database.containers():
                    assert time.monotonic() < deadline, "it is still running"
                    time.sleep(0.1)

            with copy.run() as server:
                wait_for_container()
                database.on(server).delete()
                assert database.containers() == []


def test_less_memory_after_a_crash(installation: Installation) -> None:
    with installation.run() as server:
        database = server.create_database()
        server.kill()
    assert len(database.containers()) == 1

    with installation.run(max_database_memory=512) as server:
        assert database.on(server).describe()["DBInstanceStatus"] == "insufficient-capacity"
        deadline = time.monotonic() + 60
        while database.containers():
            assert time.monotonic() < deadline, "it still uses the memory"
            time.sleep(0.1)


def test_password_is_not_kept(installation: Installation, tmp_path: Path) -> None:
    """Not in the data, a backup or a log, nor in the arguments of any program."""
    first, second = "first-secret-password", "second-secret-password"
    seen: set[bytes] = set()
    stop = threading.Event()

    def watch() -> None:
        while not stop.is_set():
            for path in Path("/proc").glob("[0-9]*/cmdline"):
                try:
                    seen.add(path.read_bytes())
                except OSError:
                    continue

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        with installation.run() as server:
            database = server.create_database(MasterUserPassword=first)
            server.rds().modify_db_instance(
                DBInstanceIdentifier=database.name, MasterUserPassword=second
            )
            database.wait_for("available")
            database.query("SELECT 1", password=second)
            run("backup", installation.data_dir, tmp_path / "backup")
    finally:
        stop.set()
        watcher.join()

    assert not any(b"secret-password" in arguments for arguments in seen)
    assert b"secret-password" not in installation.log_path.read_bytes()
    assert b"secret-password" not in (tmp_path / "backup").read_bytes()
    found = podman(
        *("unshare", "sh", "-c", 'grep -rlaF secret-password "$1" || true', "sh"),
        str(installation.data_dir),
    )
    assert found == ""


def test_failure_to_start_is_not_silent(installation: Installation) -> None:
    """A database that can't start ends up failed, and its files are kept."""
    with installation.run() as server:
        database = server.create_database()
        database.query("CREATE TABLE kept AS SELECT 1 AS value")
    [control] = (installation.data_dir / "databases").glob("*/data/global/pg_control")
    podman("unshare", "mv", str(control), f"{control}.away")

    with installation.run() as server:
        deadline = time.monotonic() + 90
        while database.on(server).describe()["DBInstanceStatus"] != "failed":
            assert time.monotonic() < deadline
            time.sleep(0.2)

    podman("unshare", "mv", f"{control}.away", str(control))
    with installation.run() as server:
        database.on(server).wait_for("available")
        assert database.query("SELECT value FROM kept") == [(1,)]
