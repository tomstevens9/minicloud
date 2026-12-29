"""The storage component on its own, for cases that are hard to reach through HTTP."""

import itertools
import os
import resource
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from minicloud.backup_lock import BackupLock
from minicloud.storage import (
    BucketNotFound,
    CompletedPart,
    DataDirectoryInUse,
    InvalidNotifications,
    Notification,
    ObjectExists,
    ObjectInfo,
    ObjectProperties,
    Storage,
    StorageError,
    UploadNotFound,
    schema,
    snapshot,
)

PROPERTIES = ObjectProperties("text/plain")
MIN_PART = 5 * 1024 * 1024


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


def put_part(storage: Storage, upload_id: str, number: int, body: bytes) -> CompletedPart:
    with storage.create_part("bucket", "key", upload_id, number) as upload:
        upload.write(body)
        upload.commit()
        return CompletedPart(number, upload.digests().md5)


def put_in_parts(storage: Storage, bodies: list[bytes]) -> None:
    upload_id = storage.start_upload("bucket", "key", PROPERTIES).id
    parts = [put_part(storage, upload_id, number, body) for number, body in enumerate(bodies, 1)]
    storage.complete_upload("bucket", "key", upload_id, parts)


def read(storage: Storage, key: str) -> bytes:
    _, file = storage.open_object("bucket", key)
    with file:
        return file.read()


@contextmanager
def largest_file(size: int) -> Iterator[None]:
    """Like a full disk, makes writing out buffered data fail each time it is tried."""
    before = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, before[1]))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, before)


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


def test_failing_to_remove_an_old_file_does_not_affect_the_new_one(
    storage: Storage, tmp_path: Path
) -> None:
    put(storage, "key", b"first")
    [old_file] = stored_files(tmp_path)
    # A directory can't be unlinked, so this makes the removal fail.
    old_file.unlink()
    old_file.mkdir()

    put(storage, "key", b"second")

    assert read(storage, "key") == b"second"


def test_failing_to_remove_a_file_does_not_fail_a_delete_or_a_restart(tmp_path: Path) -> None:
    first = Storage(tmp_path)
    first.create_bucket("bucket")
    put(first, "key", b"body")
    [file] = stored_files(tmp_path)
    file.unlink()
    file.mkdir()

    first.delete_objects("bucket", ["key"])
    first.close()

    second = Storage(tmp_path)
    assert second.list_objects("bucket", limit=1).entries == []
    second.close()


def test_upload_that_no_longer_fits_on_disk_leaves_no_file(
    storage: Storage, tmp_path: Path
) -> None:
    with (
        pytest.raises(OSError, match="File too large"),
        largest_file(10),
        storage.create_upload("bucket", "key", PROPERTIES) as upload,
    ):
        upload.write(b"x" * 100)
        upload.commit()

    assert stored_files(tmp_path) == []


def test_leaving_an_upload_while_it_is_being_committed(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the server is stopped, the request is cancelled but its thread carries on."""
    put(storage, "key", b"first")
    flushing, may_finish = threading.Event(), threading.Event()
    flush = os.fsync

    def slow_flush(descriptor: int) -> None:
        flush(descriptor)
        flushing.set()
        may_finish.wait(10)

    upload = storage.create_upload("bucket", "key", PROPERTIES)
    upload.write(b"second")
    monkeypatch.setattr(os, "fsync", slow_flush)
    committing = threading.Thread(target=upload.commit)
    leaving = threading.Thread(target=upload.__exit__, args=(None, None, None))
    committing.start()
    assert flushing.wait(10)
    leaving.start()
    # Long enough for a mistaken cleanup to happen. The correct one waits for the commit.
    leaving.join(0.2)
    may_finish.set()
    committing.join(10)
    leaving.join(10)

    assert read(storage, "key") == b"second"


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


def test_object_created_during_a_conditional_upload(storage: Storage, tmp_path: Path) -> None:
    with storage.create_upload("bucket", "key", PROPERTIES, replace=False) as upload:
        upload.write(b"late")
        put(storage, "key", b"first")
        with pytest.raises(ObjectExists):
            upload.commit()

    assert read(storage, "key") == b"first"
    assert len(list((tmp_path / "objects").iterdir())) == 1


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


# Multipart uploads


@pytest.mark.parametrize("last", [b"", b"the end"])
def test_reading_across_parts_from_any_position(storage: Storage, last: bytes) -> None:
    bodies = [b"a" * MIN_PART, b"b" * MIN_PART, last]
    whole = b"".join(bodies)
    put_in_parts(storage, bodies)
    edges = [0, MIN_PART, 2 * MIN_PART, len(whole)]
    near = {edge + step for edge in edges for step in (-1, 0, 1)}
    positions = {position for position in near if 0 <= position <= len(whole)}

    info, reader = storage.open_object("bucket", "key")
    with reader:
        assert info.size == len(whole)
        assert reader.read() == whole
        # Going backwards too, because a reader can be moved to an earlier part.
        for position in sorted(positions, reverse=True):
            reader.seek(position)
            assert reader.read() == whole[position:]


def test_seeking_opens_only_the_part_it_needs(storage: Storage, tmp_path: Path) -> None:
    put_in_parts(storage, [b"a" * MIN_PART, b"b" * MIN_PART, b"end"])
    # Opening either of the others would fail.
    for path in stored_files(tmp_path):
        if path.stat().st_size == MIN_PART:
            path.unlink()

    _, reader = storage.open_object("bucket", "key")
    with reader:
        reader.seek(2 * MIN_PART + 1)
        assert reader.read() == b"nd"


@pytest.mark.parametrize("change", ["delete", "replace"])
def test_parts_being_read_are_kept_until_the_last_reader_closes(
    storage: Storage, tmp_path: Path, change: str
) -> None:
    whole = b"a" * MIN_PART + b"b"
    put_in_parts(storage, [whole[:MIN_PART], whole[MIN_PART:]])
    _, first = storage.open_object("bucket", "key")
    _, second = storage.open_object("bucket", "key")
    assert first.read(1) == b"a"

    if change == "delete":
        storage.delete_objects("bucket", ["key"])
    else:
        put(storage, "key", b"new")
    remaining = 0 if change == "delete" else 1

    # The second part has not been opened yet, so its file must still be there.
    assert first.read() == whole[1:]
    first.close()
    assert len(stored_files(tmp_path)) == remaining + 2
    assert second.read() == whole
    second.close()
    second.close()
    assert len(stored_files(tmp_path)) == remaining


@pytest.mark.parametrize("ending", ["abort", "complete", "delete-bucket"])
def test_part_that_arrives_after_the_end_is_discarded(
    storage: Storage, tmp_path: Path, ending: str
) -> None:
    upload_id = storage.start_upload("bucket", "key", PROPERTIES).id
    part = put_part(storage, upload_id, 1, b"body")

    with (
        pytest.raises((UploadNotFound, BucketNotFound)),
        storage.create_part("bucket", "key", upload_id, 1) as late,
    ):
        late.write(b"late")
        match ending:
            case "abort":
                storage.abort_upload("bucket", "key", upload_id)
            case "complete":
                storage.complete_upload("bucket", "key", upload_id, [part])
            case "delete-bucket":
                storage.delete_bucket("bucket")
        late.commit()

    if ending == "complete":
        assert read(storage, "key") == b"body"
    else:
        assert stored_files(tmp_path) == []


def test_completing_twice_at_once_makes_one_object(storage: Storage, tmp_path: Path) -> None:
    """boto3 may retry while the first request is still being handled."""
    upload_id = storage.start_upload("bucket", "key", PROPERTIES).id
    part = put_part(storage, upload_id, 1, b"body")
    refusals = []

    def complete() -> None:
        try:
            storage.complete_upload("bucket", "key", upload_id, [part])
        except StorageError as error:
            refusals.append(error)

    threads = [threading.Thread(target=complete) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert [type(refusal) for refusal in refusals] == [UploadNotFound] * 3
    assert read(storage, "key") == b"body"
    assert len(stored_files(tmp_path)) == 1


def test_unfinished_parts_survive_a_restart_but_leftovers_do_not(tmp_path: Path) -> None:
    first = Storage(tmp_path)
    first.create_bucket("bucket")
    upload_id = first.start_upload("bucket", "key", PROPERTIES).id
    part = put_part(first, upload_id, 1, b"body")
    (tmp_path / "objects" / "leftover").write_bytes(b"partial")
    first.close()

    second = Storage(tmp_path)
    assert len(stored_files(tmp_path)) == 1
    second.complete_upload("bucket", "key", upload_id, [part])
    assert read(second, "key") == b"body"
    second.close()


# Startup


def test_failed_upgrade_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = Storage(tmp_path)
    first.create_bucket("bucket")
    put(first, "key", b"body")
    first.close()
    broken_step = "DROP TABLE object_files; DELETE FROM objects; SELECT * FROM no_such_table;"

    with monkeypatch.context() as patch:
        patch.setattr(schema, "STEPS", [*schema.STEPS, broken_step])
        with pytest.raises(sqlite3.OperationalError, match="no_such_table"):
            Storage(tmp_path)

    # The failed attempt must also have let go of the data directory.
    second = Storage(tmp_path)
    assert read(second, "key") == b"body"
    second.close()


def test_two_servers_cannot_share_a_data_directory(storage: Storage, tmp_path: Path) -> None:
    """The second would remove the files of the first one's unfinished uploads."""
    with pytest.raises(DataDirectoryInUse):
        Storage(tmp_path)


# Notifications


def test_event_is_kept_until_it_is_discarded(storage: Storage, tmp_path: Path) -> None:
    storage.set_notifications("bucket", [Notification("id", "function", prefix="a")])
    for key in ("a1", "b", "a2"):
        put(storage, key)
    storage.delete_objects("bucket", ["a1"])

    first, second = storage.pending_events(10)
    assert (first.key, second.key) == ("a1", "a2")
    assert first.number < second.number
    storage.discard_events([first, second])
    assert storage.pending_events(10) == []
    # Numbers are not used again, even when there are no events left.
    storage.close()
    again = Storage(tmp_path)
    put(again, "a3")
    [third] = again.pending_events(10)
    again.close()
    assert third.number > second.number


def test_failed_transaction_records_no_event(storage: Storage) -> None:
    storage.set_notifications("bucket", [Notification("id", "function")])
    with storage.create_upload("bucket", "key", PROPERTIES) as upload:
        storage.delete_bucket("bucket")
        with pytest.raises(BucketNotFound):
            upload.commit()
    assert storage.pending_events(10) == []


@pytest.mark.parametrize(
    "notifications",
    [
        pytest.param([Notification("id", "function", prefix="%ff")], id="not-UTF-8"),
        pytest.param([Notification("id", "function", prefix="a" * 1025)], id="long-filter"),
        pytest.param([Notification("i" * 256, "function")], id="long-ID"),
        pytest.param(
            [Notification(str(n), "function", prefix=f"{n:03}") for n in range(101)], id="too-many"
        ),
    ],
)
def test_impossible_notifications_are_refused(
    storage: Storage, notifications: list[Notification]
) -> None:
    with pytest.raises(InvalidNotifications):
        storage.set_notifications("bucket", notifications)
    assert storage.get_notifications("bucket") == []


def test_files_are_removed_after_a_backup_even_if_waiting_for_it_fails(
    storage: Storage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("minicloud.storage.files._TRY_AGAIN_AFTER", 0.01)
    failed = threading.Event()
    for_removal = BackupLock.for_removal

    @contextmanager
    def fail_once(lock: BackupLock, *, wait: bool) -> Iterator[None]:
        if wait and not failed.is_set():
            failed.set()
            raise OSError("too many open files")
        with for_removal(lock, wait=wait):
            yield

    monkeypatch.setattr(BackupLock, "for_removal", fail_once)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    put(storage, "first")
    put(storage, "second")
    with snapshot(tmp_path, scratch):
        storage.delete_objects("bucket", ["first"])
        assert failed.wait(10)
        storage.delete_objects("bucket", ["second"])
    deadline = time.monotonic() + 10
    while list((tmp_path / "objects").iterdir()):
        assert time.monotonic() < deadline
        time.sleep(0.01)
