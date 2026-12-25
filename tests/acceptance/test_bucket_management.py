"""HeadBucket, ListBuckets and DeleteBucket. CreateBucket is in test_buckets.py.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadBucket.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListBuckets.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteBucket.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_Error.html (error codes and statuses)
"""

from datetime import UTC, datetime, timedelta

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client


def bucket_names(s3: S3Client) -> list[str]:
    return [bucket["Name"] for bucket in s3.list_buckets()["Buckets"]]


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


# HeadBucket


def test_head_bucket_returns_its_region(s3: S3Client, bucket: str) -> None:
    response = s3.head_bucket(Bucket=bucket)

    assert response["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert response["BucketRegion"] == s3.meta.region_name


def test_head_of_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.head_bucket(Bucket=bucket_name)

    # A HEAD response has no body, so boto3 only has the status to report as the code.
    assert_error(caught.value, "404", 404)


# ListBuckets


def test_list_buckets_includes_name_and_creation_time(s3: S3Client, bucket: str) -> None:
    created = {entry["Name"]: entry["CreationDate"] for entry in s3.list_buckets()["Buckets"]}

    assert abs(datetime.now(UTC) - created[bucket]) < timedelta(seconds=10)


def test_list_buckets_includes_every_bucket_once(s3: S3Client, bucket: str) -> None:
    created = [f"{bucket}-{number}" for number in range(3)]
    for name in created:
        s3.create_bucket(Bucket=name)

    names = bucket_names(s3)

    assert {bucket, *created} <= set(names)
    assert len(names) == len(set(names))


# DeleteBucket


def test_deleted_bucket_is_gone_and_others_remain(s3: S3Client, bucket: str) -> None:
    deleted = f"{bucket}-deleted"
    s3.create_bucket(Bucket=deleted)

    response = s3.delete_bucket(Bucket=deleted)

    assert response["ResponseMetadata"]["HTTPStatusCode"] == 204
    names = bucket_names(s3)
    assert deleted not in names
    assert bucket in names
    with pytest.raises(s3.exceptions.NoSuchBucket):
        s3.put_object(Bucket=deleted, Key="key", Body=b"body")


def test_bucket_with_objects_cannot_be_deleted(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")

    with pytest.raises(ClientError) as caught:
        s3.delete_bucket(Bucket=bucket)

    assert_error(caught.value, "BucketNotEmpty", 409)
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"body"


def test_bucket_can_be_deleted_once_emptied(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")
    s3.delete_object(Bucket=bucket, Key="key")

    s3.delete_bucket(Bucket=bucket)

    assert bucket not in bucket_names(s3)


def test_deleted_bucket_can_be_created_again_and_is_empty(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")
    s3.delete_object(Bucket=bucket, Key="key")
    s3.delete_bucket(Bucket=bucket)

    s3.create_bucket(Bucket=bucket)

    assert s3.list_objects_v2(Bucket=bucket)["KeyCount"] == 0


def test_deleting_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.delete_bucket(Bucket=bucket_name)

    assert_error(caught.value, "NoSuchBucket", 404)
