"""Which permission each operation needs, and what a refusal reveals.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html
- https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsidentityandaccessmanagementiam.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html (403 or 404)
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import User

ACCOUNT = "arn:aws:iam::000000000000"
POLICY = json.dumps(
    {
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"}],
    }
)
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


def assert_denied(error: ClientError) -> None:
    # The response to a HEAD request has no body, so boto3 can only report the status.
    assert error.response["Error"]["Code"] in ("AccessDenied", "403")
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 403


def check_permission(user: User, action: str, resource: str, request: Callable[[], object]) -> None:
    """The request is refused with every permission but this one, and works with only this one."""
    allow_all = {"Effect": "Allow", "Action": "*", "Resource": "*"}
    user.set_policy(allow_all, {"Effect": "Deny", "Action": action, "Resource": resource})
    with pytest.raises(ClientError) as caught:
        request()
    assert_denied(caught.value)

    user.set_policy({"Effect": "Allow", "Action": action, "Resource": resource})
    request()


# S3


@dataclass(frozen=True)
class Target:
    bucket: str
    upload_id: str
    etag: str


type S3Request = Callable[[S3Client, Target], object]


@pytest.fixture
def target(s3: S3Client, bucket: str) -> Target:
    """A bucket with the object "key", and an unfinished upload of "big" that has one part."""
    s3.put_object(Bucket=bucket, Key="key", Body=b"body")
    upload_id = s3.create_multipart_upload(Bucket=bucket, Key="big")["UploadId"]
    part = s3.upload_part(Bucket=bucket, Key="big", UploadId=upload_id, PartNumber=1, Body=b"part")
    return Target(bucket, upload_id, part["ETag"])


@pytest.mark.parametrize(
    ("action", "resource", "request_"),
    [
        pytest.param("s3:ListAllMyBuckets", "*", lambda s3, _: s3.list_buckets(), id="ListBuckets"),
        pytest.param(
            "s3:ListBucket",
            "BUCKET",
            lambda s3, target: s3.head_bucket(Bucket=target.bucket),
            id="HeadBucket",
        ),
        pytest.param(
            "s3:ListBucket",
            "BUCKET",
            lambda s3, target: s3.list_objects(Bucket=target.bucket),
            id="ListObjects",
        ),
        pytest.param(
            "s3:ListBucket",
            "BUCKET",
            lambda s3, target: s3.list_objects_v2(Bucket=target.bucket),
            id="ListObjectsV2",
        ),
        pytest.param(
            "s3:ListBucketMultipartUploads",
            "BUCKET",
            lambda s3, target: s3.list_multipart_uploads(Bucket=target.bucket),
            id="ListMultipartUploads",
        ),
        pytest.param(
            "s3:GetObject",
            "BUCKET/key",
            lambda s3, target: s3.get_object(Bucket=target.bucket, Key="key"),
            id="GetObject",
        ),
        pytest.param(
            "s3:GetObject",
            "BUCKET/key",
            lambda s3, target: s3.head_object(Bucket=target.bucket, Key="key"),
            id="HeadObject",
        ),
        pytest.param(
            "s3:PutObject",
            "BUCKET/new",
            lambda s3, target: s3.put_object(Bucket=target.bucket, Key="new", Body=b"body"),
            id="PutObject",
        ),
        pytest.param(
            "s3:DeleteObject",
            "BUCKET/key",
            lambda s3, target: s3.delete_object(Bucket=target.bucket, Key="key"),
            id="DeleteObject",
        ),
        pytest.param(
            "s3:PutObject",
            "BUCKET/new",
            lambda s3, target: s3.create_multipart_upload(Bucket=target.bucket, Key="new"),
            id="CreateMultipartUpload",
        ),
        pytest.param(
            "s3:PutObject",
            "BUCKET/big",
            lambda s3, target: s3.upload_part(
                Bucket=target.bucket,
                Key="big",
                UploadId=target.upload_id,
                PartNumber=2,
                Body=b"part",
            ),
            id="UploadPart",
        ),
        pytest.param(
            "s3:ListMultipartUploadParts",
            "BUCKET/big",
            lambda s3, target: s3.list_parts(
                Bucket=target.bucket, Key="big", UploadId=target.upload_id
            ),
            id="ListParts",
        ),
        pytest.param(
            "s3:PutObject",
            "BUCKET/big",
            lambda s3, target: s3.complete_multipart_upload(
                Bucket=target.bucket,
                Key="big",
                UploadId=target.upload_id,
                MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": target.etag}]},
            ),
            id="CompleteMultipartUpload",
        ),
        pytest.param(
            "s3:AbortMultipartUpload",
            "BUCKET/big",
            lambda s3, target: s3.abort_multipart_upload(
                Bucket=target.bucket, Key="big", UploadId=target.upload_id
            ),
            id="AbortMultipartUpload",
        ),
    ],
)
def test_s3_operation_needs_its_permission(
    user: User, target: Target, action: str, resource: str, request_: S3Request
) -> None:
    if resource != "*":
        resource = f"arn:aws:s3:::{resource.replace('BUCKET', target.bucket)}"
    s3 = user.s3()

    check_permission(user, action, resource, lambda: request_(s3, target))


def test_creating_and_deleting_a_bucket_need_their_permissions(
    user: User, bucket_name: str
) -> None:
    s3 = user.s3()
    arn = f"arn:aws:s3:::{bucket_name}"

    check_permission(user, "s3:CreateBucket", arn, lambda: s3.create_bucket(Bucket=bucket_name))
    check_permission(user, "s3:DeleteBucket", arn, lambda: s3.delete_bucket(Bucket=bucket_name))


def test_refused_requests_change_nothing(s3: S3Client, user: User, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"original")
    user.set_policy({"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"})
    own_s3 = user.s3()

    with pytest.raises(ClientError) as put:
        own_s3.put_object(Bucket=bucket, Key="key", Body=b"replaced")
    with pytest.raises(ClientError) as delete:
        own_s3.delete_object(Bucket=bucket, Key="key")

    assert_denied(put.value)
    assert_denied(delete.value)
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"original"


def test_bulk_delete_checks_each_object(s3: S3Client, user: User, bucket: str) -> None:
    for key in ("mine/a", "mine/b", "theirs/c"):
        s3.put_object(Bucket=bucket, Key=key, Body=b"body")
    user.set_policy(
        {
            "Effect": "Allow",
            "Action": "s3:DeleteObject",
            "Resource": f"arn:aws:s3:::{bucket}/mine/*",
        }
    )

    result = user.s3().delete_objects(
        Bucket=bucket,
        Delete={"Objects": [{"Key": key} for key in ("mine/a", "theirs/c", "mine/b")]},
    )

    assert sorted(entry["Key"] for entry in result["Deleted"]) == ["mine/a", "mine/b"]
    assert [(entry["Key"], entry["Code"]) for entry in result["Errors"]] == [
        ("theirs/c", "AccessDenied")
    ]
    assert [entry["Key"] for entry in s3.list_objects_v2(Bucket=bucket)["Contents"]] == ["theirs/c"]


def test_missing_object_is_reported_only_to_those_who_may_list(user: User, bucket: str) -> None:
    get = {"Effect": "Allow", "Action": "s3:GetObject", "Resource": f"arn:aws:s3:::{bucket}/*"}
    list_ = {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": f"arn:aws:s3:::{bucket}"}
    s3 = user.s3()

    user.set_policy(get)
    with pytest.raises(ClientError) as hidden_get:
        s3.get_object(Bucket=bucket, Key="missing")
    with pytest.raises(ClientError) as hidden_head:
        s3.head_object(Bucket=bucket, Key="missing")
    user.set_policy(get, list_)
    with pytest.raises(ClientError) as shown_get:
        s3.get_object(Bucket=bucket, Key="missing")
    with pytest.raises(ClientError) as shown_head:
        s3.head_object(Bucket=bucket, Key="missing")

    assert_denied(hidden_get.value)
    assert_denied(hidden_head.value)
    assert shown_get.value.response["Error"]["Code"] == "NoSuchKey"
    assert shown_head.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404


def test_refusal_does_not_reveal_whether_a_bucket_exists(user: User, bucket: str) -> None:
    for name in (bucket, f"{bucket}-missing"):
        with pytest.raises(ClientError) as caught:
            user.s3().list_objects_v2(Bucket=name)
        assert_denied(caught.value)


# IAM


@dataclass(frozen=True)
class Names:
    user: str
    role: str
    key_id: str


type IAMRequest = Callable[[IAMClient, Names], object]


@pytest.fixture
def names(iam: IAMClient) -> Names:
    """A user with a key and a policy, and a role with a policy. "-new" ones don't exist yet."""
    name = uuid.uuid4().hex
    iam.create_user(UserName=name)
    iam.put_user_policy(UserName=name, PolicyName="policy", PolicyDocument=POLICY)
    iam.create_role(RoleName=name, AssumeRolePolicyDocument=TRUST_POLICY)
    iam.put_role_policy(RoleName=name, PolicyName="policy", PolicyDocument=POLICY)
    key_id = iam.create_access_key(UserName=name)["AccessKey"]["AccessKeyId"]
    return Names(name, name, key_id)


@pytest.mark.parametrize(
    ("action", "resource", "request_"),
    [
        pytest.param(
            "iam:CreateUser",
            "user/NAME-new",
            lambda iam, names: iam.create_user(UserName=f"{names.user}-new"),
            id="CreateUser",
        ),
        pytest.param(
            "iam:GetUser",
            "user/NAME",
            lambda iam, names: iam.get_user(UserName=names.user),
            id="GetUser",
        ),
        pytest.param("iam:ListUsers", "*", lambda iam, _: iam.list_users(), id="ListUsers"),
        pytest.param(
            "iam:CreateAccessKey",
            "user/NAME",
            lambda iam, names: iam.create_access_key(UserName=names.user),
            id="CreateAccessKey",
        ),
        pytest.param(
            "iam:ListAccessKeys",
            "user/NAME",
            lambda iam, names: iam.list_access_keys(UserName=names.user),
            id="ListAccessKeys",
        ),
        pytest.param(
            "iam:DeleteAccessKey",
            "user/NAME",
            lambda iam, names: iam.delete_access_key(UserName=names.user, AccessKeyId=names.key_id),
            id="DeleteAccessKey",
        ),
        pytest.param(
            "iam:PutUserPolicy",
            "user/NAME",
            lambda iam, names: iam.put_user_policy(
                UserName=names.user, PolicyName="new", PolicyDocument=POLICY
            ),
            id="PutUserPolicy",
        ),
        pytest.param(
            "iam:GetUserPolicy",
            "user/NAME",
            lambda iam, names: iam.get_user_policy(UserName=names.user, PolicyName="policy"),
            id="GetUserPolicy",
        ),
        pytest.param(
            "iam:ListUserPolicies",
            "user/NAME",
            lambda iam, names: iam.list_user_policies(UserName=names.user),
            id="ListUserPolicies",
        ),
        pytest.param(
            "iam:DeleteUserPolicy",
            "user/NAME",
            lambda iam, names: iam.delete_user_policy(UserName=names.user, PolicyName="policy"),
            id="DeleteUserPolicy",
        ),
        pytest.param(
            "iam:CreateRole",
            "role/NAME-new",
            lambda iam, names: iam.create_role(
                RoleName=f"{names.role}-new", AssumeRolePolicyDocument=TRUST_POLICY
            ),
            id="CreateRole",
        ),
        pytest.param(
            "iam:GetRole",
            "role/NAME",
            lambda iam, names: iam.get_role(RoleName=names.role),
            id="GetRole",
        ),
        pytest.param("iam:ListRoles", "*", lambda iam, _: iam.list_roles(), id="ListRoles"),
        pytest.param(
            "iam:PutRolePolicy",
            "role/NAME",
            lambda iam, names: iam.put_role_policy(
                RoleName=names.role, PolicyName="new", PolicyDocument=POLICY
            ),
            id="PutRolePolicy",
        ),
        pytest.param(
            "iam:GetRolePolicy",
            "role/NAME",
            lambda iam, names: iam.get_role_policy(RoleName=names.role, PolicyName="policy"),
            id="GetRolePolicy",
        ),
        pytest.param(
            "iam:ListRolePolicies",
            "role/NAME",
            lambda iam, names: iam.list_role_policies(RoleName=names.role),
            id="ListRolePolicies",
        ),
        pytest.param(
            "iam:DeleteRolePolicy",
            "role/NAME",
            lambda iam, names: iam.delete_role_policy(RoleName=names.role, PolicyName="policy"),
            id="DeleteRolePolicy",
        ),
    ],
)
def test_iam_operation_needs_its_permission(
    user: User, names: Names, action: str, resource: str, request_: IAMRequest
) -> None:
    if resource != "*":
        resource = f"{ACCOUNT}:{resource.replace('NAME', names.user)}"
    iam = user.iam()

    check_permission(user, action, resource, lambda: request_(iam, names))


def test_deleting_users_and_roles_needs_permission(user: User, iam: IAMClient) -> None:
    name = uuid.uuid4().hex
    iam.create_user(UserName=name)
    iam.create_role(RoleName=name, AssumeRolePolicyDocument=TRUST_POLICY)
    own_iam = user.iam()

    check_permission(
        user, "iam:DeleteUser", f"{ACCOUNT}:user/{name}", lambda: own_iam.delete_user(UserName=name)
    )
    check_permission(
        user, "iam:DeleteRole", f"{ACCOUNT}:role/{name}", lambda: own_iam.delete_role(RoleName=name)
    )


def test_user_without_permissions_cannot_give_themself_any(user: User) -> None:
    with pytest.raises(ClientError) as caught:
        user.iam().put_user_policy(UserName=user.name, PolicyName="p", PolicyDocument=POLICY)

    assert_denied(caught.value)


def test_refusal_does_not_reveal_whether_a_user_exists(user: User, names: Names) -> None:
    for name in (names.user, "nobody"):
        with pytest.raises(ClientError) as caught:
            user.iam().get_user(UserName=name)
        assert_denied(caught.value)
