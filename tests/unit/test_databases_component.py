"""What the databases component does that needs no container."""

import asyncio
import importlib
import logging
import os
import shutil
import socket
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from contextlib import closing
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest

from minicloud.databases import Databases, snapshot
from minicloud.databases.container import Container, Running
from minicloud.databases.keeper import Space
from minicloud.databases.store import DATABASE, Goal, Record, Store
from minicloud.live_copy import send_copy

GIB = 1024**3


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "databases"


@pytest.fixture
def store(directory: Path) -> Iterator[Store]:
    with closing(Store(directory)) as store:
        yield store


def add(store: Store, name: str, port: int = 5432) -> Record:
    return store.add(
        name=name,
        instance_class="db.t4g.micro",
        storage=20,
        user="master",
        database=None,
        port=port,
        version="18.7",
        verifier="first",
    )


def add_stopped(store: Store, directory: Path, name: str, port: int = 5432) -> Record:
    """An instance with files, as if it had been used and stopped."""
    store.finish_password(add(store, name, port).name, "first")
    record = store.change(name, goal=Goal.STOPPED)
    data = directory / record.directory / "data"
    data.mkdir(parents=True)
    (data.parent / "lock").touch()
    (data / "PG_VERSION").write_text("18\n")
    (data / "postmaster.pid").write_text("1\n")
    return record


# Creating and deleting


def test_new_directory_survives_a_power_cut(
    directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is written in it later is flushed too, but that doesn't have to include its name."""
    directory.mkdir()
    instance = directory / "instance"
    flushed = []

    def fsync(descriptor: int) -> None:
        flushed.append((Path(os.readlink(f"/proc/self/fd/{descriptor}")), instance.exists()))

    monkeypatch.setattr("minicloud.databases.container.os.fsync", fsync)
    Container(instance, tmp_path / "sockets", "name", "server").prepare()

    assert (directory, True) in flushed


def test_deletion_that_finishes_late_leaves_a_new_instance_alone(
    store: Store, directory: Path, tmp_path: Path
) -> None:
    with closing(Databases(directory, tmp_path / "sockets", "home-1")) as databases:
        deleted = databases._add_keeper(add(store, "name"))
        # As soon as this is done, the name can be used again.
        store.remove("name")
        record = add(store, "name")
        databases._add_keeper(record)

        deleted._on_deleted()

        assert asyncio.run(databases.get("name")).resource_id == record.resource_id


def test_container_is_stopped_although_everything_is_cancelled() -> None:
    """As SIGTERM does. What watches the container can end before the keeper stops it."""

    async def stop() -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(50)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        class OnlyContainer:
            async def remove(self, *, cleanly: bool) -> None:
                assert cleanly
                process.terminate()

        running = Running(cast(Any, OnlyContainer()), process)
        others = asyncio.all_tasks() - {asyncio.current_task()}
        for task in others:
            task.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        try:
            with pytest.raises(asyncio.CancelledError):
                await running.stop(cleanly=True)
            assert process.returncode is not None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    asyncio.run(stop())


# Space


def test_size_counts_what_files_claim_to_have(tmp_path: Path) -> None:
    instance = tmp_path / "instance"
    (instance / "data").mkdir(parents=True)
    space = Space(tmp_path, min_free=0)
    with (instance / "data" / "table").open("wb") as file:
        os.truncate(file.fileno(), 20 * GIB)

    assert space.is_enough(instance, 20 * GIB, running=True)
    assert not space.is_enough(instance, 20 * GIB - 1, running=True)


def test_databases_stop_after_uploads_and_start_again_with_some_margin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = shutil.disk_usage(tmp_path)
    space = Space(tmp_path, min_free=1000)

    def is_enough(free: int, *, running: bool) -> bool:
        monkeypatch.setattr(
            "minicloud.databases.keeper.shutil.disk_usage", lambda _: usage._replace(free=free)
        )
        return space.is_enough(tmp_path, GIB, running=running)

    assert is_enough(500, running=True)
    assert not is_enough(499, running=True)
    assert not is_enough(749, running=False)
    assert is_enough(750, running=False)


def test_restored_instance_needs_space_for_a_second_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        "minicloud.databases.keeper.shutil.disk_usage", lambda _: usage._replace(free=1750)
    )
    space = Space(tmp_path, min_free=1000)
    instance = tmp_path / "instance"
    instance.mkdir()
    (instance / "backup.tar").write_bytes(bytes(1000))
    assert space.is_enough(instance, GIB, running=False)

    (instance / "backup.tar").write_bytes(bytes(1500))
    assert not space.is_enough(instance, GIB, running=False)


def test_interrupted_unpacking_is_not_part_of_the_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        "minicloud.databases.keeper.shutil.disk_usage", lambda _: usage._replace(free=400)
    )
    space = Space(tmp_path, min_free=0)
    instance = tmp_path / "instance"
    (instance / "new").mkdir(parents=True)
    (instance / "backup.tar").write_bytes(bytes(1000))
    # The next attempt removes this first, which makes enough room.
    (instance / "new" / "table").write_bytes(bytes(600))

    assert space.is_enough(instance, 1000, running=False)


# Passwords


def test_password_that_changed_again_is_not_forgotten(store: Store) -> None:
    add(store, "one")
    store.change("one", verifier="second")

    store.finish_password("one", "first")

    assert store.get("one").verifier == "second"
    store.finish_password("one", "second")
    assert store.get("one").verifier is None


# Copies


def test_copy_has_only_what_can_be_restored(store: Store, directory: Path, tmp_path: Path) -> None:
    kept = add_stopped(store, directory, "kept")
    add_stopped(store, directory, "deleted", 5433)
    store.change("deleted", goal=Goal.DELETED)
    add(store, "unfinished", 5434)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    with snapshot(directory, scratch, 0) as files:
        contents = {name: path.read_bytes() for name, (path, _) in files.items()}

    member = f"{kept.directory}/backup.tar"
    assert set(contents) == {DATABASE, member}
    with tarfile.open(fileobj=BytesIO(contents[member])) as tar:
        # The other one would say that PostgreSQL is running.
        assert {name for name in tar.getnames() if name != "."} == {"./PG_VERSION"}
    restored = tmp_path / "restored"
    restored.mkdir()
    (restored / DATABASE).write_bytes(contents[DATABASE])
    with closing(Store(restored)) as copy:
        assert [record.name for record in copy.all()] == ["kept"]


def test_copy_leaves_some_of_the_disk_free(store: Store, directory: Path, tmp_path: Path) -> None:
    add_stopped(store, directory, "one")
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    with (
        pytest.raises(OSError, match="not enough space"),
        snapshot(directory, scratch, shutil.disk_usage(tmp_path).total),
    ):
        pass


@pytest.mark.parametrize("notices", [True, False])
def test_instance_that_is_deleted_during_the_copy_is_left_out(
    store: Store,
    directory: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notices: bool,
) -> None:
    record = add_stopped(store, directory, "one")
    module = importlib.import_module("minicloud.databases.snapshot")
    copy_files = module._copy_files

    def delete_then_copy(source: Path, output: object) -> None:
        if not notices:
            copy_files(source, output)
        shutil.rmtree(source)
        if notices:
            copy_files(source, output)

    monkeypatch.setattr(module, "_copy_files", delete_then_copy)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    with snapshot(directory, scratch, 0) as files:
        assert set(files) == {DATABASE}
        assert not (directory / record.directory).exists()


def test_restored_instance_that_was_never_started_is_copied(
    store: Store, directory: Path, tmp_path: Path
) -> None:
    store.finish_password(add(store, "one").name, "first")
    record = store.get("one")
    (directory / record.directory).mkdir()
    (directory / record.directory / "backup.tar").write_text("contents")
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    with snapshot(directory, scratch, 0) as files:
        path, _ = files[f"{record.directory}/backup.tar"]
        assert path.read_text() == "contents"


def test_reason_for_a_failed_copy_is_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    async def fail() -> bytes:
        process = await asyncio.create_subprocess_exec(
            *("sh", "-c", "echo some data; echo no space left >&2; exit 1"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        ours, theirs = socket.socketpair()
        _, writer = await asyncio.open_connection(sock=theirs)
        await send_copy("recipes", process, writer)
        writer.close()
        with ours:
            return ours.recv(1000)

    with caplog.at_level(logging.WARNING):
        answer = asyncio.run(fail())

    # Without the empty block that marks the end
    assert answer == (10).to_bytes(4, "big") + b"some data\n"
    assert "recipes" in caplog.text
    assert "no space left" in caplog.text
