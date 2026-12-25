"""The table of policy cases: which requests a user's policies allow.

SPEC.md: "Explicit deny beats allow, and no match means deny."

Every case asks for the same thing: reading the object "2026/a:b.txt" in a new bucket. BUCKET in a
resource stands for that bucket's name.

Reference:
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_evaluation-logic.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_elements_action.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_elements_resource.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_grammar.html
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Server, User

KEY = "2026/a:b.txt"
OBJECT = f"arn:aws:s3:::BUCKET/{KEY}"

type Statement = dict[str, Any]


def allow(action: str | list[str] = "s3:GetObject", resource: str | list[str] = "*") -> Statement:
    return {"Effect": "Allow", "Action": action, "Resource": resource}


def deny(action: str | list[str] = "s3:GetObject", resource: str | list[str] = "*") -> Statement:
    return {"Effect": "Deny", "Action": action, "Resource": resource}


def can_read(user: User, bucket: str) -> bool:
    try:
        body = user.s3().get_object(Bucket=bucket, Key=KEY)["Body"].read()
    except ClientError as error:
        assert error.response["Error"]["Code"] == "AccessDenied"
        assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 403
        return False
    assert body == b"body"
    return True


@pytest.mark.parametrize(
    ("statements", "expected"),
    [
        # Actions
        pytest.param([allow()], True, id="exact-action"),
        pytest.param([allow("*")], True, id="any-action"),
        pytest.param([allow("s3:*")], True, id="any-action-of-the-service"),
        pytest.param([allow("s3:Get*")], True, id="action-prefix"),
        pytest.param([allow("s3:*Object")], True, id="action-suffix"),
        pytest.param([allow("s3:G*O*t")], True, id="several-wildcards"),
        pytest.param([allow("s3:Get?bject")], True, id="one-character"),
        pytest.param([allow("s3:GetObject?")], False, id="one-character-is-not-none"),
        pytest.param([allow("S3:getobject")], True, id="action-in-another-case"),
        pytest.param([allow(["s3:PutObject", "s3:GetObject"])], True, id="action-in-list"),
        pytest.param([allow("s3:PutObject")], False, id="another-action"),
        pytest.param([allow("s3:GetObjectAcl")], False, id="longer-action"),
        pytest.param([allow("s3:Get")], False, id="prefix-without-wildcard"),
        pytest.param([allow("iam:*")], False, id="another-service"),
        pytest.param([allow("s3:.*")], False, id="action-is-not-a-regular-expression"),
        # Resources
        pytest.param([allow(resource=OBJECT)], True, id="exact-object"),
        pytest.param([allow(resource="arn:aws:s3:::BUCKET/*")], True, id="any-object-in-bucket"),
        pytest.param([allow(resource="arn:aws:s3:::BUCKET/2026/*")], True, id="key-prefix"),
        pytest.param([allow(resource="arn:aws:s3:::BUCKET*")], True, id="wildcard-crosses-slash"),
        pytest.param([allow(resource="arn:aws:s3:::*")], True, id="any-bucket"),
        pytest.param([allow(resource="arn:aws:s3:::*/a:?.txt")], True, id="wildcards-inside"),
        pytest.param([allow(resource="arn:aws:s3:*:*:BUCKET/*")], True, id="wildcard-region"),
        pytest.param([allow(resource="arn:aws:s3")], True, id="incomplete-ARN"),
        pytest.param([allow(resource=["arn:aws:s3:::other", OBJECT])], True, id="object-in-list"),
        pytest.param(
            [allow(resource="arn:aws:s3:::BUCKET")], False, id="bucket-is-not-its-objects"
        ),
        pytest.param([allow(resource="arn:aws:s3:::BUCKET/2025/*")], False, id="another-prefix"),
        pytest.param([allow(resource="arn:aws:s3:::other/*")], False, id="another-bucket"),
        pytest.param([allow(resource=OBJECT.replace("txt", "TXT"))], False, id="key-in-other-case"),
        pytest.param([allow(resource=OBJECT.replace(".", "?"))], True, id="one-character-in-key"),
        pytest.param([allow(resource=OBJECT.replace("a:b", "[a]:b"))], False, id="not-a-glob"),
        pytest.param([allow(resource="arn:aws:iam:::BUCKET/*")], False, id="ARN-of-other-service"),
        # Several statements
        pytest.param([], False, id="no-policy"),
        pytest.param([allow("s3:PutObject"), allow()], True, id="one-of-two-allows"),
        pytest.param([allow(), deny()], False, id="deny-after-allow"),
        pytest.param([deny(), allow()], False, id="deny-before-allow"),
        pytest.param([allow("*"), deny("s3:Get*", "arn:aws:s3:::BUCKET/2026/*")], False, id="deny"),
        pytest.param([allow(), deny("s3:PutObject")], True, id="deny-of-another-action"),
        pytest.param([allow(), deny(resource="arn:aws:s3:::other/*")], True, id="deny-elsewhere"),
        pytest.param([deny("s3:PutObject")], False, id="only-an-unrelated-deny"),
        # The action and the resource must match in the same statement.
        pytest.param(
            [allow("s3:PutObject", OBJECT), allow("s3:GetObject", "arn:aws:s3:::other/*")],
            False,
            id="halves-of-two-statements",
        ),
    ],
)
def test_policy_decides(
    s3: S3Client, user: User, bucket: str, statements: list[Statement], expected: bool
) -> None:
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"body")
    if statements:
        user.set_policy(*json.loads(json.dumps(statements).replace("BUCKET", bucket)))

    assert can_read(user, bucket) is expected


def test_all_of_a_users_policies_count(s3: S3Client, user: User, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"body")
    user.set_policy(allow("s3:PutObject"), name="write")
    assert not can_read(user, bucket)

    user.set_policy(allow(), name="read")
    assert can_read(user, bucket)

    user.set_policy(deny(), name="deny")
    assert not can_read(user, bucket)


def test_changes_take_effect_immediately(
    s3: S3Client, iam: IAMClient, user: User, bucket: str
) -> None:
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"body")
    user.set_policy(allow())
    assert can_read(user, bucket)

    user.set_policy(allow("s3:PutObject"))
    assert not can_read(user, bucket)

    user.set_policy(allow())
    assert can_read(user, bucket)
    iam.delete_user_policy(UserName=user.name, PolicyName="policy")
    assert not can_read(user, bucket)


def test_policy_applies_to_no_one_else(
    s3: S3Client, server: Server, user: User, bucket: str
) -> None:
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"body")
    user.set_policy(allow("*"))

    assert not can_read(server.create_user(), bucket)
