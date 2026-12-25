"""boto3's upload_file and download_file, with their default settings.

They split anything of 8 MiB or more into parts, and send or fetch several at once.

Reference:
- https://docs.aws.amazon.com/boto3/latest/guide/s3-uploading-files.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html (If-Match)
"""

from __future__ import annotations

import filecmp
import hashlib
import re
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Installation

MIB = 1024 * 1024


def write_file(path: Path, mebibytes: int) -> None:
    """Every block is different, so missing, repeated or reordered data is detected."""
    with path.open("wb") as file:
        for number in range(mebibytes):
            file.write(hashlib.shake_128(number.to_bytes(8, "big")).digest(MIB))


def peak_memory(process_id: int) -> int:
    """The most physical memory the process has ever used, in bytes."""
    status = Path(f"/proc/{process_id}/status").read_text()
    match = re.search(r"^VmHWM:\s+(\d+) kB$", status, re.MULTILINE)
    assert match
    return int(match[1]) * 1024


@pytest.fixture
def folder(tmp_path: Path) -> Iterator[Path]:
    """pytest keeps temporary directories from recent runs, so large files are removed."""
    yield tmp_path
    for path in tmp_path.glob("*.bin"):
        path.unlink()


@pytest.mark.timeout(300)
def test_100_mb_file_round_trips(s3: S3Client, bucket: str, folder: Path) -> None:
    original, copy = folder / "original.bin", folder / "copy.bin"
    write_file(original, 100)

    s3.upload_file(str(original), bucket, "key", ExtraArgs={"ContentType": "image/png"})
    s3.download_file(bucket, "key", str(copy))

    assert filecmp.cmp(original, copy, shallow=False)
    head = s3.head_object(Bucket=bucket, Key="key")
    assert head["ContentType"] == "image/png"
    # The number at the end shows that this really was a multipart upload, in 8 MiB parts.
    assert head["ETag"].endswith('-13"')


@pytest.mark.timeout(600)
def test_large_file_uses_under_200_mb_of_memory(installation: Installation, folder: Path) -> None:
    """Joining the parts must not hold them all in memory either."""
    original, copy = folder / "original.bin", folder / "copy.bin"
    write_file(original, 512)

    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.upload_file(str(original), "bucket", "key")
        s3.download_file("bucket", "key", str(copy))
        peak = peak_memory(server.process_id)

    assert filecmp.cmp(original, copy, shallow=False)
    assert peak < 200 * MIB


# download_file sends If-Match with each range, so that it never mixes two versions of an object.


def test_get_with_matching_etag_returns_the_object(s3: S3Client, bucket: str) -> None:
    etag = s3.put_object(Bucket=bucket, Key="key", Body=b"0123456789")["ETag"]

    whole = s3.get_object(Bucket=bucket, Key="key", IfMatch=etag)
    part = s3.get_object(Bucket=bucket, Key="key", IfMatch=etag, Range="bytes=2-3")

    assert whole["Body"].read() == b"0123456789"
    assert part["Body"].read() == b"23"


def test_get_with_the_etag_of_a_replaced_object_is_refused(s3: S3Client, bucket: str) -> None:
    old = s3.put_object(Bucket=bucket, Key="key", Body=b"old")["ETag"]
    s3.put_object(Bucket=bucket, Key="key", Body=b"new")

    with pytest.raises(ClientError) as caught:
        s3.get_object(Bucket=bucket, Key="key", IfMatch=old, Range="bytes=0-1")

    assert caught.value.response["Error"]["Code"] == "PreconditionFailed"
    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 412
