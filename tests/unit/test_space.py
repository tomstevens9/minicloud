"""Keeping some of the disk free."""

import errno
import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from minicloud.storage import InsufficientStorage, ObjectProperties, Storage
from minicloud.storage.space import full_disk_refused

PROPERTIES = ObjectProperties("text/plain")
MIB = 1024 * 1024


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Storage]:
    """Storage that has space for 10 MiB, however much has been written."""
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr("minicloud.storage.space.shutil.disk_usage", lambda _: usage)
    with closing(Storage(tmp_path, usage.free - 10 * MIB)) as storage:
        storage.create_bucket("bucket")
        yield storage


def test_space_is_kept_for_an_upload_until_it_is_written(storage: Storage) -> None:
    with storage.create_upload("bucket", "first", PROPERTIES, 8 * MIB) as first:
        with pytest.raises(InsufficientStorage):
            storage.create_upload("bucket", "second", PROPERTIES, 3 * MIB)
        # From here on, the disk itself has less free space.
        first.write(bytes(MIB))
        with storage.create_upload("bucket", "second", PROPERTIES, 3 * MIB):
            pass


@pytest.mark.parametrize("commit", [True, False])
def test_space_is_given_back_once(storage: Storage, commit: bool) -> None:
    with storage.create_upload("bucket", "first", PROPERTIES, 10 * MIB) as upload:
        upload.write(b"less than promised")
        if commit:
            upload.commit()

    storage.create_upload("bucket", "second", PROPERTIES, 10 * MIB)
    with pytest.raises(InsufficientStorage):
        storage.create_upload("bucket", "third", PROPERTIES, 1)


@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EDQUOT])
def test_disk_filled_by_another_program_is_reported_the_same_way(number: int) -> None:
    with pytest.raises(InsufficientStorage), full_disk_refused():
        raise OSError(number, "full")


def test_other_disk_errors_are_not_mistaken_for_a_full_disk() -> None:
    with pytest.raises(OSError, match="broken"), full_disk_refused():
        raise OSError(errno.EIO, "broken")
