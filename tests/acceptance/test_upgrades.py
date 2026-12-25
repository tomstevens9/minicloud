"""Opening data directories written by older and newer servers.

SPEC.md: "the database records its schema version. A newer server upgrades an older data directory
without losing data. An older server refuses to open a newer one."

The version is SQLite's own `user_version`: https://www.sqlite.org/pragma.html#pragma_user_version
"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from conftest import Installation

# Written by the server from milestone 1, which recorded no version.
MILESTONE_1 = Path(__file__).parent / "data" / "milestone-1"

NEWER_VERSION = 1_000_000


def database(installation: Installation) -> Path:
    return installation.data_dir / "storage" / "metadata.sqlite3"


def schema_version(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection:
        version: int = connection.execute("PRAGMA user_version").fetchone()[0]
        return version


def set_schema_version(path: Path, version: int) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(f"PRAGMA user_version = {version:d}")


def test_data_from_milestone_1_is_kept(installation: Installation) -> None:
    shutil.copytree(MILESTONE_1, installation.data_dir, dirs_exist_ok=True)
    assert schema_version(database(installation)) == 0

    # The second time, the directory has already been upgraded.
    for _ in range(2):
        with installation.run() as server:
            s3 = server.client()
            buckets = [bucket["Name"] for bucket in s3.list_buckets()["Buckets"]]
            keys = [entry["Key"] for entry in s3.list_objects_v2(Bucket="photos")["Contents"]]
            got = s3.get_object(Bucket="photos", Key="holiday/caf\u00e9.txt")

            assert buckets == ["empty", "photos"]
            assert keys == ["empty-object", "holiday/caf\u00e9.txt"]
            assert got["Body"].read() == b"written by milestone 1"
            assert got["ContentType"] == "text/plain"
            assert got["ContentEncoding"] == "identity"
            assert got["Metadata"] == {"rating": "5"}
            assert got["ETag"] == '"de2a20cf1808516c50b64f24192d534c"'
            assert got["ChecksumCRC32"] == "o68Feg=="
            assert got["LastModified"] == datetime.fromtimestamp(1_798_205_168, UTC)
            assert s3.get_object(Bucket="photos", Key="empty-object")["Body"].read() == b""

    assert schema_version(database(installation)) > 0


def test_data_from_a_newer_server_is_refused_and_unchanged(installation: Installation) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.put_object(Bucket="bucket", Key="key", Body=b"body")
    version = schema_version(database(installation))
    set_schema_version(database(installation), NEWER_VERSION)
    # Startup removes files that the database doesn't mention. A newer server may keep some that
    # this one doesn't know about, so it must not get that far.
    unknown = installation.data_dir / "storage" / "objects" / "from-a-newer-server"
    unknown.write_bytes(b"precious")
    before = {
        path: path.read_bytes() for path in installation.data_dir.rglob("*") if path.is_file()
    }

    with (
        pytest.raises(pytest.fail.Exception, match="exited with status 1") as caught,
        installation.run(),
    ):
        pass

    # A message for the person starting the server, not a traceback.
    assert "newer" in str(caught.value)
    assert "Traceback" not in str(caught.value)
    assert {path: path.read_bytes() for path in before} == before
    set_schema_version(database(installation), version)
    with installation.run() as server:
        assert server.client().get_object(Bucket="bucket", Key="key")["Body"].read() == b"body"
