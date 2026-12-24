"""PutObject, GetObject and DeleteObject.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObject.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_Error.html (error codes and statuses)
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-keys.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingMetadata.html
"""

import base64
import hashlib
import zlib
from datetime import UTC, datetime, timedelta

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

# Every byte value, so any text decoding or newline translation shows up.
ALL_BYTES = bytes(range(256))


def crc32_base64(body: bytes) -> str:
    return base64.b64encode(zlib.crc32(body).to_bytes(4, "big")).decode()


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


# Round trips


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"", id="empty"),
        pytest.param(ALL_BYTES, id="every-byte-value"),
        pytest.param(ALL_BYTES * 4096 * 5, id="5-MiB"),
    ],
)
def test_object_round_trips_byte_for_byte(s3: S3Client, bucket: str, body: bytes) -> None:
    put = s3.put_object(Bucket=bucket, Key="key", Body=body)
    got = s3.get_object(Bucket=bucket, Key="key")

    assert put["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert got["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert got["ContentLength"] == len(body)
    assert got["Body"].read() == body


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("folder/file.txt", id="slash"),
        pytest.param("with some spaces.txt", id="spaces"),
        pytest.param("caf\u00e9/\u65e5\u672c\u8a9e/\U0001f600", id="unicode"),
        # AWS allows "../" as long as it never climbs above the start of the key.
        pytest.param("videos/2014/../../video1.wmv", id="parent-segments"),
        pytest.param("folder/./file.txt", id="current-segment"),
        pytest.param("folder//file.txt", id="double-slash"),
        pytest.param("/leading-slash", id="leading-slash"),
        pytest.param("trailing-slash/", id="trailing-slash"),
        pytest.param("100%25+a%2Fb", id="percent-and-plus"),
        pytest.param("a?b=c&d#e", id="url-delimiters"),
        pytest.param("k" * 1024, id="longest"),
        # 1,024 bytes of UTF-8 but only 512 characters.
        pytest.param("\u00e9" * 512, id="longest-in-bytes"),
    ],
)
def test_key_round_trips(s3: S3Client, bucket: str, key: str) -> None:
    s3.put_object(Bucket=bucket, Key=key, Body=b"body")

    assert s3.get_object(Bucket=bucket, Key=key)["Body"].read() == b"body"


def test_similar_keys_are_different_objects(s3: S3Client, bucket: str) -> None:
    """Keys are opaque and case sensitive, so nothing may normalise or decode them twice."""
    keys = [
        "a/b",
        "A/b",
        "a//b",
        "/a/b",
        "a/b/",
        "a/./b",
        "a/x/../b",
        "a%2Fb",
        "a",
        "a b",
        "a+b",
        "a%20b",
        "\u00e9",  # one code point
        "e\u0301",  # looks the same, but is two code points
    ]
    for key in keys:
        s3.put_object(Bucket=bucket, Key=key, Body=key.encode())

    stored = {key: s3.get_object(Bucket=bucket, Key=key)["Body"].read() for key in keys}

    assert stored == {key: key.encode() for key in keys}


def test_same_key_in_two_buckets_is_two_objects(s3: S3Client, bucket: str) -> None:
    other_bucket = f"{bucket}-other"
    s3.create_bucket(Bucket=other_bucket)
    s3.put_object(Bucket=bucket, Key="key", Body=b"first")
    s3.put_object(Bucket=other_bucket, Key="key", Body=b"second")

    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"first"
    assert s3.get_object(Bucket=other_bucket, Key="key")["Body"].read() == b"second"


# Object attributes


def test_etag_is_the_quoted_md5_of_the_body(s3: S3Client, bucket: str) -> None:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_Object.html

    The ETag is the MD5 for a single PutObject that is unencrypted or uses SSE-S3.
    """
    expected = f'"{hashlib.md5(ALL_BYTES, usedforsecurity=False).hexdigest()}"'

    assert s3.put_object(Bucket=bucket, Key="key", Body=ALL_BYTES)["ETag"] == expected
    assert s3.get_object(Bucket=bucket, Key="key")["ETag"] == expected


def test_last_modified_is_the_upload_time(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")

    last_modified = s3.get_object(Bucket=bucket, Key="key")["LastModified"]

    # The header only has whole seconds, and the test may pause between the two calls.
    assert abs(datetime.now(UTC) - last_modified) < timedelta(seconds=10)


def test_content_type_is_returned(s3: S3Client, bucket: str) -> None:
    content_type = "text/plain; charset=utf-8"
    s3.put_object(Bucket=bucket, Key="key", Body=b"body", ContentType=content_type)

    assert s3.get_object(Bucket=bucket, Key="key")["ContentType"] == content_type


def test_content_type_defaults_to_binary(s3: S3Client, bucket: str) -> None:
    """AWS's current reference never states this default. It only appears in example responses:

    https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html
    """
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")

    assert s3.get_object(Bucket=bucket, Key="key")["ContentType"] == "binary/octet-stream"


def test_user_metadata_is_returned_with_lowercase_names(s3: S3Client, bucket: str) -> None:
    metadata = {"Camera-Model": "X100 Mark V", "rating": "5"}
    s3.put_object(Bucket=bucket, Key="key", Body=b"body", Metadata=metadata)

    returned = s3.get_object(Bucket=bucket, Key="key")["Metadata"]

    assert returned == {"camera-model": "X100 Mark V", "rating": "5"}


def test_overwriting_replaces_body_content_type_and_metadata(s3: S3Client, bucket: str) -> None:
    s3.put_object(
        Bucket=bucket,
        Key="key",
        Body=b"a longer first body",
        ContentType="text/plain",
        Metadata={"first": "1"},
    )
    s3.put_object(
        Bucket=bucket,
        Key="key",
        Body=b"second",
        ContentType="image/png",
        Metadata={"second": "2"},
    )

    got = s3.get_object(Bucket=bucket, Key="key")

    assert got["Body"].read() == b"second"
    assert got["ContentType"] == "image/png"
    assert got["Metadata"] == {"second": "2"}


# Upload integrity


def test_crc32_sent_by_boto3_is_stored_and_returned(s3: S3Client, bucket: str) -> None:
    """boto3 sends a CRC32 with every upload and asks for it back with every download."""
    expected = crc32_base64(ALL_BYTES)

    assert s3.put_object(Bucket=bucket, Key="key", Body=ALL_BYTES)["ChecksumCRC32"] == expected
    assert s3.get_object(Bucket=bucket, Key="key")["ChecksumCRC32"] == expected


def test_upload_with_wrong_crc32_changes_nothing(s3: S3Client, bucket: str) -> None:
    """https://docs.aws.amazon.com/AmazonS3/latest/userguide/checking-object-integrity-upload.html"""
    s3.put_object(Bucket=bucket, Key="key", Body=b"original")

    with pytest.raises(ClientError) as caught:
        s3.put_object(
            Bucket=bucket, Key="key", Body=b"corrupted", ChecksumCRC32=crc32_base64(b"intended")
        )

    assert_error(caught.value, "BadDigest", 400)
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"original"


def test_upload_with_wrong_content_md5_changes_nothing(s3: S3Client, bucket: str) -> None:
    wrong_md5 = hashlib.md5(b"intended", usedforsecurity=False).digest()
    s3.put_object(Bucket=bucket, Key="key", Body=b"original")

    with pytest.raises(ClientError) as caught:
        s3.put_object(
            Bucket=bucket,
            Key="key",
            Body=b"corrupted",
            ContentMD5=base64.b64encode(wrong_md5).decode(),
        )

    assert_error(caught.value, "BadDigest", 400)
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"original"


# Byte ranges


@pytest.mark.parametrize(
    ("byte_range", "expected_body", "expected_content_range"),
    [
        pytest.param("bytes=0-3", b"0123", "bytes 0-3/10", id="start"),
        pytest.param("bytes=4-4", b"4", "bytes 4-4/10", id="single-byte"),
        pytest.param("bytes=7-", b"789", "bytes 7-9/10", id="open-ended"),
        pytest.param("bytes=-2", b"89", "bytes 8-9/10", id="suffix"),
        pytest.param("bytes=8-99", b"89", "bytes 8-9/10", id="end-past-the-object"),
    ],
)
def test_range_returns_only_those_bytes(
    s3: S3Client, bucket: str, byte_range: str, expected_body: bytes, expected_content_range: str
) -> None:
    """AWS defers to https://www.rfc-editor.org/rfc/rfc9110.html#name-range for these rules."""
    s3.put_object(Bucket=bucket, Key="key", Body=b"0123456789")

    got = s3.get_object(Bucket=bucket, Key="key", Range=byte_range)

    assert got["ResponseMetadata"]["HTTPStatusCode"] == 206
    assert got["ContentRange"] == expected_content_range
    assert got["ContentLength"] == len(expected_body)
    assert got["Body"].read() == expected_body


def test_range_starting_past_the_object_is_rejected(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"0123456789")

    with pytest.raises(ClientError) as caught:
        s3.get_object(Bucket=bucket, Key="key", Range="bytes=10-")

    assert_error(caught.value, "InvalidRange", 416)


# Deleting


def test_deleted_object_is_gone_and_others_remain(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="deleted", Body=b"body")
    s3.put_object(Bucket=bucket, Key="kept", Body=b"body")

    response = s3.delete_object(Bucket=bucket, Key="deleted")

    assert response["ResponseMetadata"]["HTTPStatusCode"] == 204
    with pytest.raises(s3.exceptions.NoSuchKey):
        s3.get_object(Bucket=bucket, Key="deleted")
    assert s3.get_object(Bucket=bucket, Key="kept")["Body"].read() == b"body"


def test_deleting_a_missing_key_succeeds(s3: S3Client, bucket: str) -> None:
    """AWS states this in its Java SDK reference, under deleteObject:

    "If attempting to delete an object that does not exist, Amazon S3 returns a success message
    instead of an error message."
    https://docs.aws.amazon.com/AWSJavaSDK/latest/javadoc/com/amazonaws/services/s3/AmazonS3.html

    204 is the only success status that DeleteObject documents.
    """
    response = s3.delete_object(Bucket=bucket, Key="never-existed")

    assert response["ResponseMetadata"]["HTTPStatusCode"] == 204


# Errors


def test_getting_a_missing_key_fails(s3: S3Client, bucket: str) -> None:
    with pytest.raises(s3.exceptions.NoSuchKey) as caught:
        s3.get_object(Bucket=bucket, Key="never-existed")

    assert_error(caught.value, "NoSuchKey", 404)


def test_putting_into_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(s3.exceptions.NoSuchBucket) as caught:
        s3.put_object(Bucket=bucket_name, Key="key", Body=b"body")

    assert_error(caught.value, "NoSuchBucket", 404)


def test_getting_from_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(s3.exceptions.NoSuchBucket) as caught:
        s3.get_object(Bucket=bucket_name, Key="key")

    assert_error(caught.value, "NoSuchBucket", 404)


def test_deleting_from_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(s3.exceptions.NoSuchBucket) as caught:
        s3.delete_object(Bucket=bucket_name, Key="key")

    assert_error(caught.value, "NoSuchBucket", 404)


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("k" * 1025, id="ascii"),
        # 1,026 bytes of UTF-8 but only 513 characters.
        pytest.param("\u00e9" * 513, id="counted-in-bytes"),
    ],
)
def test_key_over_1024_bytes_is_rejected(s3: S3Client, bucket: str, key: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.put_object(Bucket=bucket, Key=key, Body=b"body")

    assert_error(caught.value, "KeyTooLongError", 400)


def test_user_metadata_over_2_kb_is_rejected(s3: S3Client, bucket: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.put_object(Bucket=bucket, Key="key", Body=b"body", Metadata={"name": "v" * 2048})

    assert_error(caught.value, "MetadataTooLarge", 400)
