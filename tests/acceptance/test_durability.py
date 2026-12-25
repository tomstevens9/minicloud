"""What survives restarts, crashes, interrupted uploads and simultaneous writes.

SPEC.md: "an acknowledged write survives killing the process. A failed or interrupted write never
leaves a partial object visible."

Reference: https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html#ConsistencyModel
"""

from __future__ import annotations

import io
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import BotoCoreError, HTTPClientError
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Installation

MIB = 1024 * 1024


class InterruptedBody(io.BytesIO):
    """An upload that calls `interrupt` when half of it has been sent, however often it is retried.

    boto3 also reads the body before sending it, to work out checksums, so nothing happens until
    `sending` is set.
    """

    def __init__(self, size: int, interrupt: Callable[[], None]) -> None:
        super().__init__(b"x" * size)
        self._half = size // 2
        self._interrupt = interrupt
        self.sending = False
        self.interrupted = False

    def read(self, size: int | None = -1, /) -> bytes:
        if self.sending and self.tell() >= self._half:
            self.interrupted = True
            self._interrupt()
        return super().read(size)


def upload(s3: S3Client, key: str, body: InterruptedBody) -> None:
    def start_sending(**_: Any) -> None:
        body.sending = True

    s3.meta.events.register("before-send.s3.PutObject", start_sending)
    s3.put_object(Bucket="bucket", Key=key, Body=body)


def assert_only_the_original_remains(s3: S3Client) -> None:
    assert s3.get_object(Bucket="bucket", Key="existing")["Body"].read() == b"original"
    listing = s3.list_objects_v2(Bucket="bucket")["Contents"]
    assert [entry["Key"] for entry in listing] == ["existing"]


# Restarts


def test_everything_survives_a_restart(installation: Installation) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.create_bucket(Bucket="deleted-bucket")
        s3.put_object(
            Bucket="bucket",
            Key="a/../\u00e9",
            Body=b"body",
            ContentType="image/png",
            Metadata={"rating": "5"},
        )
        s3.put_object(Bucket="bucket", Key="deleted", Body=b"body")
        s3.delete_object(Bucket="bucket", Key="deleted")
        s3.delete_bucket(Bucket="deleted-bucket")
        before = s3.head_object(Bucket="bucket", Key="a/../\u00e9", ChecksumMode="ENABLED")
        buckets_before = s3.list_buckets()["Buckets"]

    with installation.run() as server:
        s3 = server.client()
        after = s3.get_object(Bucket="bucket", Key="a/../\u00e9")

        assert after["Body"].read() == b"body"
        assert after["ContentType"] == "image/png"
        assert after["Metadata"] == {"rating": "5"}
        assert after["ETag"] == before["ETag"]
        assert after["LastModified"] == before["LastModified"]
        assert after["ChecksumCRC32"] == before["ChecksumCRC32"]
        assert s3.list_objects_v2(Bucket="bucket")["KeyCount"] == 1
        assert s3.list_buckets()["Buckets"] == buckets_before


def test_acknowledged_writes_survive_a_crash(installation: Installation) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.put_object(Bucket="bucket", Key="overwritten", Body=b"old")
        s3.put_object(Bucket="bucket", Key="deleted", Body=b"body")
        s3.put_object(Bucket="bucket", Key="overwritten", Body=b"new")
        s3.delete_object(Bucket="bucket", Key="deleted")
        s3.put_object(Bucket="bucket", Key="last", Body=b"y" * MIB)
        server.kill()

    with installation.run() as server:
        s3 = server.client()
        listing = s3.list_objects_v2(Bucket="bucket")["Contents"]

        assert [entry["Key"] for entry in listing] == ["last", "overwritten"]
        assert s3.get_object(Bucket="bucket", Key="overwritten")["Body"].read() == b"new"
        assert s3.get_object(Bucket="bucket", Key="last")["Body"].read() == b"y" * MIB


# Interrupted uploads


class ClientFailure(Exception):
    """Stands in for the client crashing in the middle of an upload."""


@pytest.mark.parametrize("key", ["existing", "new"])
def test_upload_abandoned_by_the_client_changes_nothing(
    installation: Installation, key: str
) -> None:
    def fail() -> None:
        raise ClientFailure

    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.put_object(Bucket="bucket", Key="existing", Body=b"original")
        body = InterruptedBody(8 * MIB, fail)

        # boto3 retries, and only wraps failures that happen while sending.
        with pytest.raises((HTTPClientError, ClientFailure)):
            upload(s3, key, body)

        assert body.interrupted
        # Time for the server to notice the closed connection and, if it is wrong, to save.
        time.sleep(0.5)
        assert_only_the_original_remains(s3)


@pytest.mark.parametrize("key", ["existing", "new"])
def test_upload_cut_off_by_a_crash_changes_nothing(installation: Installation, key: str) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.put_object(Bucket="bucket", Key="existing", Body=b"original")
        body = InterruptedBody(8 * MIB, server.kill)

        with pytest.raises(BotoCoreError):
            upload(s3, key, body)

        assert body.interrupted

    with installation.run() as server:
        assert_only_the_original_remains(server.client())


# Simultaneous writes


def test_readers_never_see_a_partial_overwrite(s3: S3Client, bucket: str) -> None:
    """ "You will get either the old data or the new data, but never partial or corrupt data." """
    bodies = [letter * MIB for letter in (b"a", b"b", b"c", b"d")]
    s3.put_object(Bucket=bucket, Key="key", Body=bodies[0])
    writing = threading.Event()
    writing.set()

    def write(body: bytes) -> None:
        for _ in range(5):
            s3.put_object(Bucket=bucket, Key="key", Body=body)

    def read_until_written() -> list[bytes]:
        seen = []
        while writing.is_set():
            seen.append(s3.get_object(Bucket=bucket, Key="key")["Body"].read())
        return seen

    with ThreadPoolExecutor() as pool:
        readers = [pool.submit(read_until_written) for _ in range(2)]
        try:
            list(pool.map(write, bodies))
        finally:
            writing.clear()
        seen = [body for reader in readers for body in reader.result()]

    assert seen
    assert all(body in bodies for body in seen)
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() in bodies
