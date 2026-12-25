"""CreateAccessKey, ListAccessKeys and DeleteAccessKey.

Reference:
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateAccessKey.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_ListAccessKeys.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_DeleteAccessKey.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/id_credentials_access-keys.html (two per user)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient

if TYPE_CHECKING:
    from conftest import Server, User

ALLOW_ALL = {"Effect": "Allow", "Action": "*", "Resource": "*"}


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def test_new_key_is_active_and_belongs_to_the_user(iam: IAMClient, user: User) -> None:
    key = iam.create_access_key(UserName=user.name)["AccessKey"]

    assert key["UserName"] == user.name
    assert key["Status"] == "Active"
    assert key["AccessKeyId"].startswith("AKIA")
    # The shortest and longest that AWS allows.
    assert 16 <= len(key["AccessKeyId"]) <= 128
    assert len(key["SecretAccessKey"]) >= 40
    assert abs(datetime.now(UTC) - key["CreateDate"]) < timedelta(minutes=1)


def test_each_key_is_different(iam: IAMClient, user: User) -> None:
    second = iam.create_access_key(UserName=user.name)["AccessKey"]

    assert second["AccessKeyId"] != user.access_key_id
    assert second["SecretAccessKey"] != user.secret_access_key


def test_listing_never_shows_the_secret(iam: IAMClient, user: User) -> None:
    response = iam.list_access_keys(UserName=user.name)

    [key] = response["AccessKeyMetadata"]
    assert key["AccessKeyId"] == user.access_key_id
    assert key["UserName"] == user.name
    assert key["Status"] == "Active"
    assert user.secret_access_key not in str(response)


def test_list_keys_in_pages(iam: IAMClient, user: User) -> None:
    second = iam.create_access_key(UserName=user.name)["AccessKey"]["AccessKeyId"]

    pages = iam.get_paginator("list_access_keys").paginate(
        UserName=user.name, PaginationConfig={"PageSize": 1}
    )
    listed = [[key["AccessKeyId"] for key in page["AccessKeyMetadata"]] for page in pages]

    assert sorted(listed) == sorted([[user.access_key_id], [second]])


def test_third_key_is_refused(iam: IAMClient, user: User) -> None:
    iam.create_access_key(UserName=user.name)

    with pytest.raises(ClientError) as caught:
        iam.create_access_key(UserName=user.name)

    assert_error(caught.value, "LimitExceeded", 409)
    assert len(iam.list_access_keys(UserName=user.name)["AccessKeyMetadata"]) == 2


def test_missing_user_is_not_found(iam: IAMClient) -> None:
    with pytest.raises(ClientError) as create:
        iam.create_access_key(UserName="nobody")
    with pytest.raises(ClientError) as list_:
        iam.list_access_keys(UserName="nobody")

    assert_error(create.value, "NoSuchEntity", 404)
    assert_error(list_.value, "NoSuchEntity", 404)


def test_deleted_key_stops_working_immediately(iam: IAMClient, user: User) -> None:
    """The clients are used before and after, so they also reuse their connections."""
    user.set_policy(ALLOW_ALL)
    s3, own_iam = user.s3(), user.iam()
    s3.list_buckets()
    own_iam.list_users()

    iam.delete_access_key(UserName=user.name, AccessKeyId=user.access_key_id)

    with pytest.raises(ClientError) as list_buckets:
        s3.list_buckets()
    with pytest.raises(ClientError) as list_users:
        own_iam.list_users()
    assert_error(list_buckets.value, "InvalidAccessKeyId", 403)
    assert_error(list_users.value, "InvalidClientTokenId", 403)
    assert iam.list_access_keys(UserName=user.name)["AccessKeyMetadata"] == []


def test_deleting_one_key_leaves_the_other(iam: IAMClient, server: Server, user: User) -> None:
    user.set_policy(ALLOW_ALL)
    second = iam.create_access_key(UserName=user.name)["AccessKey"]

    iam.delete_access_key(UserName=user.name, AccessKeyId=user.access_key_id)

    s3 = server.client(
        access_key_id=second["AccessKeyId"], secret_access_key=second["SecretAccessKey"]
    )
    assert s3.list_buckets()["ResponseMetadata"]["HTTPStatusCode"] == 200


def test_key_is_not_deleted_through_another_user(
    iam: IAMClient, server: Server, user: User
) -> None:
    other = server.create_user()

    for key_id in (user.access_key_id, "AKIADOESNOTEXIST0000"):
        with pytest.raises(ClientError) as caught:
            iam.delete_access_key(UserName=other.name, AccessKeyId=key_id)
        assert_error(caught.value, "NoSuchEntity", 404)

    [key] = iam.list_access_keys(UserName=user.name)["AccessKeyMetadata"]
    assert key["AccessKeyId"] == user.access_key_id


def test_user_can_replace_their_own_key(user: User) -> None:
    """Without a name, these operations are about the user who signed the request."""
    user.set_policy(
        {
            "Effect": "Allow",
            "Action": "iam:*AccessKey*",
            "Resource": f"arn:aws:iam::000000000000:user/{user.name}",
        }
    )
    own_iam = user.iam()

    new = own_iam.create_access_key()["AccessKey"]
    listed = [key["AccessKeyId"] for key in own_iam.list_access_keys()["AccessKeyMetadata"]]
    own_iam.delete_access_key(AccessKeyId=new["AccessKeyId"])

    assert new["UserName"] == user.name
    assert sorted(listed) == sorted([user.access_key_id, new["AccessKeyId"]])
    [left] = own_iam.list_access_keys()["AccessKeyMetadata"]
    assert left["AccessKeyId"] == user.access_key_id


def test_secrets_are_not_logged(server: Server, user: User) -> None:
    user.set_policy(ALLOW_ALL)
    user.s3().list_buckets()

    log = server.log_path.read_text()

    assert log
    assert user.secret_access_key not in log
