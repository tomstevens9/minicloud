"""Backups, for cases that are hard to reach by running the commands."""

import errno
import json
import os
import shutil
import stat
import tarfile
import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, closing
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from minicloud import identity, storage
from minicloud.backup import BackupError, back_up, is_unfinished, restore
from minicloud.identity import AccessKey, Identity
from minicloud.storage import ObjectProperties, Storage

COMPONENTS = {"storage": storage.snapshot, "identity": identity.snapshot}


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """The data of a stopped server, with one object."""
    data_dir = tmp_path / "data"
    with closing(Storage(data_dir / "storage")) as objects:
        objects.create_bucket("bucket")
        with objects.create_upload("bucket", "key", ObjectProperties("text/plain")) as upload:
            upload.write(b"body")
            upload.commit()
    Identity(AccessKey("admin", "secret"), data_dir / "identity").close()
    return data_dir


def write_archive(path: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> None:
    with tarfile.open(path, "w") as tar:
        for member, contents in members:
            member.size = len(contents)
            tar.addfile(member, BytesIO(contents))


def test_object_with_a_missing_file_is_not_backed_up_silently(
    data_dir: Path, tmp_path: Path
) -> None:
    [file] = (data_dir / "storage" / "objects").iterdir()
    file.write_bytes(b"bod")

    with pytest.raises(BackupError, match="3 bytes instead of 4"):
        back_up(data_dir, tmp_path / "backup", COMPONENTS)

    file.unlink()
    with pytest.raises(BackupError, match="missing"):
        back_up(data_dir, tmp_path / "backup", COMPONENTS)
    assert [path.name for path in tmp_path.iterdir()] == ["data"]


def test_file_that_appears_during_the_backup_is_not_replaced(
    data_dir: Path, tmp_path: Path
) -> None:
    target = tmp_path / "backup"

    def snapshot(
        directory: Path, scratch: Path
    ) -> AbstractContextManager[Mapping[str, tuple[Path, int]]]:
        target.write_bytes(b"precious")
        return storage.snapshot(directory, scratch)

    with pytest.raises(BackupError, match="already exists"):
        back_up(data_dir, target, {"storage": snapshot})

    assert target.read_bytes() == b"precious"


def test_backup_that_would_fill_the_disk_is_refused(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("minicloud.backup.shutil.disk_usage", lambda _: _Usage())

    with pytest.raises(BackupError, match="not enough space"):
        back_up(data_dir, tmp_path / "backup", COMPONENTS)

    assert not (tmp_path / "backup").exists()


class _Usage:
    free = 1000


def _link(name: str) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.type = tarfile.SYMTYPE
    member.linkname = "/etc/passwd"
    return member


@pytest.mark.parametrize(
    "member",
    [
        tarfile.TarInfo("../outside"),
        tarfile.TarInfo("storage/../../outside"),
        tarfile.TarInfo("/outside"),
        tarfile.TarInfo("outside"),
        _link("storage/link"),
    ],
    ids=lambda member: member.name,
)
def test_backup_cannot_write_outside_the_data_directory(
    tmp_path: Path, member: tarfile.TarInfo
) -> None:
    write_archive(tmp_path / "backup", [(member, b"")])

    with pytest.raises(BackupError, match="damaged"):
        restore(tmp_path / "data", tmp_path / "backup")

    assert [path.name for path in tmp_path.iterdir()] == ["backup"]


@pytest.mark.parametrize("manifest", [b"[]", b"not JSON", b"{}"])
def test_backup_with_a_bad_manifest_is_refused(tmp_path: Path, manifest: bytes) -> None:
    write_archive(tmp_path / "backup", [(tarfile.TarInfo("manifest.json"), manifest)])

    with pytest.raises(BackupError):
        restore(tmp_path / "data", tmp_path / "backup")


def test_file_added_to_a_backup_is_noticed(tmp_path: Path) -> None:
    manifest = json.dumps({"format": 1, "sha256": {}}).encode()
    members = [
        (tarfile.TarInfo("storage/added"), b"added"),
        (tarfile.TarInfo("manifest.json"), manifest),
    ]
    write_archive(tmp_path / "backup", members)

    with pytest.raises(BackupError, match="damaged"):
        restore(tmp_path / "data", tmp_path / "backup")


def test_interrupted_restore_is_recognised(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While files are being moved into place, only some of the data is there."""
    back_up(data_dir, tmp_path / "backup", COMPONENTS)
    target = tmp_path / "target"
    seen = []
    rename = Path.rename

    def check_and_rename(self: Path, new: Path) -> Path:
        seen.append(is_unfinished(target))
        return rename(self, new)

    monkeypatch.setattr(Path, "rename", check_and_rename)

    restore(target, tmp_path / "backup")

    assert seen == [True, True]
    assert not is_unfinished(target)
    assert sorted(path.name for path in target.iterdir()) == ["identity", "storage"]


def _delete_object(objects: Storage) -> None:
    objects.delete_objects("bucket", ["key"])


def _replace_object(objects: Storage) -> None:
    with objects.create_upload("bucket", "key", ObjectProperties("text/plain")) as upload:
        upload.write(b"new body")
        upload.commit()


@pytest.mark.parametrize("change", [_delete_object, _replace_object])
def test_files_being_backed_up_are_not_removed(
    data_dir: Path, tmp_path: Path, change: Callable[[Storage], None]
) -> None:
    """Not even by a server that starts, which removes files the database doesn't mention."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with storage.snapshot(data_dir / "storage", scratch) as files:
        [path] = [path for name, (path, _) in files.items() if name.startswith("objects/")]
        with closing(Storage(data_dir / "storage")) as objects:
            change(objects)
        with closing(Storage(data_dir / "storage")):
            assert path.read_bytes() == b"body"

    with closing(Storage(data_dir / "storage")):
        assert not path.exists()


def test_object_overwritten_during_a_backup_survives_a_failure_to_wait_for_it(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old files are removed by a thread, once the backup has finished."""

    def fail(_: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with closing(Storage(data_dir / "storage")) as objects:
        with storage.snapshot(data_dir / "storage", scratch), monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", fail)
            _replace_object(objects)

        _, reader = objects.open_object("bucket", "key")
        with reader:
            assert reader.read() == b"new body"


@pytest.mark.alone
def test_backup_on_the_same_disk_leaves_space_for_the_server(
    data_dir: Path, tmp_path: Path
) -> None:
    free = shutil.disk_usage(tmp_path).free

    with pytest.raises(BackupError, match="not enough space"):
        back_up(data_dir, tmp_path / "backup", COMPONENTS, min_free=free)

    assert not (tmp_path / "backup").exists()
    back_up(data_dir, tmp_path / "backup", COMPONENTS, min_free=free // 2)


def test_failed_restore_keeps_what_others_put_there(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such as a server that started just after the directory was found to be empty."""
    back_up(data_dir, tmp_path / "backup", COMPONENTS)
    target = tmp_path / "target"
    target.mkdir()
    mkdir = Path.mkdir

    def write_and_mkdir(self: Path, *arguments: Any, **options: Any) -> None:
        if self.name == "unfinished-restore":
            mkdir(target / "storage")
            (target / "storage" / "precious").write_bytes(b"precious")
        mkdir(self, *arguments, **options)

    monkeypatch.setattr(Path, "mkdir", write_and_mkdir)

    with pytest.raises(BackupError, match="not empty"):
        restore(target, tmp_path / "backup")

    assert [path.name for path in target.iterdir()] == ["storage"]
    assert (target / "storage" / "precious").read_bytes() == b"precious"


def test_restore_does_not_disturb_another_one(data_dir: Path, tmp_path: Path) -> None:
    back_up(data_dir, tmp_path / "backup", COMPONENTS)
    target = tmp_path / "target"
    other = target / "unfinished-restore"
    other.mkdir(parents=True)
    (other / "file").write_bytes(b"from the other one")

    with pytest.raises(BackupError):
        restore(target, tmp_path / "backup")

    assert (other / "file").read_bytes() == b"from the other one"


def test_restore_fails_if_a_file_does_not_reach_the_disk(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    back_up(data_dir, tmp_path / "backup", COMPONENTS)
    fsync = os.fsync

    def fail_for_files(descriptor: int) -> None:
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EIO, "the disk is broken")
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fail_for_files)

    with pytest.raises(OSError, match="broken"):
        restore(tmp_path / "target", tmp_path / "backup")

    assert not (tmp_path / "target").exists()
