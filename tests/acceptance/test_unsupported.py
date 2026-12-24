"""Requests outside the current scope must fail, and must not change anything.

SPEC.md: "An unsupported operation or setting returns an error. It never silently succeeds."

Many S3 operations differ from a basic one only by a query parameter or header. A server that
ignores what it doesn't recognise would delete a bucket when asked to delete its policy.

Reference: https://docs.aws.amazon.com/AmazonS3/latest/API/API_Error.html (NotImplemented, 501)
"""

from collections.abc import Callable

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

type Request = Callable[[S3Client, str], object]

BODY = b"original"


def assert_not_implemented(error: ClientError) -> None:
    assert error.response["Error"]["Code"] == "NotImplemented"
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 501


@pytest.mark.parametrize(
    "request_",
    [
        # Each comment names the basic operation it could be mistaken for.
        # CreateBucket
        pytest.param(
            lambda s3, bucket: s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            ),
            id="PutBucketVersioning",
        ),
        pytest.param(
            lambda s3, bucket: s3.put_bucket_policy(Bucket=bucket, Policy="{}"),
            id="PutBucketPolicy",
        ),
        # DeleteBucket
        pytest.param(
            lambda s3, bucket: s3.delete_bucket_policy(Bucket=bucket), id="DeleteBucketPolicy"
        ),
        # ListObjectsV2
        pytest.param(lambda s3, bucket: s3.get_bucket_policy(Bucket=bucket), id="GetBucketPolicy"),
        pytest.param(
            lambda s3, bucket: s3.list_object_versions(Bucket=bucket), id="ListObjectVersions"
        ),
        # PutObject
        pytest.param(
            lambda s3, bucket: s3.put_object_tagging(
                Bucket=bucket, Key="key", Tagging={"TagSet": [{"Key": "k", "Value": "v"}]}
            ),
            id="PutObjectTagging",
        ),
        pytest.param(
            lambda s3, bucket: s3.copy_object(
                Bucket=bucket, Key="key", CopySource={"Bucket": bucket, "Key": "other"}
            ),
            id="CopyObject",
        ),
        # GetObject
        pytest.param(
            lambda s3, bucket: s3.get_object_acl(Bucket=bucket, Key="key"), id="GetObjectAcl"
        ),
        pytest.param(
            lambda s3, bucket: s3.get_object(Bucket=bucket, Key="key", VersionId="1"),
            id="GetObject-version",
        ),
        pytest.param(
            lambda s3, bucket: s3.get_object(Bucket=bucket, Key="key", IfNoneMatch='"etag"'),
            id="GetObject-conditional",
        ),
        # DeleteObject
        pytest.param(
            lambda s3, bucket: s3.delete_object_tagging(Bucket=bucket, Key="key"),
            id="DeleteObjectTagging",
        ),
        pytest.param(
            lambda s3, bucket: s3.delete_object(Bucket=bucket, Key="key", VersionId="1"),
            id="DeleteObject-version",
        ),
    ],
)
def test_unsupported_operation_changes_nothing(
    s3: S3Client, bucket: str, request_: Request
) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=BODY)
    s3.put_object(Bucket=bucket, Key="other", Body=b"other")

    with pytest.raises(ClientError) as caught:
        request_(s3, bucket)

    assert_not_implemented(caught.value)
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == BODY


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(
            lambda s3, bucket: s3.put_object(
                Bucket=bucket, Key="key", Body=b"new", ACL="public-read"
            ),
            id="ACL",
        ),
        pytest.param(
            lambda s3, bucket: s3.put_object(
                Bucket=bucket, Key="key", Body=b"new", ServerSideEncryption="AES256"
            ),
            id="encryption",
        ),
        pytest.param(
            lambda s3, bucket: s3.put_object(Bucket=bucket, Key="key", Body=b"new", Tagging="k=v"),
            id="tagging",
        ),
        pytest.param(
            lambda s3, bucket: s3.put_object(
                Bucket=bucket, Key="key", Body=b"new", StorageClass="GLACIER"
            ),
            id="storage-class",
        ),
        pytest.param(
            lambda s3, bucket: s3.put_object(
                Bucket=bucket, Key="key", Body=b"new", IfNoneMatch="*"
            ),
            id="conditional",
        ),
        pytest.param(
            lambda s3, bucket: s3.put_object(
                Bucket=bucket, Key="key", Body=b"new", CacheControl="no-cache"
            ),
            id="Cache-Control",
        ),
    ],
)
def test_upload_with_unsupported_setting_changes_nothing(
    s3: S3Client, bucket: str, request_: Request
) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=BODY)

    with pytest.raises(ClientError) as caught:
        request_(s3, bucket)

    assert_not_implemented(caught.value)
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == BODY


def test_bucket_with_unsupported_setting_is_not_created(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.create_bucket(Bucket=bucket_name, ObjectLockEnabledForBucket=True)

    assert_not_implemented(caught.value)
    assert bucket_name not in [entry["Name"] for entry in s3.list_buckets()["Buckets"]]
