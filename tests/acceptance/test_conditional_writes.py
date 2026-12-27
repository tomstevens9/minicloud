"""PutObject with If-None-Match, which OpenTofu and Terraform lock their state with.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Installation, User

WRITERS = 8


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def test_new_key_is_written(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"first", IfNoneMatch="*")

    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"first"


def test_existing_object_is_kept(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"first", ContentType="text/plain")

    with pytest.raises(ClientError) as caught:
        s3.put_object(Bucket=bucket, Key="key", Body=b"second", IfNoneMatch="*")

    assert_error(caught.value, "PreconditionFailed", 412)
    got = s3.get_object(Bucket=bucket, Key="key")
    assert got["Body"].read() == b"first"
    assert got["ContentType"] == "text/plain"


def test_deleted_key_can_be_written_again(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"first", IfNoneMatch="*")
    s3.delete_object(Bucket=bucket, Key="key")

    s3.put_object(Bucket=bucket, Key="key", Body=b"second", IfNoneMatch="*")

    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"second"


def test_one_of_many_simultaneous_writers_wins(s3: S3Client, bucket: str) -> None:
    for attempt in range(5):
        start = Barrier(WRITERS)

        def write(number: int, key: str = f"key-{attempt}", start: Barrier = start) -> bool:
            start.wait()
            try:
                s3.put_object(Bucket=bucket, Key=key, Body=str(number).encode(), IfNoneMatch="*")
            except ClientError as error:
                assert_error(error, "PreconditionFailed", 412)
                return False
            return True

        with ThreadPoolExecutor(WRITERS) as executor:
            won = list(executor.map(write, range(WRITERS)))

        assert won.count(True) == 1
        stored = s3.get_object(Bucket=bucket, Key=f"key-{attempt}")["Body"].read()
        assert stored == str(won.index(True)).encode()


def test_other_conditions_are_refused(s3: S3Client, bucket: str) -> None:
    """AWS accepts only the asterisk too, but doesn't say which error anything else gets."""
    with pytest.raises(ClientError) as etag:
        s3.put_object(Bucket=bucket, Key="key", Body=b"new", IfNoneMatch='"etag"')
    with pytest.raises(ClientError) as match:
        s3.put_object(Bucket=bucket, Key="key", Body=b"new", IfMatch='"etag"')

    assert_error(etag.value, "NotImplemented", 501)
    assert_error(match.value, "NotImplemented", 501)
    assert "Contents" not in s3.list_objects_v2(Bucket=bucket)


def test_permission_to_write_is_checked_first(user: User, s3: S3Client, bucket: str) -> None:
    """Otherwise the error would tell anyone which objects exist."""
    s3.put_object(Bucket=bucket, Key="key", Body=b"first")

    with pytest.raises(ClientError) as caught:
        user.s3().put_object(Bucket=bucket, Key="key", Body=b"second", IfNoneMatch="*")

    assert_error(caught.value, "AccessDenied", 403)


def test_refused_write_leaves_no_file(installation: Installation) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.put_object(Bucket="bucket", Key="key", Body=b"first")
        files = {path for path in installation.data_dir.rglob("*") if path.is_file()}

        with pytest.raises(ClientError):
            s3.put_object(Bucket="bucket", Key="key", Body=b"second" * 1000, IfNoneMatch="*")

        assert {path for path in installation.data_dir.rglob("*") if path.is_file()} == files
