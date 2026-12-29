"""Backing up a running server, and restoring the backup.

    python -m minicloud backup --data-dir DIR FILE
    python -m minicloud restore --data-dir DIR FILE

A backup is one file. SPEC.md: "a backup taken during uploads and deletes restores to a server
where every listed object can be read and matches its checksum. Restoring over existing data is
refused." It also says that only the backup's owner may read it, because it contains secret keys.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import secrets
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import pytest
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Installation

MIB = 1024 * 1024


def run(
    command: Literal["backup", "restore"], data_dir: Path, file: Path
) -> subprocess.CompletedProcess[str]:
    """Run a command as a user would. It needs no credentials."""
    return subprocess.run(
        [sys.executable, "-m", "minicloud", command, "--data-dir", data_dir, file],
        check=False,
        capture_output=True,
        text=True,
        umask=0o022,  # what most systems use, which lets other users read new files
        timeout=60,
    )


def succeed(command: Literal["backup", "restore"], data_dir: Path, file: Path) -> None:
    result = run(command, data_dir, file)
    assert result.returncode == 0, result.stderr


def assert_refused(result: subprocess.CompletedProcess[str]) -> None:
    """A message for the person running the command, not a traceback."""
    assert result.returncode == 1
    assert result.stderr.startswith("minicloud: ")
    assert "Traceback" not in result.stderr


def restored(installation: Installation, backup: Path, name: str = "restored") -> Installation:
    """Restore a backup to a new directory."""
    data_dir = backup.parent / name
    succeed("restore", data_dir, backup)
    return type(installation)(data_dir, backup.parent / f"{name}.log")


def contents(directory: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def fill(installation: Installation) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.put_object(Bucket="bucket", Key="key", Body=b"recognisable" * 1000)


# What is in a backup


def test_everything_is_restored(installation: Installation, tmp_path: Path) -> None:
    backup = tmp_path / "backup"
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.create_bucket(Bucket="empty")
        s3.put_object(
            Bucket="bucket",
            Key="a/../\u00e9",
            Body=b"body",
            ContentType="image/png",
            Metadata={"rating": "5"},
        )
        upload_id = s3.create_multipart_upload(Bucket="bucket", Key="unfinished")["UploadId"]
        part = s3.upload_part(
            Bucket="bucket", Key="unfinished", UploadId=upload_id, PartNumber=1, Body=b"part"
        )
        user = server.create_user("reader")
        user.set_policy({"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"})
        before = s3.head_object(Bucket="bucket", Key="a/../\u00e9", ChecksumMode="ENABLED")

        succeed("backup", installation.data_dir, backup)

    with restored(installation, backup).run() as server:
        s3 = server.client()
        reader = server.client(
            access_key_id=user.access_key_id, secret_access_key=user.secret_access_key
        )
        after = reader.get_object(Bucket="bucket", Key="a/../\u00e9")
        assert after["Body"].read() == b"body"
        assert after["ContentType"] == "image/png"
        assert after["Metadata"] == {"rating": "5"}
        assert after["ETag"] == before["ETag"]
        assert after["LastModified"] == before["LastModified"]
        assert after["ChecksumCRC32"] == before["ChecksumCRC32"]
        assert [bucket["Name"] for bucket in s3.list_buckets()["Buckets"]] == ["bucket", "empty"]
        s3.complete_multipart_upload(
            Bucket="bucket",
            Key="unfinished",
            UploadId=upload_id,
            MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
        )
        assert s3.get_object(Bucket="bucket", Key="unfinished")["Body"].read() == b"part"


def test_stopped_server_can_be_backed_up(installation: Installation, tmp_path: Path) -> None:
    fill(installation)

    succeed("backup", installation.data_dir, tmp_path / "backup")

    with restored(installation, tmp_path / "backup").run() as server:
        body = server.client().get_object(Bucket="bucket", Key="key")["Body"].read()
        assert body == b"recognisable" * 1000


class Changes:
    """Uploads, overwrites and deletes objects from several threads until told to stop.

    Each object's metadata has the SHA-256 of its body, to compare after restoring.
    """

    def __init__(self, s3: S3Client) -> None:
        self._s3 = s3
        self._stopping = threading.Event()
        self._pool = ThreadPoolExecutor()
        self.finished = 0
        self._threads = [self._pool.submit(self._repeat) for _ in range(4)]

    def stop(self) -> None:
        self._stopping.set()
        self._pool.shutdown()
        for thread in self._threads:
            thread.result()

    def _repeat(self) -> None:
        while not self._stopping.is_set():
            key = f"changing/{secrets.randbelow(12)}"
            action = secrets.choice(["put", "put", "delete", "multipart"])
            if action == "delete":
                self._s3.delete_object(Bucket="bucket", Key=key)
            elif action == "put":
                put(self._s3, key, secrets.token_bytes(secrets.randbelow(MIB)))
            else:
                self._multipart(key, [secrets.token_bytes(5 * MIB), secrets.token_bytes(1000)])
            self.finished += 1

    def _multipart(self, key: str, bodies: list[bytes]) -> None:
        digest = hashlib.sha256(b"".join(bodies)).hexdigest()
        upload_id = self._s3.create_multipart_upload(
            Bucket="bucket", Key=key, Metadata={"digest": digest}
        )["UploadId"]
        etags = [
            self._s3.upload_part(
                Bucket="bucket", Key=key, UploadId=upload_id, PartNumber=number, Body=body
            )["ETag"]
            for number, body in enumerate(bodies, 1)
        ]
        self._s3.complete_multipart_upload(
            Bucket="bucket",
            Key=key,
            UploadId=upload_id,
            MultipartUpload={
                "Parts": [{"PartNumber": n, "ETag": etag} for n, etag in enumerate(etags, 1)]
            },
        )


def put(s3: S3Client, key: str, body: bytes) -> None:
    s3.put_object(
        Bucket="bucket", Key=key, Body=body, Metadata={"digest": hashlib.sha256(body).hexdigest()}
    )


@pytest.mark.timeout(180)
def test_backup_during_uploads_and_deletes_is_consistent(
    installation: Installation, tmp_path: Path
) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        # Enough for the backups to take a while.
        for number in range(20):
            put(s3, f"unchanging/{number:02}", secrets.token_bytes(5 * MIB))
        changes = Changes(s3)
        try:
            for number in range(3):
                put(s3, f"before-backup/{number}", b"acknowledged before the backup started")
                finished = changes.finished
                succeed("backup", installation.data_dir, tmp_path / f"backup-{number}")
                assert changes.finished > finished, "nothing changed during the backup"
        finally:
            changes.stop()

    for number in range(3):
        copy = restored(installation, tmp_path / f"backup-{number}", f"restored-{number}")
        with copy.run() as server:
            s3 = server.client()
            keys = [entry["Key"] for entry in s3.list_objects_v2(Bucket="bucket")["Contents"]]
            for key in keys:
                got = s3.get_object(Bucket="bucket", Key=key)
                assert hashlib.sha256(got["Body"].read()).hexdigest() == got["Metadata"]["digest"]
        assert [key for key in keys if not key.startswith("changing/")] == [
            *(f"before-backup/{earlier}" for earlier in range(number + 1)),
            *(f"unchanging/{unchanging:02}" for unchanging in range(20)),
        ]


@pytest.mark.timeout(120)
def test_backup_does_not_keep_deleted_objects_on_disk(
    installation: Installation, tmp_path: Path
) -> None:
    """The backup may delay removing files, but only until it has finished."""
    objects = installation.data_dir / "storage" / "objects"
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        changes = Changes(s3)
        try:
            succeed("backup", installation.data_dir, tmp_path / "backup")
        finally:
            changes.stop()

        for entry in s3.list_objects_v2(Bucket="bucket").get("Contents", []):
            s3.delete_object(Bucket="bucket", Key=entry["Key"])

        deadline = time.monotonic() + 10
        while list(objects.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert list(objects.iterdir()) == []


# Keeping backups private


def test_only_the_owner_can_read_a_backup_or_what_it_restores(
    installation: Installation, tmp_path: Path
) -> None:
    backup = tmp_path / "backup"
    with installation.run() as server:
        user = server.create_user()
        result = run("backup", installation.data_dir, backup)

    assert result.returncode == 0
    assert user.secret_access_key not in result.stdout + result.stderr
    data_dir = restored(installation, backup).data_dir
    paths = [backup, data_dir, *data_dir.rglob("*")]
    modes = {str(path): oct(stat.S_IMODE(path.stat().st_mode)) for path in paths}
    assert {path: mode for path, mode in modes.items() if int(mode, 8) & 0o077} == {}


# Refusals


@pytest.mark.parametrize("existing", ["a data directory", "an unrelated file"])
def test_restoring_over_existing_data_is_refused(
    installation: Installation, tmp_path: Path, existing: str
) -> None:
    fill(installation)
    backup = tmp_path / "backup"
    succeed("backup", installation.data_dir, backup)
    target = tmp_path / "target"
    if existing == "a data directory":
        succeed("restore", target, backup)
    else:
        target.mkdir()
        (target / "notes.txt").write_text("precious")
    before = contents(target)

    assert_refused(run("restore", target, backup))

    assert contents(target) == before


def test_restoring_to_an_empty_directory(installation: Installation, tmp_path: Path) -> None:
    """systemd creates the service's data directory, so it can exist already."""
    fill(installation)
    succeed("backup", installation.data_dir, tmp_path / "backup")
    (tmp_path / "restored").mkdir()

    with restored(installation, tmp_path / "backup").run() as server:
        assert server.client().list_objects_v2(Bucket="bucket")["KeyCount"] == 1


@pytest.mark.parametrize("damage", ["cut short", "changed", "not a backup"])
def test_damaged_backup_is_refused(installation: Installation, tmp_path: Path, damage: str) -> None:
    """Nothing is left behind that a server could be started on."""
    fill(installation)
    backup = tmp_path / "backup"
    succeed("backup", installation.data_dir, backup)
    original = backup.read_bytes()
    damaged = {
        "cut short": original[: len(original) // 2],
        "changed": original.replace(b"recognisable", b"recognizable", 1),
        "not a backup": json.dumps({"not": "a backup"}).encode(),
    }[damage]
    assert damaged != original
    backup.write_bytes(damaged)
    target = tmp_path / "target"

    assert_refused(run("restore", target, backup))

    assert not target.exists() or list(target.iterdir()) == []


def test_backup_never_replaces_a_file(installation: Installation, tmp_path: Path) -> None:
    fill(installation)
    backup = tmp_path / "backup"
    backup.write_bytes(b"last week's backup")

    assert_refused(run("backup", installation.data_dir, backup))

    assert backup.read_bytes() == b"last week's backup"


@pytest.mark.parametrize("exists", [True, False])
def test_backup_of_something_else_is_refused(tmp_path: Path, exists: bool) -> None:
    """Such as a misspelt path, which must not produce an empty backup that looks fine."""
    data_dir = tmp_path / "misspelt"
    if exists:
        data_dir.mkdir()

    assert_refused(run("backup", data_dir, tmp_path / "backup"))

    assert not (tmp_path / "backup").exists()
    assert list(itertools.chain(tmp_path.rglob("*"))) == ([data_dir] if exists else [])
