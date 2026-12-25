"""Refusing uploads before the disk is full.

SPEC.md: "Uploads are refused before the disk is completely full. Reading and deleting still work."

S3 has no such limit. See "Decisions made" in SPEC.md for why the error is a 507. Instead of
filling the disk, these tests ask the server to keep more of it free.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Installation

MIB = 1024 * 1024


def more_than_the_disk(installation: Installation) -> int:
    return shutil.disk_usage(installation.data_dir).total // MIB + 1


def free_mib(installation: Installation) -> int:
    return shutil.disk_usage(installation.data_dir).free // MIB


def stored_files(installation: Installation) -> set[Path]:
    return set((installation.data_dir / "storage" / "objects").iterdir())


def assert_refused(upload: Callable[[], object]) -> None:
    with pytest.raises(ClientError) as caught:
        upload()
    assert caught.value.response["Error"]["Code"] == "InsufficientStorage"
    metadata = caught.value.response["ResponseMetadata"]
    assert metadata["HTTPStatusCode"] == 507
    # Trying again would only send the same data again.
    assert metadata["RetryAttempts"] == 0


def test_only_uploads_are_refused(installation: Installation) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        for key in ("kept", "deleted", "deleted-in-bulk"):
            s3.put_object(Bucket="bucket", Key=key, Body=b"original")
        ids = [
            s3.create_multipart_upload(Bucket="bucket", Key=key)["UploadId"]
            for key in ("completed", "aborted")
        ]
        part = s3.upload_part(
            Bucket="bucket", Key="completed", UploadId=ids[0], PartNumber=1, Body=b"part"
        )
        s3.upload_part(Bucket="bucket", Key="aborted", UploadId=ids[1], PartNumber=1, Body=b"part")

    with installation.run(min_free_mib=more_than_the_disk(installation)) as server:
        s3 = server.client()
        before = stored_files(installation)

        assert_refused(lambda: s3.put_object(Bucket="bucket", Key="new", Body=b"new"))
        assert_refused(lambda: s3.put_object(Bucket="bucket", Key="kept", Body=b"new"))
        assert_refused(lambda: s3.create_multipart_upload(Bucket="bucket", Key="new"))
        assert_refused(
            lambda: s3.upload_part(
                Bucket="bucket", Key="completed", UploadId=ids[0], PartNumber=2, Body=b"new"
            )
        )
        assert stored_files(installation) == before

        # None of these needs more space, and most of them free some.
        s3.complete_multipart_upload(
            Bucket="bucket",
            Key="completed",
            UploadId=ids[0],
            MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
        )
        s3.abort_multipart_upload(Bucket="bucket", Key="aborted", UploadId=ids[1])
        s3.delete_object(Bucket="bucket", Key="deleted")
        s3.delete_objects(Bucket="bucket", Delete={"Objects": [{"Key": "deleted-in-bulk"}]})
        listing = s3.list_objects_v2(Bucket="bucket")["Contents"]
        assert [entry["Key"] for entry in listing] == ["completed", "kept"]
        assert s3.get_object(Bucket="bucket", Key="completed")["Body"].read() == b"part"
        assert s3.get_object(Bucket="bucket", Key="kept")["Body"].read() == b"original"
        assert len(stored_files(installation)) == 2

        # The server is still working, so nothing should restart it.
        with closing(HTTPConnection(urlsplit(server.management_url).netloc, timeout=20)) as health:
            health.request("GET", "/health")
            assert health.getresponse().status == 200


def test_object_that_would_not_fit_is_refused(installation: Installation, tmp_path: Path) -> None:
    large = tmp_path / "large"
    with large.open("wb") as file:
        file.truncate(512 * MIB)

    with installation.run(min_free_mib=free_mib(installation) - 256) as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")

        with large.open("rb") as body:
            assert_refused(lambda: s3.put_object(Bucket="bucket", Key="large", Body=body))

        s3.put_object(Bucket="bucket", Key="small", Body=b"small")
        assert len(stored_files(installation)) == 1


@pytest.mark.timeout(180)
def test_simultaneous_uploads_do_not_fill_the_disk_together(installation: Installation) -> None:
    """Each of these fits, but not all of them."""
    allowance, size = 256, 64
    body = bytes(size * MIB)

    def was_stored(s3: S3Client, number: int) -> bool:
        try:
            s3.put_object(Bucket="bucket", Key=str(number), Body=body)
        except ClientError as error:
            assert error.response["Error"]["Code"] == "InsufficientStorage"
            return False
        return True

    with installation.run(min_free_mib=free_mib(installation) - allowance) as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        with ThreadPoolExecutor(8) as pool:
            stored = sum(pool.map(lambda number: was_stored(s3, number), range(8)))

    assert 1 <= stored <= allowance // size
