"""DeleteObjects, which deletes many objects in one request.

Reference: https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObjects.html
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

import boto3
import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef

if TYPE_CHECKING:
    from conftest import Server


def identifiers(keys: Iterable[str]) -> list[ObjectIdentifierTypeDef]:
    return [{"Key": key} for key in keys]


def remaining_keys(s3: S3Client, bucket: str) -> list[str]:
    return [entry["Key"] for entry in s3.list_objects_v2(Bucket=bucket).get("Contents", [])]


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def test_deletes_only_the_given_keys(s3: S3Client, bucket: str) -> None:
    for key in ("a", "b", "c"):
        s3.put_object(Bucket=bucket, Key=key, Body=b"body")

    response = s3.delete_objects(Bucket=bucket, Delete={"Objects": identifiers(["a", "c"])})

    assert response["ResponseMetadata"]["HTTPStatusCode"] == 200
    assert {entry["Key"] for entry in response["Deleted"]} == {"a", "c"}
    assert "Errors" not in response
    assert remaining_keys(s3, bucket) == ["b"]


def test_missing_keys_are_reported_as_deleted(s3: S3Client, bucket: str) -> None:
    response = s3.delete_objects(Bucket=bucket, Delete={"Objects": identifiers(["never-existed"])})

    assert [entry["Key"] for entry in response["Deleted"]] == ["never-existed"]
    assert "Errors" not in response


def test_quiet_mode_does_not_report_deleted_keys(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")

    response = s3.delete_objects(
        Bucket=bucket, Delete={"Objects": identifiers(["key"]), "Quiet": True}
    )

    assert "Deleted" not in response
    assert "Errors" not in response
    assert remaining_keys(s3, bucket) == []


def test_unusual_keys_are_deleted_exactly(s3: S3Client, bucket: str) -> None:
    unusual = {'<tag>&"quoted"\'', "with some spaces", "a%2Fb", "a/../b", "caf\u00e9/\u65e5\u672c"}
    similar = {"a/b", "b", "with"}
    for key in unusual | similar:
        s3.put_object(Bucket=bucket, Key=key, Body=b"body")

    response = s3.delete_objects(Bucket=bucket, Delete={"Objects": identifiers(unusual)})

    assert {entry["Key"] for entry in response["Deleted"]} == unusual
    assert set(remaining_keys(s3, bucket)) == similar


def test_1000_keys_are_accepted(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="0999", Body=b"body")

    response = s3.delete_objects(
        Bucket=bucket, Delete={"Objects": identifiers(f"{number:04}" for number in range(1000))}
    )

    assert len(response["Deleted"]) == 1000
    assert remaining_keys(s3, bucket) == []


def test_more_than_1000_keys_are_refused_and_none_deleted(s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="0000", Body=b"body")

    with pytest.raises(ClientError) as caught:
        s3.delete_objects(
            Bucket=bucket, Delete={"Objects": identifiers(f"{number:04}" for number in range(1001))}
        )

    assert_error(caught.value, "MalformedXML", 400)
    assert remaining_keys(s3, bucket) == ["0000"]


def test_deleting_from_a_missing_bucket_fails(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.delete_objects(Bucket=bucket_name, Delete={"Objects": identifiers(["key"])})

    assert_error(caught.value, "NoSuchBucket", 404)


def test_deleting_a_version_is_unsupported_and_deletes_nothing(s3: S3Client, bucket: str) -> None:
    """Ignoring the version would delete the current object instead."""
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")

    with pytest.raises(ClientError) as caught:
        s3.delete_objects(
            Bucket=bucket, Delete={"Objects": [{"Key": "key", "VersionId": "version"}]}
        )

    assert_error(caught.value, "NotImplemented", 501)
    assert remaining_keys(s3, bucket) == ["key"]


def test_boto3_resource_can_list_and_empty_a_bucket(
    server: Server, s3: S3Client, bucket: str
) -> None:
    """These shortcuts are how most scripts empty a bucket. They use ListObjects, then this."""
    for key in ("a", "b", "c"):
        s3.put_object(Bucket=bucket, Key=key, Body=b"body")
    resource = boto3.resource(
        "s3",
        endpoint_url=server.endpoint_url,
        region_name=s3.meta.region_name,
        aws_access_key_id=server.access_key_id,
        aws_secret_access_key=server.secret_access_key,
    ).Bucket(bucket)

    assert [entry.key for entry in resource.objects.all()] == ["a", "b", "c"]
    resource.objects.all().delete()

    assert remaining_keys(s3, bucket) == []
