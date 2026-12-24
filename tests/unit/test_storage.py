"""The storage component on its own, for cases that are hard to reach through HTTP."""

import itertools
from collections.abc import Iterator
from pathlib import Path

import pytest

from minicloud.storage import (
    BucketNotFound,
    DataDirectoryInUse,
    ObjectInfo,
    ObjectProperties,
    Storage,
)

PROPERTIES = ObjectProperties("text/plain")


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[Storage]:
    storage = Storage(tmp_path)
    storage.create_bucket("bucket")
    yield storage
    storage.close()


def put(storage: Storage, key: str, body: bytes = b"") -> None:
    with storage.create_upload("bucket", key, PROPERTIES) as upload:
        upload.write(body)
        upload.commit()


def stored_files(directory: Path) -> list[Path]:
    return list((directory / "objects").iterdir())


def expected_listing(keys: set[str], prefix: str, delimiter: str, after: str) -> list[str]:
    """The definition of a listing, written the slow and obvious way."""
    names = set()
    for key in keys:
        if key.startswith(prefix):
            rest = key.removeprefix(prefix)
            grouped = delimiter and delimiter in rest
            names.add(prefix + rest.split(delimiter)[0] + delimiter if grouped else key)
    return sorted((name for name in names if name > after), key=str.encode)


def strings(alphabet: str, longest: int) -> list[str]:
    """Every string up to a length, including the empty one."""
    return [
        "".join(letters)
        for length in range(longest + 1)
        for letters in itertools.product(alphabet, repeat=length)
    ]


@pytest.mark.parametrize("delimiter", ["", "/", "b", "/a"])
def test_listing_matches_its_definition(storage: Storage, delimiter: str) -> None:
    # Leaving some keys out makes gaps, so that `after` and `prefix` are not always real keys.
    keys = set(strings("ab/", 4)[1::3])
    for key in keys:
        put(storage, key)

    for prefix, after, limit in itertools.product(strings("ab/", 2), strings("ab/", 3), (1, 4)):
        listing = storage.list_objects(
            "bucket", prefix=prefix, delimiter=delimiter, after=after, limit=limit
        )
        names = [entry.key if isinstance(entry, ObjectInfo) else entry for entry in listing.entries]
        expected = expected_listing(keys, prefix, delimiter, after)

        assert names == expected[:limit]
        assert listing.truncated == (len(expected) > limit)


def test_replaced_deleted_and_abandoned_files_are_removed(storage: Storage, tmp_path: Path) -> None:
    put(storage, "key", b"first")
    put(storage, "key", b"second")
    assert len(stored_files(tmp_path)) == 1

    with storage.create_upload("bucket", "key", PROPERTIES) as upload:
        upload.write(b"abandoned")
    assert len(stored_files(tmp_path)) == 1

    storage.delete_objects("bucket", ["key"])
    assert stored_files(tmp_path) == []


def test_open_object_stays_readable_after_it_is_deleted(storage: Storage) -> None:
    put(storage, "key", b"body")

    _, file = storage.open_object("bucket", "key")
    with file:
        storage.delete_objects("bucket", ["key"])

        assert file.read() == b"body"


def test_bucket_deleted_during_an_upload(storage: Storage, tmp_path: Path) -> None:
    with (
        pytest.raises(BucketNotFound),
        storage.create_upload("bucket", "key", PROPERTIES) as upload,
    ):
        storage.delete_bucket("bucket")
        upload.commit()

    assert stored_files(tmp_path) == []


def test_files_left_by_a_crash_are_removed_at_startup(tmp_path: Path) -> None:
    first = Storage(tmp_path)
    first.create_bucket("bucket")
    put(first, "key", b"body")
    (tmp_path / "objects" / "leftover").write_bytes(b"partial")
    first.close()

    second = Storage(tmp_path)

    assert len(stored_files(tmp_path)) == 1
    _, file = second.open_object("bucket", "key")
    with file:
        assert file.read() == b"body"
    second.close()


def test_two_servers_cannot_share_a_data_directory(storage: Storage, tmp_path: Path) -> None:
    """The second would remove the files of the first one's unfinished uploads."""
    with pytest.raises(DataDirectoryInUse):
        Storage(tmp_path)
