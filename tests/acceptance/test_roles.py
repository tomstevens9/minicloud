"""CreateRole, GetRole, ListRoles and DeleteRole.

Nothing can use a role until functions exist, in milestone 5. Until then a role is only stored, so
the decisions its policies lead to are tested through users, which follow the same rules.

Reference:
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateRole.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_GetRole.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_ListRoles.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_DeleteRole.html
- https://docs.aws.amazon.com/lambda/latest/dg/lambda-intro-execution-role.html (trust policy)
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient

TRUST_STATEMENT: dict[str, Any] = {
    "Effect": "Allow",
    "Principal": {"Service": "lambda.amazonaws.com"},
    "Action": "sts:AssumeRole",
}
TRUST_POLICY = {"Version": "2012-10-17", "Statement": [TRUST_STATEMENT]}


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


@pytest.fixture
def name() -> str:
    """A name that no other test uses. The role does not exist yet."""
    return f"role-{uuid.uuid4().hex}"


def test_created_role_can_be_fetched(iam: IAMClient, name: str) -> None:
    created = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(TRUST_POLICY))
    got = iam.get_role(RoleName=name)["Role"]

    assert got == created["Role"]
    assert got["RoleName"] == name
    assert got["Path"] == "/"
    assert got["Arn"] == f"arn:aws:iam::000000000000:role/{name}"
    assert got["RoleId"].startswith("AROA")
    assert got["AssumeRolePolicyDocument"] == TRUST_POLICY
    assert abs(datetime.now(UTC) - got["CreateDate"]) < timedelta(minutes=1)


@pytest.mark.parametrize("bad_name", ["a b", "a/b", "x" * 65], ids=lambda name: name[:5])
def test_invalid_name_is_refused(iam: IAMClient, bad_name: str) -> None:
    with pytest.raises(ClientError) as caught:
        iam.create_role(RoleName=bad_name, AssumeRolePolicyDocument=json.dumps(TRUST_POLICY))

    assert_error(caught.value, "ValidationError", 400)


def test_names_are_unique_whatever_their_case(iam: IAMClient, name: str) -> None:
    iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(TRUST_POLICY))

    for taken in (name, name.upper()):
        with pytest.raises(ClientError) as caught:
            iam.create_role(RoleName=taken, AssumeRolePolicyDocument=json.dumps(TRUST_POLICY))
        assert_error(caught.value, "EntityAlreadyExists", 409)


@pytest.mark.parametrize(
    "document",
    [
        pytest.param("not JSON", id="not-JSON"),
        pytest.param(
            json.dumps(
                {"Version": "2012-10-17", "Statement": [{**TRUST_STATEMENT, "Resource": "*"}]}
            ),
            id="Resource",
        ),
        pytest.param(
            json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            **TRUST_STATEMENT,
                            "Condition": {"StringEquals": {"aws:SourceAccount": "000000000000"}},
                        }
                    ],
                }
            ),
            id="Condition",
        ),
        pytest.param(
            json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole"}],
                }
            ),
            id="no-Principal",
        ),
        # Nothing but a function can take on a role, so these would never have any effect.
        pytest.param(
            json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {**TRUST_STATEMENT, "Principal": {"AWS": "arn:aws:iam::000000000000:root"}}
                    ],
                }
            ),
            id="trusts-an-account",
        ),
        pytest.param(
            json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {**TRUST_STATEMENT, "Principal": {"Service": "ec2.amazonaws.com"}}
                    ],
                }
            ),
            id="trusts-another-service",
        ),
    ],
)
def test_unsupported_trust_policy_is_refused(iam: IAMClient, name: str, document: str) -> None:
    with pytest.raises(ClientError) as caught:
        iam.create_role(RoleName=name, AssumeRolePolicyDocument=document)

    assert_error(caught.value, "MalformedPolicyDocument", 400)
    with pytest.raises(ClientError) as get:
        iam.get_role(RoleName=name)
    assert_error(get.value, "NoSuchEntity", 404)


def test_list_roles_in_pages(iam: IAMClient) -> None:
    created = [
        iam.create_role(
            RoleName=f"page-{uuid.uuid4().hex}", AssumeRolePolicyDocument=json.dumps(TRUST_POLICY)
        )["Role"]
        for _ in range(3)
    ]

    pages = list(iam.get_paginator("list_roles").paginate(PaginationConfig={"PageSize": 2}))

    assert all(len(page["Roles"]) <= 2 for page in pages)
    listed = [role for page in pages for role in page["Roles"]]
    names = [role["RoleName"] for role in listed]
    assert len(names) == len(set(names))
    assert all(role in listed for role in created)


def test_deleted_role_is_gone(iam: IAMClient, name: str) -> None:
    iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(TRUST_POLICY))

    iam.delete_role(RoleName=name)

    with pytest.raises(ClientError) as get:
        iam.get_role(RoleName=name)
    with pytest.raises(ClientError) as delete:
        iam.delete_role(RoleName=name)
    assert_error(get.value, "NoSuchEntity", 404)
    assert_error(delete.value, "NoSuchEntity", 404)


def test_role_with_a_policy_is_not_deleted(iam: IAMClient, name: str) -> None:
    iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(TRUST_POLICY))
    statement = {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"}
    iam.put_role_policy(
        RoleName=name,
        PolicyName="read",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [statement]}),
    )

    with pytest.raises(ClientError) as caught:
        iam.delete_role(RoleName=name)

    assert_error(caught.value, "DeleteConflict", 409)
    iam.delete_role_policy(RoleName=name, PolicyName="read")
    iam.delete_role(RoleName=name)
