"""CreateUser, GetUser, ListUsers and DeleteUser.

Reference:
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateUser.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_GetUser.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_ListUsers.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_DeleteUser.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html (names)
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient

if TYPE_CHECKING:
    from conftest import User


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


@pytest.fixture
def name() -> str:
    """A name that no other test uses. The user does not exist yet."""
    return f"user-{uuid.uuid4().hex}"


def test_created_user_can_be_fetched(iam: IAMClient, name: str) -> None:
    created = iam.create_user(UserName=name)["User"]
    got = iam.get_user(UserName=name)["User"]

    assert got == created
    assert got["UserName"] == name
    assert got["Path"] == "/"
    assert got["Arn"] == f"arn:aws:iam::000000000000:user/{name}"
    assert got["UserId"].startswith("AIDA")
    assert abs(datetime.now(UTC) - got["CreateDate"]) < timedelta(minutes=1)


def test_name_may_have_punctuation(iam: IAMClient, name: str) -> None:
    name = f"{name[:40]}_+=,.@-"

    iam.create_user(UserName=name)

    assert iam.get_user(UserName=name)["User"]["UserName"] == name


@pytest.mark.parametrize(
    "bad_name", ["a b", "a/b", "a*", "caf\u00e9", "a:b", "x" * 65], ids=lambda name: name[:5]
)
def test_invalid_name_is_refused(iam: IAMClient, bad_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        iam.create_user(UserName=bad_name)

    assert_error(caught.value, "ValidationError", 400)


def test_names_are_unique_whatever_their_case(iam: IAMClient, name: str) -> None:
    created = iam.create_user(UserName=name)["User"]

    for taken in (name, name.upper()):
        with pytest.raises(ClientError) as caught:
            iam.create_user(UserName=taken)
        assert_error(caught.value, "EntityAlreadyExists", 409)

    assert iam.get_user(UserName=name)["User"] == created


def test_missing_user_is_not_found(iam: IAMClient, name: str) -> None:
    with pytest.raises(ClientError) as get:
        iam.get_user(UserName=name)
    with pytest.raises(ClientError) as delete:
        iam.delete_user(UserName=name)

    assert_error(get.value, "NoSuchEntity", 404)
    assert_error(delete.value, "NoSuchEntity", 404)


def test_list_users_in_pages(iam: IAMClient) -> None:
    created = [iam.create_user(UserName=f"page-{uuid.uuid4().hex}")["User"] for _ in range(5)]

    pages = list(iam.get_paginator("list_users").paginate(PaginationConfig={"PageSize": 2}))

    assert all(len(page["Users"]) <= 2 for page in pages)
    assert [page["IsTruncated"] for page in pages] == [True] * (len(pages) - 1) + [False]
    listed = [user for page in pages for user in page["Users"]]
    names = [user["UserName"] for user in listed]
    assert len(names) == len(set(names))
    assert all(user in listed for user in created)


def test_get_user_without_a_name_describes_the_caller(user: User) -> None:
    user.set_policy({"Effect": "Allow", "Action": "iam:GetUser", "Resource": "*"})

    assert user.iam().get_user()["User"]["UserName"] == user.name


def test_admin_is_not_a_user(iam: IAMClient) -> None:
    """The configured admin has no user, so a request that means "myself" can't be answered."""
    with pytest.raises(ClientError) as get:
        iam.get_user()
    with pytest.raises(ClientError) as create_key:
        iam.create_access_key()

    assert_error(get.value, "ValidationError", 400)
    assert_error(create_key.value, "ValidationError", 400)


def test_deleted_user_is_gone(iam: IAMClient, name: str) -> None:
    iam.create_user(UserName=name)

    iam.delete_user(UserName=name)

    with pytest.raises(ClientError) as caught:
        iam.get_user(UserName=name)
    assert_error(caught.value, "NoSuchEntity", 404)


def test_user_with_an_access_key_is_not_deleted(iam: IAMClient, user: User) -> None:
    with pytest.raises(ClientError) as caught:
        iam.delete_user(UserName=user.name)

    assert_error(caught.value, "DeleteConflict", 409)
    [key] = iam.list_access_keys(UserName=user.name)["AccessKeyMetadata"]
    assert key["AccessKeyId"] == user.access_key_id


def test_user_with_a_policy_is_not_deleted(iam: IAMClient, user: User) -> None:
    user.set_policy({"Effect": "Allow", "Action": "s3:*", "Resource": "*"})
    iam.delete_access_key(UserName=user.name, AccessKeyId=user.access_key_id)

    with pytest.raises(ClientError) as caught:
        iam.delete_user(UserName=user.name)

    assert_error(caught.value, "DeleteConflict", 409)
    iam.delete_user_policy(UserName=user.name, PolicyName="policy")
    iam.delete_user(UserName=user.name)


def test_user_created_again_is_a_different_user(iam: IAMClient, name: str) -> None:
    first = iam.create_user(UserName=name)["User"]
    iam.delete_user(UserName=name)

    second = iam.create_user(UserName=name)["User"]

    assert second["UserId"] != first["UserId"]
