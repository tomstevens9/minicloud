"""What the databases component does that needs no container."""

import os
import shutil
import tarfile
from collections.abc import Iterator
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest

from minicloud.databases import snapshot
from minicloud.databases.keeper import Space
from minicloud.databases.store import DATABASE, Goal, Record, Store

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


# Space


def test_size_counts_what_files_claim_to_have(tmp_path: Path) -> None:
    instance = tmp_path / "instance"
    instance.mkdir()
    space = Space(tmp_path, min_free=0)
    with (instance / "table").open("wb") as file:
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
