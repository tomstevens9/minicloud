"""Checking a restored backup, with each kind of damage that it should find."""

import base64
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Callable
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest

from minicloud import (
    databases,
    events,
    functions,
    identity,
    parameters,
    registry,
    services,
    storage,
)
from minicloud.database import Database
from minicloud.databases.store import Store as DatabaseStore
from minicloud.events import schema as events_schema
from minicloud.functions import schema as functions_schema
from minicloud.identity import AccessKey, Identity
from minicloud.parameters import Parameters
from minicloud.registry import Registry
from minicloud.services.store import Store as ServiceStore
from minicloud.storage import CompletedPart, ObjectProperties, Storage
from minicloud.verification import Findings, verify

CHECKS = {
    "storage": storage.verify,
    "identity": identity.verify,
    "functions": functions.verify,
    "parameters": parameters.verify,
    "registry": registry.verify,
    "events": events.verify,
    "databases": databases.verify,
    "services": services.verify,
}
MIN_PART = 5 * 1024 * 1024


def write_tar(path: Path, *names: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w") as tar:
        for name in names:
            member = tarfile.TarInfo(name)
            member.size = 1000
            tar.addfile(member, BytesIO(bytes(1000)))


def fill_storage(directory: Path) -> None:
    with closing(Storage(directory)) as objects:
        objects.create_bucket("bucket")
        for key, keep in ("plain", False), ("with crc32", True), ("empty", True):
            properties = ObjectProperties("text/plain", keep_crc32=keep)
            with objects.create_upload("bucket", key, properties) as upload:
                upload.write(b"" if key == "empty" else key.encode())
                upload.commit()
        for key in "parts", "unfinished":
            properties = ObjectProperties("text/plain", keep_crc32=True)
            upload_id = objects.start_upload("bucket", key, properties).id
            parts = []
            for number, body in enumerate([bytes(MIN_PART), b"the end"], 1):
                with objects.create_part("bucket", key, upload_id, number) as upload:
                    upload.write(body)
                    upload.commit()
                    parts.append(CompletedPart(number, upload.digests().md5))
            if key == "parts":
                objects.complete_upload("bucket", key, upload_id, parts)


def fill_registry(directory: Path) -> None:
    images = Registry(directory, "home-1", "127.0.0.1:9000")
    images.create_repository("app")
    digest = f"sha256:{hashlib.sha256(b'config').hexdigest()}"
    upload = images.start_upload("app")
    with images.using(upload):
        upload.write(b"config")
        images.finish_upload("app", upload, digest)
    config = {"mediaType": "application/json", "digest": digest}
    manifest = json.dumps({"schemaVersion": 2, "config": config, "layers": []}).encode()
    images.put_manifest("app", "latest", manifest, "application/vnd.oci.image.manifest.v1+json")


def fill_functions(directory: Path) -> None:
    (directory / "code").mkdir(parents=True)
    (directory / "code" / "file").write_bytes(b"code")
    checksum = base64.b64encode(hashlib.sha256(b"code").digest()).decode()
    with (
        closing(Database(directory / "metadata.sqlite3", functions_schema.STEPS)) as database,
        database.transaction() as rows,
    ):
        rows.execute(
            "INSERT INTO functions VALUES ('hello', 'h', 'r', 3, 128, '{}', 'file', 4, ?, 0)",
            (checksum,),
        )


def fill_databases(directory: Path) -> None:
    with closing(DatabaseStore(directory)) as store:
        for number, name in enumerate(["running", "stopped"]):
            record = store.add(
                name=name,
                instance_class="db.t4g.micro",
                storage=20,
                user="master",
                database=None,
                port=5432 + number,
                version="18.7",
                verifier="secret",
            )
            # pg_basebackup and our own copy of a stopped instance name files differently.
            start = "" if name == "running" else "./"
            names = [f"{start}PG_VERSION", f"{start}global/pg_control"]
            write_tar(directory / record.directory / "backup.tar", *names)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """What restoring a backup with some of everything leaves."""
    source = tmp_path / "source"
    fill_storage(source / "storage")
    fill_registry(source / "registry")
    fill_functions(source / "functions")
    fill_databases(source / "databases")
    Identity(AccessKey("admin", "secret"), source / "identity").close()
    Parameters(source / "parameters", "home-1")
    (source / "events").mkdir()
    Database(source / "events" / "metadata.sqlite3", events_schema.STEPS).close()
    ServiceStore(source / "services").close()
    write_tar(source / "services" / "volumes" / "photos" / "backup.tar", "./photo.jpg")
    # Some of these are still open, so their latest changes are only in SQLite's log. A backup has
    # everything in one file.
    for path in source.glob("*/metadata.sqlite3"):
        with closing(sqlite3.connect(path)) as database:
            database.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    data_dir = tmp_path / "data"
    shutil.copytree(source, data_dir, ignore=shutil.ignore_patterns("*-wal", "*-shm"))
    return data_dir


def change(data_dir: Path, component: str, statement: str) -> None:
    with closing(sqlite3.connect(data_dir / component / "metadata.sqlite3")) as database:
        database.execute(statement)
        database.commit()


def flip(path: Path) -> None:
    contents = path.read_bytes()
    path.write_bytes(bytes([contents[0] ^ 1]) + contents[1:])


def replace(path: Path) -> None:
    path.write_bytes(b"other")


def test_everything_is_checked(data_dir: Path) -> None:
    findings = verify(data_dir, CHECKS)

    assert findings.problems == []
    assert findings.checked == {
        "metadata databases": 8,
        "objects": 4,
        "parts of unfinished uploads": 2,
        "functions": 1,
        "image layers": 1,
        "images": 1,
        "archives of databases": 2,
        "archives of volumes": 1,
    }


@pytest.mark.parametrize(
    ("files", "damage", "problem", "count"),
    [
        # Four objects, and the two parts of an unfinished upload.
        ("storage/objects/*", Path.unlink, "storage: {} can't be read", 6),
        ("storage/objects/*", replace, "storage: {} doesn't match", 6),
        ("registry/layers/*", Path.unlink, "registry: the layer sha256:{} can't be read", 1),
        ("registry/layers/*", flip, "registry: the layer sha256:{} doesn't match", 1),
        ("functions/code/*", Path.unlink, "functions: the code of hello can't be read", 1),
        ("functions/code/*", flip, "functions: the code of hello doesn't match", 1),
        ("databases/*/backup.tar", Path.unlink, "databases: the database {} has no file", 2),
        ("databases/*/backup.tar", flip, "databases: the archive of the database {} is", 2),
        ("services/volumes/*/backup.tar", Path.unlink, "services: the volume photos has no", 1),
        ("services/volumes/*/backup.tar", flip, "services: the archive of the volume photos", 1),
        ("*/metadata.sqlite3", Path.unlink, "{}there is no database", 8),
        ("*/metadata.sqlite3", replace, "{}file is not a database", 8),
    ],
)
def test_damaged_file_is_found(
    data_dir: Path, files: str, damage: Callable[[Path], object], problem: str, count: int
) -> None:
    for path in list(data_dir.glob(files)):
        damage(path)

    problems = verify(data_dir, CHECKS).problems

    assert len(problems) == count, problems
    start, _, end = problem.partition("{}")
    assert all(found.startswith(start) and end in found for found in problems), problems


@pytest.mark.parametrize(
    ("component", "statement", "problem"),
    [
        (
            "storage",
            "UPDATE objects SET crc32 = 'AAAAAA==' WHERE key = CAST('with crc32' AS BLOB)",
            "storage: the object 'with crc32' in bucket doesn't match its checksum",
        ),
        (
            "storage",
            "DELETE FROM object_files WHERE key = CAST('plain' AS BLOB)",
            "storage: the object 'plain' in bucket has 0 files instead of 1",
        ),
        (
            "storage",
            "DELETE FROM object_files WHERE key = CAST('parts' AS BLOB) AND position = 0",
            "storage: the object 'parts' in bucket doesn't match its checksum",
        ),
        (
            "storage",
            "UPDATE objects SET size = 1 WHERE key = CAST('empty' AS BLOB)",
            "storage: the object 'empty' in bucket doesn't match its checksum",
        ),
        (
            "identity",
            "INSERT INTO policies VALUES ('nobody', 'policy', '{}')",
            "identity: a row of policies refers to something that is missing",
        ),
    ],
)
def test_contradiction_in_a_database_is_found(
    data_dir: Path, component: str, statement: str, problem: str
) -> None:
    change(data_dir, component, statement)

    assert verify(data_dir, CHECKS).problems == [problem]


def test_changed_image_is_found(data_dir: Path) -> None:
    change(data_dir, "registry", "UPDATE images SET manifest = X'00'")

    [problem] = verify(data_dir, CHECKS).problems

    assert problem.startswith("registry: the image sha256:")


def test_damaged_index_is_found(data_dir: Path) -> None:
    """Only a full check of the database notices this. Reading the table still works."""
    path = data_dir / "events" / "metadata.sqlite3"
    with closing(sqlite3.connect(path)) as database:
        database.execute(
            "INSERT INTO events (id, number, function, payload, queued_at) "
            "VALUES ('id', 1, 'f', '{}', 0)"
        )
        database.commit()
        [root] = database.execute(
            "SELECT rootpage FROM sqlite_schema WHERE name = 'events_by_time'"
        ).fetchone()
        [page_size] = database.execute("PRAGMA page_size").fetchone()
        database.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    with path.open("r+b") as file:
        # The number of entries on the page
        file.seek((root - 1) * page_size + 3)
        file.write(b"\0\0")

    problems = verify(data_dir, CHECKS).problems

    assert problems
    assert all(problem.startswith("events: the database is damaged") for problem in problems)


def test_archive_without_an_important_file_is_found(data_dir: Path) -> None:
    for path in data_dir.glob("databases/*/backup.tar"):
        write_tar(path, "PG_VERSION")

    assert sorted(verify(data_dir, CHECKS).problems) == [
        "databases: the database running has no global/pg_control",
        "databases: the database stopped has no global/pg_control",
    ]


def test_archive_that_gnu_tar_made_can_be_read(tmp_path: Path) -> None:
    """Volumes are copied with it, and can have any kind of file, also with holes."""
    files = tmp_path / "files"
    files.mkdir()
    with (files / "holes").open("wb") as file:
        file.truncate(10_000_000)
    (files / ("long" * 50)).write_text("text")
    (files / "link").symlink_to("nowhere")
    (files / b"not UTF-8 \xff".decode(errors="surrogateescape")).touch()
    tar = shutil.which("tar")
    assert tar
    archive = tmp_path / "volumes" / "photos" / "backup.tar"
    archive.parent.mkdir(parents=True)
    options = ["--create", "--numeric-owner", "--sparse", f"--file={archive}"]
    subprocess.run([tar, *options, f"--directory={files}", "."], check=True)
    ServiceStore(tmp_path).close()

    findings = Findings()
    services.verify(tmp_path, findings)

    assert findings.problems == []
    assert findings.checked["archives of volumes"] == 1


def run(data_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "minicloud", "verify", "--data-dir", data_dir],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_command_refuses_the_data_of_a_server(data_dir: Path) -> None:
    result = run(data_dir)

    assert result.returncode == 1
    assert "a server has used" in result.stderr


def test_command_reports_the_first_problems_and_their_number(data_dir: Path) -> None:
    (data_dir / "storage" / "lock").unlink()
    with closing(sqlite3.connect(data_dir / "storage" / "metadata.sqlite3")) as database:
        for number in range(30):
            database.execute(
                "INSERT INTO objects VALUES "
                "('bucket', CAST(? AS BLOB), 0, '', NULL, 'text/plain', NULL, '{}', 0)",
                (f"without a file\n{number}",),
            )
        database.commit()

    result = run(data_dir)

    assert result.returncode == 1
    assert "34 objects" in result.stdout
    *problems, last = result.stderr.splitlines()
    assert len(problems) == 20
    assert all(problem.startswith("minicloud: storage: the object ") for problem in problems)
    assert last == "minicloud: the backup is damaged. Problems found: 30"


@pytest.mark.parametrize(
    ("state", "message"),
    [("newer", "newer version"), ("interrupted", "interrupted"), ("missing", "no database")],
)
def test_command_explains_what_it_cannot_check(data_dir: Path, state: str, message: str) -> None:
    (data_dir / "storage" / "lock").unlink()
    if state == "newer":
        change(data_dir, "events", "PRAGMA user_version = 1000")
    elif state == "interrupted":
        (data_dir / "unfinished-restore").mkdir()
    else:
        shutil.rmtree(data_dir)

    result = run(data_dir)

    assert result.returncode == 1
    assert result.stderr.startswith("minicloud: ")
    assert "Traceback" not in result.stderr
    assert message in result.stderr
    if state == "missing":
        assert not data_dir.exists()
