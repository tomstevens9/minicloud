"""What `check-upgrade` says about the data of older, equal and newer versions."""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from minicloud.database import Database, NewerDataDirectory
from minicloud.upgrade_check import CheckError, find_changes

ROOT = Path(__file__).parents[2]
FIRST = "CREATE TABLE things (name TEXT) STRICT; INSERT INTO things VALUES ('kept');"
SECOND = "ALTER TABLE things ADD COLUMN size INTEGER;"


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """Two components, as a server that knows only the first step has left them."""
    for name in ("storage", "identity"):
        directory = tmp_path / "data" / name
        directory.mkdir(parents=True)
        Database(directory / "metadata.sqlite3", [FIRST]).close()
    return tmp_path / "data"


def contents(directory: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def test_nothing_changes_for_the_same_version(data: Path) -> None:
    assert find_changes(data, {"storage": [FIRST], "identity": [FIRST]}, 0) == []


def test_changes_are_found_without_making_them(data: Path) -> None:
    before = contents(data)

    changes = find_changes(
        data, {"storage": [FIRST, SECOND], "identity": [FIRST], "queues": [FIRST]}, 0
    )

    assert changes == ["storage: 1 to 2", "queues: new"]
    assert contents(data) == before
    assert not (data / "queues").exists()


def test_what_a_running_server_has_just_written_is_copied_too(data: Path) -> None:
    with closing(Database(data / "storage" / "metadata.sqlite3", [FIRST])) as database:
        with database.transaction() as rows:
            rows.execute("INSERT INTO things VALUES (NULL)")
        steps = [
            FIRST,
            "CREATE TABLE new (name TEXT NOT NULL); INSERT INTO new SELECT name FROM things;",
        ]

        with pytest.raises(sqlite3.IntegrityError):
            find_changes(data, {"storage": steps, "identity": [FIRST]}, 0)


def test_step_that_fails_on_the_real_data_is_noticed(data: Path) -> None:
    before = contents(data)

    with pytest.raises(sqlite3.Error):
        find_changes(data, {"storage": [FIRST, "DROP TABLE missing;"], "identity": [FIRST]}, 0)

    assert contents(data) == before


def test_newer_data_is_refused(data: Path) -> None:
    Database(data / "identity" / "metadata.sqlite3", [FIRST, SECOND]).close()

    with pytest.raises(NewerDataDirectory):
        find_changes(data, {"storage": [FIRST], "identity": [FIRST]}, 0)


def test_component_that_this_version_would_ignore_is_refused(data: Path) -> None:
    with pytest.raises(CheckError, match="doesn't know about: identity"):
        find_changes(data, {"storage": [FIRST]}, 0)


def test_other_directories_are_ignored(data: Path) -> None:
    (data / "lost+found").mkdir()

    assert find_changes(data, {"storage": [FIRST], "identity": [FIRST]}, 0) == []


def test_empty_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CheckError, match="not a data directory"):
        find_changes(tmp_path, {"storage": [FIRST]}, 0)


def test_too_little_space_is_refused(data: Path) -> None:
    free = shutil.disk_usage(data).total

    with pytest.raises(CheckError, match="not enough space"):
        find_changes(data, {"storage": [FIRST], "identity": [FIRST]}, free)


def check_upgrade(data: Path, *options: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "minicloud", "check-upgrade", "--data-dir", data, *options],
        env=os.environ
        | {"MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin", "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret"},
        check=False,
        capture_output=True,
        text=True,
    )


def test_command_knows_every_component(tmp_path: Path) -> None:
    """One that is missing from it would be refused as unknown, or never be reported as new."""
    names = {path.parent.name for path in (ROOT / "src" / "minicloud").glob("*/schema.py")}
    storage = tmp_path / "storage"
    storage.mkdir()
    # Milestone 1 recorded no version.
    sqlite3.connect(storage / "metadata.sqlite3").close()
    (storage / "metadata.sqlite3").touch()

    result = check_upgrade(tmp_path, "--min-free-mib", "0")

    assert result.returncode == 0, result.stderr
    lines = dict(line.split(": ") for line in result.stdout.splitlines())
    assert lines.keys() == names
    assert lines.pop("storage").startswith("0 to ")
    assert set(lines.values()) == {"new"}


@pytest.mark.parametrize("option", ["--max-functions=0", "--no-such-option"])
def test_command_refuses_settings_that_the_server_would_refuse(data: Path, option: str) -> None:
    result = check_upgrade(data, option)

    assert result.returncode != 0
    assert option.split("=")[0] in result.stderr
    assert result.stdout == ""
