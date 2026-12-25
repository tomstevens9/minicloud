"""CreateMultipartUpload, UploadPart, ListParts, CompleteMultipartUpload and AbortMultipartUpload.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/qfacts.html (limits)
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateMultipartUpload.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_UploadPart.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListParts.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_CompleteMultipartUpload.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_AbortMultipartUpload.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_Error.html (error codes and statuses)
"""

from __future__ import annotations

import base64
import hashlib
import io
import time
import zlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import BotoCoreError, ClientError, HTTPClientError
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import CompletedPartTypeDef

if TYPE_CHECKING:
    from conftest import Installation

MIB = 1024 * 1024
# The smallest that any part except the last may be.
MIN_PART = 5 * MIB

type Request = Callable[[S3Client, str, str], object]


def crc32(body: bytes) -> bytes:
    return zlib.crc32(body).to_bytes(4, "big")


def base64_text(data: bytes) -> str:
    return base64.b64encode(data).decode()


def md5(body: bytes) -> bytes:
    return hashlib.md5(body, usedforsecurity=False).digest()


def start(s3: S3Client, bucket: str, key: str = "key") -> str:
    return s3.create_multipart_upload(Bucket=bucket, Key=key)["UploadId"]


def send_part(
    s3: S3Client, bucket: str, upload_id: str, number: int, body: bytes, key: str = "key"
) -> CompletedPartTypeDef:
    """Upload a part, and return the entry that describes it when completing the upload."""
    response = s3.upload_part(
        Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=number, Body=body
    )
    return {"PartNumber": number, "ETag": response["ETag"]}


def complete(
    s3: S3Client, bucket: str, upload_id: str, parts: list[CompletedPartTypeDef], key: str = "key"
) -> str:
    """Complete an upload and return the object's ETag."""
    return s3.complete_multipart_upload(
        Bucket=bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}
    )["ETag"]


def read(s3: S3Client, bucket: str, key: str = "key") -> bytes:
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read()


def part_numbers(s3: S3Client, bucket: str, upload_id: str) -> list[int]:
    listing = s3.list_parts(Bucket=bucket, Key="key", UploadId=upload_id)
    return [part["PartNumber"] for part in listing.get("Parts", [])]


def files_in(directory: Path) -> set[Path]:
    return {path for path in directory.rglob("*") if path.is_file()}


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


# Creating objects


def test_parts_become_one_object(s3: S3Client, bucket: str) -> None:
    first, second = b"a" * MIN_PART, b"the end"
    created = s3.create_multipart_upload(Bucket=bucket, Key="key")
    upload_id = created["UploadId"]
    parts = [
        send_part(s3, bucket, upload_id, 1, first),
        send_part(s3, bucket, upload_id, 2, second),
    ]

    completed = s3.complete_multipart_upload(
        Bucket=bucket, Key="key", UploadId=upload_id, MultipartUpload={"Parts": parts}
    )

    assert (created["Bucket"], created["Key"]) == (bucket, "key")
    assert (completed["Bucket"], completed["Key"]) == (bucket, "key")
    got = s3.get_object(Bucket=bucket, Key="key")
    assert got["ContentLength"] == len(first + second)
    assert got["Body"].read() == first + second


def test_single_small_part_is_enough(s3: S3Client, bucket: str) -> None:
    """ "There is no minimum size limit on the last part of your multipart upload." """
    upload_id = start(s3, bucket)

    complete(s3, bucket, upload_id, [send_part(s3, bucket, upload_id, 1, b"small")])

    assert read(s3, bucket) == b"small"


def test_parts_are_joined_by_number_and_not_by_arrival(s3: S3Client, bucket: str) -> None:
    upload_id = start(s3, bucket)
    last = send_part(s3, bucket, upload_id, 3, b"c")
    first = send_part(s3, bucket, upload_id, 1, b"a" * MIN_PART)
    middle = send_part(s3, bucket, upload_id, 2, b"b" * MIN_PART)

    complete(s3, bucket, upload_id, [first, middle, last])

    assert read(s3, bucket) == b"a" * MIN_PART + b"b" * MIN_PART + b"c"


def test_part_numbers_may_have_gaps(s3: S3Client, bucket: str) -> None:
    """The numbers don't need to be consecutive: "it can be 1, 5, and 14". The limit is 10,000.

    AWS requires consecutive numbers if the upload was created with a composite checksum. This
    upload was not: boto3 only asks for one in upload_file and similar methods.
    """
    upload_id = start(s3, bucket)
    parts = [
        send_part(s3, bucket, upload_id, 5, b"a" * MIN_PART),
        send_part(s3, bucket, upload_id, 10_000, b"b"),
    ]

    complete(s3, bucket, upload_id, parts)

    assert read(s3, bucket) == b"a" * MIN_PART + b"b"


def test_uploading_a_part_again_replaces_it(s3: S3Client, bucket: str) -> None:
    upload_id = start(s3, bucket)
    old = send_part(s3, bucket, upload_id, 1, b"old")
    new = send_part(s3, bucket, upload_id, 1, b"new")

    with pytest.raises(ClientError) as caught:
        complete(s3, bucket, upload_id, [old])
    complete(s3, bucket, upload_id, [new])

    assert_error(caught.value, "InvalidPart", 400)
    assert read(s3, bucket) == b"new"


def test_parts_left_out_of_the_list_are_not_in_the_object(s3: S3Client, bucket: str) -> None:
    upload_id = start(s3, bucket)
    first = send_part(s3, bucket, upload_id, 1, b"a" * MIN_PART)
    send_part(s3, bucket, upload_id, 2, b"b" * MIN_PART)
    last = send_part(s3, bucket, upload_id, 3, b"c")

    complete(s3, bucket, upload_id, [first, last])

    assert read(s3, bucket) == b"a" * MIN_PART + b"c"


def test_range_can_cross_from_one_part_to_the_next(s3: S3Client, bucket: str) -> None:
    upload_id = start(s3, bucket)
    parts = [
        send_part(s3, bucket, upload_id, 1, b"a" * MIN_PART),
        send_part(s3, bucket, upload_id, 2, b"bbbb"),
    ]
    complete(s3, bucket, upload_id, parts)

    got = s3.get_object(Bucket=bucket, Key="key", Range=f"bytes={MIN_PART - 2}-{MIN_PART + 1}")

    assert got["Body"].read() == b"aabb"
    assert got["ContentRange"] == f"bytes {MIN_PART - 2}-{MIN_PART + 1}/{MIN_PART + 4}"


def test_properties_given_at_the_start_belong_to_the_object(s3: S3Client, bucket: str) -> None:
    upload_id = s3.create_multipart_upload(
        Bucket=bucket,
        Key="key",
        ContentType="image/png",
        ContentEncoding="gzip",
        Metadata={"rating": "5"},
    )["UploadId"]
    complete(s3, bucket, upload_id, [send_part(s3, bucket, upload_id, 1, b"body")])

    head = s3.head_object(Bucket=bucket, Key="key")

    assert head["ContentType"] == "image/png"
    assert head["ContentEncoding"] == "gzip"
    assert head["Metadata"] == {"rating": "5"}


def test_key_with_unusual_characters(s3: S3Client, bucket: str) -> None:
    key = "a/../caf\u00e9 100%25+&<x>"
    created = s3.create_multipart_upload(Bucket=bucket, Key=key)
    upload_id = created["UploadId"]
    part = send_part(s3, bucket, upload_id, 1, b"body", key)

    assert created["Key"] == key
    assert s3.list_parts(Bucket=bucket, Key=key, UploadId=upload_id)["Key"] == key
    complete(s3, bucket, upload_id, [part], key)
    assert read(s3, bucket, key) == b"body"


# ETags and checksums


def test_etags(s3: S3Client, bucket: str) -> None:
    """A part's ETag is its MD5. The object's is the MD5 of those MD5s, a dash and their number.

    https://docs.aws.amazon.com/AmazonS3/latest/userguide/checking-object-integrity-upload.html
    """
    bodies = [b"a" * MIN_PART, b"b"]
    upload_id = start(s3, bucket)
    parts = [send_part(s3, bucket, upload_id, n, body) for n, body in enumerate(bodies, 1)]

    etag = complete(s3, bucket, upload_id, parts)

    assert [part["ETag"] for part in parts] == [f'"{md5(body).hex()}"' for body in bodies]
    assert etag == f'"{md5(b"".join(md5(body) for body in bodies)).hex()}-2"'
    assert s3.head_object(Bucket=bucket, Key="key")["ETag"] == etag
    [entry] = s3.list_objects_v2(Bucket=bucket)["Contents"]
    assert entry["ETag"] == etag
    assert entry["Size"] == MIN_PART + 1


def test_composite_crc32_covers_the_checksums_of_the_parts(s3: S3Client, bucket: str) -> None:
    """The object's checksum is made from the parts' checksums, followed by a dash and their number.

    https://docs.aws.amazon.com/AmazonS3/latest/userguide/tutorial-s3-mpu-additional-checksums.html
    """
    bodies = [b"a" * MIN_PART, b"b"]
    expected = f"{base64_text(crc32(b''.join(crc32(body) for body in bodies)))}-2"
    created = s3.create_multipart_upload(
        Bucket=bucket, Key="key", ChecksumAlgorithm="CRC32", ChecksumType="COMPOSITE"
    )
    parts: list[CompletedPartTypeDef] = []
    for number, body in enumerate(bodies, 1):
        sent = s3.upload_part(
            Bucket=bucket, Key="key", UploadId=created["UploadId"], PartNumber=number, Body=body
        )
        assert sent["ChecksumCRC32"] == base64_text(crc32(body))
        parts.append(
            {"PartNumber": number, "ETag": sent["ETag"], "ChecksumCRC32": sent["ChecksumCRC32"]}
        )

    completed = s3.complete_multipart_upload(
        Bucket=bucket, Key="key", UploadId=created["UploadId"], MultipartUpload={"Parts": parts}
    )

    head = s3.head_object(Bucket=bucket, Key="key", ChecksumMode="ENABLED")
    assert created["ChecksumAlgorithm"] == "CRC32"
    assert created["ChecksumType"] == "COMPOSITE"
    assert (completed["ChecksumCRC32"], completed["ChecksumType"]) == (expected, "COMPOSITE")
    assert (head["ChecksumCRC32"], head["ChecksumType"]) == (expected, "COMPOSITE")


@pytest.mark.parametrize("header", ["crc32", "md5"])
def test_corrupted_part_is_refused_and_the_earlier_one_kept(
    s3: S3Client, bucket: str, header: str
) -> None:
    upload_id = start(s3, bucket)
    original = send_part(s3, bucket, upload_id, 1, b"original")
    wrong: dict[str, Any] = {
        "crc32": {"ChecksumCRC32": base64_text(crc32(b"intended"))},
        "md5": {"ContentMD5": base64_text(md5(b"intended"))},
    }[header]

    with pytest.raises(ClientError) as caught:
        s3.upload_part(
            Bucket=bucket, Key="key", UploadId=upload_id, PartNumber=1, Body=b"corrupted", **wrong
        )

    assert_error(caught.value, "BadDigest", 400)
    complete(s3, bucket, upload_id, [original])
    assert read(s3, bucket) == b"original"


def test_completing_with_a_wrong_part_checksum_is_refused(s3: S3Client, bucket: str) -> None:
    """AWS documents status 400 for an invalid part, but not which code this mistake gets."""
    upload_id = s3.create_multipart_upload(Bucket=bucket, Key="key", ChecksumAlgorithm="CRC32")[
        "UploadId"
    ]
    part = send_part(s3, bucket, upload_id, 1, b"body")
    part["ChecksumCRC32"] = base64_text(crc32(b"something else"))

    with pytest.raises(ClientError) as caught:
        complete(s3, bucket, upload_id, [part])

    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 400
    assert s3.list_objects_v2(Bucket=bucket)["KeyCount"] == 0


# Uploads in progress


def test_object_is_unchanged_until_the_upload_is_completed(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"original")
    upload_id = start(s3, bucket)
    new_upload_id = start(s3, bucket, "new")
    part = send_part(s3, bucket, upload_id, 1, b"replacement")
    send_part(s3, bucket, new_upload_id, 1, b"body", "new")

    assert read(s3, bucket) == b"original"
    with pytest.raises(s3.exceptions.NoSuchKey):
        read(s3, bucket, "new")
    assert [entry["Key"] for entry in s3.list_objects_v2(Bucket=bucket)["Contents"]] == ["key"]

    complete(s3, bucket, upload_id, [part])
    assert read(s3, bucket) == b"replacement"


def test_uploads_of_the_same_key_are_separate(s3: S3Client, bucket: str) -> None:
    aborted, kept = start(s3, bucket), start(s3, bucket)
    assert aborted != kept
    send_part(s3, bucket, aborted, 1, b"aborted")
    part = send_part(s3, bucket, kept, 1, b"kept")

    s3.abort_multipart_upload(Bucket=bucket, Key="key", UploadId=aborted)
    complete(s3, bucket, kept, [part])

    assert read(s3, bucket) == b"kept"


def test_bucket_with_only_an_unfinished_upload_can_be_deleted(
    installation: Installation,
) -> None:
    """DeleteBucket needs all objects to be gone, and an unfinished upload is not an object.

    AWS says that unfinished uploads prevent it only for directory buckets, which are another type.
    https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteBucket.html
    """
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        before = files_in(installation.data_dir)
        upload_id = start(s3, "bucket")
        send_part(s3, "bucket", upload_id, 1, b"body")

        s3.delete_bucket(Bucket="bucket")

        assert files_in(installation.data_dir) == before
        # A new bucket with the same name must not bring the upload back.
        s3.create_bucket(Bucket="bucket")
        with pytest.raises(ClientError) as caught:
            s3.list_parts(Bucket="bucket", Key="key", UploadId=upload_id)
        assert_error(caught.value, "NoSuchUpload", 404)


# Listing parts


def test_list_parts_describes_each_part(s3: S3Client, bucket: str) -> None:
    upload_id = start(s3, bucket)
    second = send_part(s3, bucket, upload_id, 2, b"second")
    first = send_part(s3, bucket, upload_id, 1, b"first")

    listing = s3.list_parts(Bucket=bucket, Key="key", UploadId=upload_id)

    assert (listing["Bucket"], listing["Key"]) == (bucket, "key")
    assert listing["UploadId"] == upload_id
    assert listing["MaxParts"] == 1000
    assert listing["IsTruncated"] is False
    described = [(part["PartNumber"], part["ETag"], part["Size"]) for part in listing["Parts"]]
    assert described == [(1, first["ETag"], 5), (2, second["ETag"], 6)]
    for part in listing["Parts"]:
        assert abs(datetime.now(UTC) - part["LastModified"]) < timedelta(seconds=10)


def test_new_upload_has_no_parts(s3: S3Client, bucket: str) -> None:
    assert part_numbers(s3, bucket, start(s3, bucket)) == []


def test_list_parts_in_pages(s3: S3Client, bucket: str) -> None:
    upload_id = start(s3, bucket)
    for number in (1, 2, 3, 10, 20):
        send_part(s3, bucket, upload_id, number, b"body")

    first = s3.list_parts(Bucket=bucket, Key="key", UploadId=upload_id, MaxParts=2)
    pages = list(
        s3.get_paginator("list_parts").paginate(
            Bucket=bucket, Key="key", UploadId=upload_id, PaginationConfig={"PageSize": 2}
        )
    )

    assert first["IsTruncated"] is True
    assert first["MaxParts"] == 2
    assert first["NextPartNumberMarker"] == 2
    numbers = [[part["PartNumber"] for part in page["Parts"]] for page in pages]
    assert numbers == [[1, 2], [3, 10], [20]]
    assert pages[-1]["IsTruncated"] is False


# Refusals


def test_every_part_except_the_last_must_be_5_mib(s3: S3Client, bucket: str) -> None:
    upload_id = start(s3, bucket)
    parts = [
        send_part(s3, bucket, upload_id, 1, b"a" * (MIN_PART - 1)),
        send_part(s3, bucket, upload_id, 2, b"b"),
    ]

    with pytest.raises(ClientError) as caught:
        complete(s3, bucket, upload_id, parts)

    assert_error(caught.value, "EntityTooSmall", 400)
    assert s3.list_objects_v2(Bucket=bucket)["KeyCount"] == 0


@pytest.mark.parametrize(
    ("change", "code"),
    [
        pytest.param(
            lambda parts: [*parts, {"PartNumber": 3, "ETag": parts[0]["ETag"]}],
            "InvalidPart",
            id="missing-part",
        ),
        pytest.param(
            lambda parts: [parts[0], {"PartNumber": 2, "ETag": parts[0]["ETag"]}],
            "InvalidPart",
            id="wrong-etag",
        ),
        pytest.param(lambda parts: parts[::-1], "InvalidPartOrder", id="descending"),
        pytest.param(lambda parts: [], "MalformedXML", id="no-parts"),
    ],
)
def test_refused_completion_changes_nothing_and_can_be_corrected(
    s3: S3Client,
    bucket: str,
    change: Callable[[list[CompletedPartTypeDef]], list[CompletedPartTypeDef]],
    code: str,
) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"original")
    upload_id = start(s3, bucket)
    # Both are large enough to go anywhere in the list, so each change breaks only one rule.
    parts = [
        send_part(s3, bucket, upload_id, 1, b"a" * MIN_PART),
        send_part(s3, bucket, upload_id, 2, b"b" * MIN_PART),
    ]

    with pytest.raises(ClientError) as caught:
        complete(s3, bucket, upload_id, change(parts))

    assert_error(caught.value, code, 400)
    assert read(s3, bucket) == b"original"
    complete(s3, bucket, upload_id, parts)
    assert read(s3, bucket) == b"a" * MIN_PART + b"b" * MIN_PART


def test_list_of_10_000_parts_is_understood(s3: S3Client, bucket: str) -> None:
    """The most parts an upload can have. None were uploaded, so they are refused as missing."""
    upload_id = start(s3, bucket)
    checksum = base64_text(crc32(b"body"))
    parts: list[CompletedPartTypeDef] = [
        {"PartNumber": number, "ETag": f'"{md5(b"body").hex()}"', "ChecksumCRC32": checksum}
        for number in range(1, 10_001)
    ]

    with pytest.raises(ClientError) as caught:
        complete(s3, bucket, upload_id, parts)

    assert_error(caught.value, "InvalidPart", 400)


@pytest.mark.parametrize("number", [0, 10_001])
def test_part_number_out_of_range_is_refused(s3: S3Client, bucket: str, number: int) -> None:
    """AWS documents the range, but not the error. InvalidArgument is its general one."""
    upload_id = start(s3, bucket)

    with pytest.raises(ClientError) as caught:
        send_part(s3, bucket, upload_id, number, b"body")

    assert_error(caught.value, "InvalidArgument", 400)
    assert part_numbers(s3, bucket, upload_id) == []


USES_OF_AN_UPLOAD = [
    pytest.param(
        lambda s3, bucket, upload_id: send_part(s3, bucket, upload_id, 1, b"body"), id="UploadPart"
    ),
    pytest.param(
        lambda s3, bucket, upload_id: s3.list_parts(Bucket=bucket, Key="key", UploadId=upload_id),
        id="ListParts",
    ),
    pytest.param(
        lambda s3, bucket, upload_id: complete(
            s3, bucket, upload_id, [{"PartNumber": 1, "ETag": f'"{md5(b"body").hex()}"'}]
        ),
        id="CompleteMultipartUpload",
    ),
    pytest.param(
        lambda s3, bucket, upload_id: s3.abort_multipart_upload(
            Bucket=bucket, Key="key", UploadId=upload_id
        ),
        id="AbortMultipartUpload",
    ),
]


@pytest.mark.parametrize("upload_id", ["never-existed", "../../metadata"])
@pytest.mark.parametrize("request_", USES_OF_AN_UPLOAD)
def test_unknown_upload_is_refused(
    s3: S3Client, bucket: str, request_: Request, upload_id: str
) -> None:
    with pytest.raises(ClientError) as caught:
        request_(s3, bucket, upload_id)

    assert_error(caught.value, "NoSuchUpload", 404)


@pytest.mark.parametrize("request_", USES_OF_AN_UPLOAD)
def test_upload_belongs_to_one_key(s3: S3Client, bucket: str, request_: Request) -> None:
    upload_id = start(s3, bucket, "other-key")
    part = send_part(s3, bucket, upload_id, 1, b"body", "other-key")

    with pytest.raises(ClientError) as caught:
        request_(s3, bucket, upload_id)

    assert_error(caught.value, "NoSuchUpload", 404)
    complete(s3, bucket, upload_id, [part], "other-key")
    assert read(s3, bucket, "other-key") == b"body"


@pytest.mark.parametrize("request_", USES_OF_AN_UPLOAD)
def test_aborted_upload_cannot_be_used(s3: S3Client, bucket: str, request_: Request) -> None:
    upload_id = start(s3, bucket)
    send_part(s3, bucket, upload_id, 1, b"body")

    response = s3.abort_multipart_upload(Bucket=bucket, Key="key", UploadId=upload_id)

    assert response["ResponseMetadata"]["HTTPStatusCode"] == 204
    with pytest.raises(ClientError) as caught:
        request_(s3, bucket, upload_id)
    assert_error(caught.value, "NoSuchUpload", 404)
    assert s3.list_objects_v2(Bucket=bucket)["KeyCount"] == 0


@pytest.mark.parametrize("request_", USES_OF_AN_UPLOAD[:2])
def test_completed_upload_accepts_no_more_parts(
    s3: S3Client, bucket: str, request_: Request
) -> None:
    upload_id = start(s3, bucket)
    complete(s3, bucket, upload_id, [send_part(s3, bucket, upload_id, 1, b"original")])

    with pytest.raises(ClientError) as caught:
        request_(s3, bucket, upload_id)

    assert_error(caught.value, "NoSuchUpload", 404)
    assert read(s3, bucket) == b"original"


def test_upload_to_a_missing_bucket_is_refused(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(s3.exceptions.NoSuchBucket) as caught:
        start(s3, bucket_name)

    assert_error(caught.value, "NoSuchBucket", 404)


def test_key_and_metadata_limits_apply_at_the_start(s3: S3Client, bucket: str) -> None:
    with pytest.raises(ClientError) as long_key:
        start(s3, bucket, "k" * 1025)
    with pytest.raises(ClientError) as large_metadata:
        s3.create_multipart_upload(Bucket=bucket, Key="key", Metadata={"name": "v" * 2048})

    assert_error(long_key.value, "KeyTooLongError", 400)
    assert_error(large_metadata.value, "MetadataTooLarge", 400)


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param({"ACL": "public-read"}, id="ACL"),
        pytest.param({"ServerSideEncryption": "AES256"}, id="encryption"),
        pytest.param({"Tagging": "k=v"}, id="tagging"),
        pytest.param({"StorageClass": "GLACIER"}, id="storage-class"),
        pytest.param({"CacheControl": "no-cache"}, id="Cache-Control"),
        pytest.param({"ChecksumAlgorithm": "SHA256"}, id="checksum-algorithm"),
        pytest.param(
            {"ChecksumAlgorithm": "CRC32", "ChecksumType": "FULL_OBJECT"}, id="full-object-checksum"
        ),
    ],
)
def test_unsupported_setting_is_refused(
    s3: S3Client, bucket: str, settings: dict[str, Any]
) -> None:
    """SPEC.md: "An unsupported operation or setting returns an error. It never silently succeeds."

    AWS supports all of these.
    """
    with pytest.raises(ClientError) as caught:
        s3.create_multipart_upload(Bucket=bucket, Key="key", **settings)

    assert_error(caught.value, "NotImplemented", 501)


def test_unsupported_operations_are_refused(s3: S3Client, bucket: str) -> None:
    """Each could be mistaken for a supported one: UploadPart, Complete and GetObject."""
    s3.put_object(Bucket=bucket, Key="source", Body=b"source")
    upload_id = start(s3, bucket)
    part = send_part(s3, bucket, upload_id, 1, b"original")

    with pytest.raises(ClientError) as copy:
        s3.upload_part_copy(
            Bucket=bucket,
            Key="key",
            UploadId=upload_id,
            PartNumber=1,
            CopySource={"Bucket": bucket, "Key": "source"},
        )
    with pytest.raises(ClientError) as conditional:
        s3.complete_multipart_upload(
            Bucket=bucket,
            Key="key",
            UploadId=upload_id,
            MultipartUpload={"Parts": [part]},
            IfNoneMatch="*",
        )
    with pytest.raises(ClientError) as one_part:
        s3.get_object(Bucket=bucket, Key="source", PartNumber=1)

    for caught in (copy, conditional, one_part):
        assert_error(caught.value, "NotImplemented", 501)
    complete(s3, bucket, upload_id, [part])
    assert read(s3, bucket) == b"original"


# Disk space


def test_aborted_upload_leaves_nothing_on_disk(installation: Installation) -> None:
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        before = files_in(installation.data_dir)
        upload_id = start(s3, "bucket")
        for number in (1, 2, 2):
            send_part(s3, "bucket", upload_id, number, b"x" * MIN_PART)
        during = sum(path.stat().st_size for path in files_in(installation.data_dir))

        s3.abort_multipart_upload(Bucket="bucket", Key="key", UploadId=upload_id)

        # The part that was sent twice only takes up space once.
        assert 2 * MIN_PART <= during < 3 * MIN_PART
        assert files_in(installation.data_dir) == before
        assert sum(path.stat().st_size for path in before) < MIB


def test_completed_upload_keeps_only_the_object(installation: Installation) -> None:
    """ "After a successful complete request, the parts no longer exist." """
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        before = files_in(installation.data_dir)
        upload_id = start(s3, "bucket")
        first = send_part(s3, "bucket", upload_id, 1, b"a" * MIN_PART)
        send_part(s3, "bucket", upload_id, 2, b"unused" * MIB)
        last = send_part(s3, "bucket", upload_id, 3, b"c")
        complete(s3, "bucket", upload_id, [first, last])
        size = sum(path.stat().st_size for path in files_in(installation.data_dir))

        s3.delete_object(Bucket="bucket", Key="key")

        assert MIN_PART <= size < MIN_PART + MIB
        assert files_in(installation.data_dir) == before


# Crashes and interruptions


def test_upload_continues_after_a_crash(installation: Installation) -> None:
    """ "After you initiate a multipart upload, there is no expiry" """
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        upload_id = s3.create_multipart_upload(
            Bucket="bucket", Key="key", ContentType="image/png", Metadata={"rating": "5"}
        )["UploadId"]
        first = send_part(s3, "bucket", upload_id, 1, b"a" * MIN_PART)
        server.kill()

    with installation.run() as server:
        s3 = server.client()
        assert part_numbers(s3, "bucket", upload_id) == [1]
        last = send_part(s3, "bucket", upload_id, 2, b"b")
        etag = complete(s3, "bucket", upload_id, [first, last])
        server.kill()

    with installation.run() as server:
        got = server.client().get_object(Bucket="bucket", Key="key")
        assert got["Body"].read() == b"a" * MIN_PART + b"b"
        assert got["ETag"] == etag
        assert got["ContentType"] == "image/png"
        assert got["Metadata"] == {"rating": "5"}


class ClientFailure(Exception):
    """Stands in for the client crashing in the middle of an upload."""


class InterruptedBody(io.BytesIO):
    """A part that calls `interrupt` when half of it has been sent, however often it is retried.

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


@pytest.mark.parametrize("failure", ["client", "server"])
def test_interrupted_part_leaves_the_earlier_one(installation: Installation, failure: str) -> None:
    def start_sending(**_: Any) -> None:
        body.sending = True

    def fail() -> None:
        if failure == "server":
            server.kill()
        raise ClientFailure

    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        upload_id = start(s3, "bucket")
        original = send_part(s3, "bucket", upload_id, 1, b"original")
        before = files_in(installation.data_dir)
        body = InterruptedBody(8 * MIB, fail)
        s3.meta.events.register("before-send.s3.UploadPart", start_sending)

        # boto3 retries, and only wraps failures that happen while sending.
        with pytest.raises((HTTPClientError, BotoCoreError, ClientFailure)):
            s3.upload_part(Bucket="bucket", Key="key", UploadId=upload_id, PartNumber=1, Body=body)

        assert body.interrupted
        # Time for the server to notice the closed connection and, if it is wrong, to save.
        time.sleep(0.5)

    with installation.run() as server:
        s3 = server.client()
        assert files_in(installation.data_dir) == before
        complete(s3, "bucket", upload_id, [original])
        assert read(s3, "bucket") == b"original"
