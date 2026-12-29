"""What services keep when something is killed, and what a backup has of their volumes.

SPEC.md, milestone 13: "The service comes back after killing its container, the server, or the
machine, with its volume as it was." and "A backup taken while a container writes to SQLite in its
volume restores to a volume where SQLite finds no damage, and every transaction committed before
the backup began."
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from service_client import Service, container, push_image, wait_until

if TYPE_CHECKING:
    from conftest import Installation

pytestmark = [pytest.mark.timeout(240), pytest.mark.usefixtures("function_runtime")]

# With everything that a name may have
NAME = "My-data_1.x"
VOLUME = {
    "name": NAME,
    "dockerVolumeConfiguration": {"scope": "shared", "autoprovision": True, "driver": "local"},
}
MOUNT = {"sourceVolume": NAME, "containerPath": "/data"}
# Counts in SQLite, which must never have a gap.
WRITER = """
import sqlite3, time
database = sqlite3.connect("/data/numbers.db", isolation_level=None)
database.execute("PRAGMA journal_mode = WAL")
database.execute("PRAGMA synchronous = FULL")
database.execute("CREATE TABLE IF NOT EXISTS numbers (number INTEGER PRIMARY KEY, filler BLOB)")
while True:
    database.execute("INSERT INTO numbers (filler) VALUES (randomblob(2000))")
    time.sleep(0.002)
"""
CHECK = """
import json, sqlite3
database = sqlite3.connect("/data/numbers.db", timeout=10)
[damage] = database.execute("PRAGMA integrity_check").fetchone()
count, last = database.execute("SELECT count(*), max(number) FROM numbers").fetchone()
print(json.dumps([damage, count, last]))
"""


def written(service: Service) -> int:
    """How many numbers there are, once it is certain that none is missing or damaged."""
    damage, count, last = service.run(CHECK)
    assert (damage, count) == ("ok", last)
    return int(count)


def wait_for_numbers(service: Service, more_than: int) -> int:
    def enough() -> int:
        count = written(service)
        return count if count > more_than else 0

    return wait_until(enough, "more was written")


@pytest.fixture
def writer(
    installation: Installation, podman: Callable[..., str], runtime_image: str
) -> Iterator[Service]:
    """A service that writes, whose server has stopped."""
    with installation.run() as server:
        image = push_image(server, podman, runtime_image)
        service = Service.create(
            server, podman, container(image, WRITER, mountPoints=[MOUNT]), volumes=[VOLUME]
        )
        wait_for_numbers(service, 50)
    assert service.containers() == [], "a stopped server left a container"
    yield service
    podman("rmi", "--force", "--ignore", image)


def test_killing_the_container(installation: Installation, writer: Service) -> None:
    with installation.run() as server:
        service = writer.on(server)
        for _ in range(3):
            task = service.wait_for_task()
            count = wait_for_numbers(service, 0)
            service.podman("kill", service.container_id())
            service.wait_for_task(other_than=task)
            assert wait_for_numbers(service, count) > count


def test_killing_the_server(installation: Installation, writer: Service) -> None:
    """Its containers may outlive it, but then two tasks must never use one volume."""
    count = 0
    for _ in range(3):
        with installation.run() as server:
            service = writer.on(server)
            service.wait_for_task()
            count = wait_for_numbers(service, count)
            server.kill()
    with installation.run() as server:
        service = writer.on(server)
        service.wait_for_task()
        assert wait_for_numbers(service, count) > count
        # One of ours and one of its own
        assert len(service.containers()) == 2


def test_service_that_was_stopped_stays_so(installation: Installation, writer: Service) -> None:
    with installation.run() as server:
        writer.on(server).update(desiredCount=0)
        wait_until(lambda: not writer.on(server).containers(), "no container is left")
    with installation.run() as server:
        time.sleep(3)
        assert writer.on(server).containers() == []


def run(command: str, data_dir: Path, argument: Path | str, status: int = 0) -> None:
    """Run a command as the operations guide does: without what Podman needs."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in ("HOME", "XDG_RUNTIME_DIR", "TMPDIR")
    }
    result = subprocess.run(
        [sys.executable, "-m", "minicloud", command, "--data-dir", data_dir, argument],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
        cwd="/",
        timeout=120,
    )
    assert result.returncode == status, result.stderr


@pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
def test_backup(
    installation: Installation,
    writer: Service,
    podman: Callable[..., str],
    tmp_path: Path,
    running: bool,
) -> None:
    backup, copy = tmp_path / "backup.tar", tmp_path / "copy"
    with installation.run() as server:
        service = writer.on(server)
        task = service.wait_for_task()
        count = wait_for_numbers(service, 0)
        if running:
            run("backup", installation.data_dir, backup)
            # It was only paused, and goes on.
            assert wait_for_numbers(service, count) > count
            assert service.wait_for_task() == task
    if not running:
        run("backup", installation.data_dir, backup)
    run("restore", copy, backup)
    try:
        with type(installation)(copy, tmp_path / "copy.log").run() as server:
            restored = writer.on(server)
            restored.wait_for_task()
            assert written(restored) >= count
    finally:
        podman("unshare", "rm", "-rf", str(copy))


def test_backup_after_a_kill_waits_for_what_is_left(
    installation: Installation, podman: Callable[..., str], runtime_image: str, tmp_path: Path
) -> None:
    """A container of the old server goes on writing until the new one has stopped it."""
    stubborn = "import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + WRITER
    with installation.run() as server:
        image = push_image(server, podman, runtime_image)
        # Less than the server gets to stop in these tests, or this container would be left.
        main = container(image, stubborn, mountPoints=[MOUNT], stopTimeout=5)
        service = Service.create(server, podman, main, volumes=[VOLUME])
        wait_for_numbers(service, 0)
        old = service.container_id()
        server.kill()
    with installation.run():
        run("backup", installation.data_dir, tmp_path / "backup.tar")
        assert old not in podman("ps", "--all", "--quiet", "--no-trunc")
    assert service.containers() == [], "a stopped server left a container"
    podman("rmi", "--force", "--ignore", image)


@pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
def test_remove_volume(installation: Installation, writer: Service, running: bool) -> None:
    """Only a volume that no service uses can be removed."""
    directory = installation.data_dir
    with installation.run() as server:
        service = writer.on(server)
        service.wait_for_task()
        run("remove-volume", directory, NAME, status=1)
        run("remove-volume", directory, "missing", status=1)
        run("remove-volume", directory, f"../volumes/{NAME}", status=1)
        service.run("open('/data/marker', 'w'); print('null')")
        service.update(desiredCount=0)
        wait_until(lambda: not service.containers(), "no container is left")
        if running:
            run("remove-volume", directory, NAME)
    if not running:
        run("remove-volume", directory, NAME)
    assert not list((directory / "services").glob(f"*/{NAME}"))
    assert not list((directory / "services").glob("removed-*"))
    with installation.run() as server:
        service = writer.on(server)
        service.update(desiredCount=1)
        service.wait_for_task()
        files = service.run("import json, os; print(json.dumps(os.listdir('/data')))")
        assert "marker" not in files
