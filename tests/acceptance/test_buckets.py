"""CreateBucket.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateBucket.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/bucketnamingrules.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_Error.html (error codes and statuses)

The region is custom, so location handling differs from AWS. See "Differences from AWS" in SPEC.md.
"""

from typing import Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client


def test_create_bucket_returns_its_location(s3: S3Client, bucket_name: str) -> None:
    response = s3.create_bucket(Bucket=bucket_name)

    assert response["ResponseMetadata"]["HTTPStatusCode"] == 200
    # A deliberate difference: outside us-east-1, AWS returns a URL on amazonaws.com.
    assert response["Location"] == f"/{bucket_name}"


def test_created_bucket_accepts_objects(s3: S3Client, bucket_name: str) -> None:
    s3.create_bucket(Bucket=bucket_name)

    s3.put_object(Bucket=bucket_name, Key="key", Body=b"body")

    assert s3.get_object(Bucket=bucket_name, Key="key")["Body"].read() == b"body"


def test_bucket_can_be_created_in_the_servers_region(s3: S3Client, bucket_name: str) -> None:
    # Any, because boto3's type stubs only allow the names of real AWS Regions.
    configuration: Any = {"LocationConstraint": s3.meta.region_name}

    s3.create_bucket(Bucket=bucket_name, CreateBucketConfiguration=configuration)

    s3.put_object(Bucket=bucket_name, Key="key", Body=b"body")


def test_bucket_cannot_be_created_in_another_region(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.create_bucket(
            Bucket=bucket_name, CreateBucketConfiguration={"LocationConstraint": "eu-west-1"}
        )

    assert caught.value.response["Error"]["Code"] == "InvalidLocationConstraint"
    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 400
    with pytest.raises(s3.exceptions.NoSuchBucket):
        s3.put_object(Bucket=bucket_name, Key="key", Body=b"body")


def test_recreating_own_bucket_fails_and_keeps_its_objects(s3: S3Client, bucket: str) -> None:
    """AWS does this in every Region except us-east-1, which returns 200."""
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")

    with pytest.raises(s3.exceptions.BucketAlreadyOwnedByYou) as caught:
        s3.create_bucket(Bucket=bucket)

    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 409
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"body"


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("abc", id="shortest"),
        pytest.param("a" * 63, id="longest"),
        pytest.param("my.example.s3.bucket", id="periods"),
        pytest.param("0-starts-and-ends-with-digit-9", id="digits-and-hyphens"),
    ],
)
def test_valid_bucket_names_are_accepted(s3: S3Client, name: str) -> None:
    assert s3.create_bucket(Bucket=name)["Location"] == f"/{name}"


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("ab", id="too-short"),
        pytest.param("a" * 64, id="too-long"),
        pytest.param("Uppercase", id="uppercase"),
        pytest.param("under_score", id="underscore"),
        pytest.param("-starts-with-hyphen", id="starts-with-hyphen"),
        pytest.param("ends-with-hyphen-", id="ends-with-hyphen"),
        pytest.param("two..periods", id="adjacent-periods"),
        pytest.param("192.168.5.4", id="ip-address"),
        pytest.param("xn--reserved", id="reserved-prefix"),
        pytest.param("reserved-s3alias", id="reserved-suffix"),
    ],
)
def test_invalid_bucket_names_are_rejected(s3: S3Client, name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.create_bucket(Bucket=name)

    assert caught.value.response["Error"]["Code"] == "InvalidBucketName"
    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 400
