"""HeadObject.

Reference: https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html

Error responses to HEAD have no body, so boto3 reports the HTTP status as the error code.
"""

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client


def assert_error(error: ClientError, status: int) -> None:
    assert error.response["Error"]["Code"] == str(status)
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


@pytest.mark.parametrize("body", [pytest.param(b"", id="empty"), pytest.param(b"body", id="small")])
def test_head_describes_the_object_as_get_does(s3: S3Client, bucket: str, body: bytes) -> None:
    s3.put_object(
        Bucket=bucket, Key="key", Body=body, ContentType="image/png", Metadata={"rating": "5"}
    )

    head = s3.head_object(Bucket=bucket, Key="key", ChecksumMode="ENABLED")
    got = s3.get_object(Bucket=bucket, Key="key")

    assert head["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert head["ContentLength"] == len(body)
    assert head["ContentType"] == "image/png"
    assert head["Metadata"] == {"rating": "5"}
    assert head["ETag"] == got["ETag"]
    assert head["LastModified"] == got["LastModified"]
    assert head["ChecksumCRC32"] == got["ChecksumCRC32"]


def test_head_with_a_range_returns_the_length_of_the_range(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"0123456789")

    assert s3.head_object(Bucket=bucket, Key="key", Range="bytes=2-4")["ContentLength"] == 3


def test_head_with_a_range_past_the_object_fails(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"0123456789")

    with pytest.raises(ClientError) as caught:
        s3.head_object(Bucket=bucket, Key="key", Range="bytes=10-")

    assert_error(caught.value, 416)


def test_head_of_a_missing_key_fails(s3: S3Client, bucket: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.head_object(Bucket=bucket, Key="never-existed")

    assert_error(caught.value, 404)


def test_head_in_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.head_object(Bucket=bucket_name, Key="key")

    assert_error(caught.value, 404)


def test_head_of_a_deleted_object_fails(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")
    s3.delete_object(Bucket=bucket, Key="key")

    with pytest.raises(ClientError) as caught:
        s3.head_object(Bucket=bucket, Key="key")

    assert_error(caught.value, 404)
