"""Settings that ask for what happens anyway, and checksums, as the hashicorp/aws provider sends.

SPEC.md, milestone 9: "Settings accepted only with the value that asks for what happens anyway. Any
other value is still refused."

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateBucket.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/checking-object-integrity.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateUser.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateRole.html
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from typing import TYPE_CHECKING, Any

import pytest
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Server

TRUST_POLICY = json.dumps(
    {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
)


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


# S3


def test_bucket_may_be_private(s3: S3Client, bucket_name: str) -> None:
    s3.create_bucket(Bucket=bucket_name, ACL="private")

    s3.head_bucket(Bucket=bucket_name)


def test_bucket_with_another_acl_is_not_created(s3: S3Client, bucket_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        s3.create_bucket(Bucket=bucket_name, ACL="public-read")

    assert_error(caught.value, "NotImplemented", 501)
    assert bucket_name not in [entry["Name"] for entry in s3.list_buckets()["Buckets"]]


def test_object_may_have_the_standard_storage_class(s3: S3Client, bucket: str) -> None:
    """test_unsupported.py has the other classes."""
    s3.put_object(Bucket=bucket, Key="key", Body=b"body", StorageClass="STANDARD")

    [entry] = s3.list_objects_v2(Bucket=bucket)["Contents"]
    assert entry["StorageClass"] == "STANDARD"


def test_multipart_upload_may_have_the_standard_storage_class(s3: S3Client, bucket: str) -> None:
    """test_multipart.py has another class. The provider sends this one to change an object."""
    upload = s3.create_multipart_upload(Bucket=bucket, Key="key", StorageClass="STANDARD")
    part = s3.upload_part(
        Bucket=bucket, Key="key", UploadId=upload["UploadId"], PartNumber=1, Body=b"body"
    )
    s3.complete_multipart_upload(
        Bucket=bucket,
        Key="key",
        UploadId=upload["UploadId"],
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
    )

    [entry] = s3.list_objects_v2(Bucket=bucket)["Contents"]
    assert entry["StorageClass"] == "STANDARD"


def client_with_operation_name(server: Server, name: str) -> S3Client:
    """A client that says what its requests are for, as AWS's SDK for Go does."""
    client = server.client()

    def add_name(request: AWSRequest, **_: Any) -> None:
        assert request.url
        request.url += f"{'&' if '?' in request.url else '?'}x-id={name}"

    client.meta.events.register("before-sign.s3", add_name)
    return client


def test_operation_may_be_named(server: Server, bucket: str) -> None:
    client_with_operation_name(server, "PutObject").put_object(Bucket=bucket, Key="k", Body=b"body")
    got = client_with_operation_name(server, "GetObject").get_object(Bucket=bucket, Key="k")
    assert got["Body"].read() == b"body"

    client_with_operation_name(server, "DeleteObject").delete_object(Bucket=bucket, Key="k")
    assert "Contents" not in server.client().list_objects_v2(Bucket=bucket)


def test_operation_with_the_wrong_name_changes_nothing(server: Server, bucket: str) -> None:
    server.client().put_object(Bucket=bucket, Key="key", Body=b"original")

    with pytest.raises(ClientError) as caught:
        client_with_operation_name(server, "PutObjectAcl").put_object(
            Bucket=bucket, Key="key", Body=b"new"
        )

    assert_error(caught.value, "NotImplemented", 501)
    got = server.client().get_object(Bucket=bucket, Key="key")
    assert got["Body"].read() == b"original"


def test_sha256_is_accepted(s3: S3Client, bucket: str) -> None:
    checksum = base64.b64encode(hashlib.sha256(b"body").digest()).decode()

    given = s3.put_object(Bucket=bucket, Key="given", Body=b"body", ChecksumSHA256=checksum)
    computed = s3.put_object(
        Bucket=bucket, Key="computed", Body=b"body", ChecksumAlgorithm="SHA256"
    )

    assert given["ChecksumSHA256"] == checksum
    assert computed["ChecksumSHA256"] == checksum
    for key in ("given", "computed"):
        got = s3.get_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        assert got["Body"].read() == b"body"


def test_wrong_sha256_stores_nothing(s3: S3Client, bucket: str) -> None:
    checksum = base64.b64encode(hashlib.sha256(b"another body").digest()).decode()

    with pytest.raises(ClientError) as caught:
        s3.put_object(Bucket=bucket, Key="key", Body=b"body", ChecksumSHA256=checksum)

    assert_error(caught.value, "BadDigest", 400)
    assert "Contents" not in s3.list_objects_v2(Bucket=bucket)


# IAM


@pytest.fixture
def name() -> str:
    """A name that no other test uses."""
    return f"name-{uuid.uuid4().hex}"


def test_user_may_have_the_default_path(iam: IAMClient, name: str) -> None:
    """test_iam_requests.py has another path."""
    assert iam.create_user(UserName=name, Path="/")["User"]["Path"] == "/"


def test_role_may_have_default_settings(iam: IAMClient, name: str) -> None:
    """test_iam_requests.py has another duration."""
    created = iam.create_role(
        RoleName=name, AssumeRolePolicyDocument=TRUST_POLICY, Path="/", MaxSessionDuration=3600
    )["Role"]

    assert created["Path"] == "/"
    assert created["MaxSessionDuration"] == 3600


def test_role_has_the_default_duration(iam: IAMClient, name: str) -> None:
    iam.create_role(RoleName=name, AssumeRolePolicyDocument=TRUST_POLICY)

    assert iam.get_role(RoleName=name)["Role"]["MaxSessionDuration"] == 3600


def test_role_with_another_path_is_not_created(iam: IAMClient, name: str) -> None:
    with pytest.raises(ClientError) as caught:
        iam.create_role(RoleName=name, AssumeRolePolicyDocument=TRUST_POLICY, Path="/team/")

    assert_error(caught.value, "NotImplemented", 501)
    with pytest.raises(ClientError) as get:
        iam.get_role(RoleName=name)
    assert_error(get.value, "NoSuchEntity", 404)


def test_nothing_is_attached_to_a_user_or_role(iam: IAMClient, name: str) -> None:
    iam.create_user(UserName=name)
    iam.create_role(RoleName=name, AssumeRolePolicyDocument=TRUST_POLICY)

    attached = iam.list_attached_role_policies(RoleName=name)
    profiles = iam.list_instance_profiles_for_role(RoleName=name)
    groups = iam.list_groups_for_user(UserName=name)

    assert attached["AttachedPolicies"] == []
    assert profiles["InstanceProfiles"] == []
    assert groups["Groups"] == []
    assert not any(page["IsTruncated"] for page in (attached, profiles, groups))


def test_nothing_is_listed_for_a_missing_user_or_role(iam: IAMClient, name: str) -> None:
    with pytest.raises(ClientError) as attached:
        iam.list_attached_role_policies(RoleName=name)
    with pytest.raises(ClientError) as profiles:
        iam.list_instance_profiles_for_role(RoleName=name)
    with pytest.raises(ClientError) as groups:
        iam.list_groups_for_user(UserName=name)

    for caught in (attached, profiles, groups):
        assert_error(caught.value, "NoSuchEntity", 404)
