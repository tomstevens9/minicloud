"""UpdateAssumeRolePolicy.

Reference: https://docs.aws.amazon.com/IAM/latest/APIReference/API_UpdateAssumeRolePolicy.html
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient

if TYPE_CHECKING:
    from conftest import Installation, Server, User


def trust(*services: str) -> dict[str, Any]:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": list(services)},
                "Action": "sts:AssumeRole",
            }
        ],
    }


LAMBDA = trust("lambda.amazonaws.com")
BOTH = trust("lambda.amazonaws.com", "scheduler.amazonaws.com")
SCHEDULER = trust("scheduler.amazonaws.com")


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def test_only_the_trust_policy_changes(server: Server, iam: IAMClient) -> None:
    name = server.create_role({"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"})
    before = iam.get_role(RoleName=name)["Role"]

    iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(BOTH))

    after = iam.get_role(RoleName=name)["Role"]
    assert after["AssumeRolePolicyDocument"] == BOTH
    assert {**after, "AssumeRolePolicyDocument": None} == {
        **before,
        "AssumeRolePolicyDocument": None,
    }
    assert iam.list_role_policies(RoleName=name)["PolicyNames"] == ["policy"]


@pytest.mark.parametrize(
    "document",
    [
        pytest.param("not JSON", id="not-JSON"),
        pytest.param(json.dumps(trust("ec2.amazonaws.com")), id="another-service"),
    ],
)
def test_unsupported_trust_policy_changes_nothing(
    server: Server, iam: IAMClient, document: str
) -> None:
    name = server.create_role(trust=LAMBDA)

    with pytest.raises(ClientError) as caught:
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=document)

    assert_error(caught.value, "MalformedPolicyDocument", 400)
    assert iam.get_role(RoleName=name)["Role"]["AssumeRolePolicyDocument"] == LAMBDA


def test_missing_role_is_an_error(iam: IAMClient) -> None:
    with pytest.raises(ClientError) as caught:
        iam.update_assume_role_policy(RoleName="missing", PolicyDocument=json.dumps(LAMBDA))

    assert_error(caught.value, "NoSuchEntity", 404)


def test_permission_is_needed(server: Server, user: User) -> None:
    name, other = server.create_role(), server.create_role()
    user.set_policy(
        {
            "Effect": "Allow",
            "Action": "iam:UpdateAssumeRolePolicy",
            "Resource": f"arn:aws:iam::000000000000:role/{name}",
        }
    )

    user.iam().update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(BOTH))
    with pytest.raises(ClientError) as caught:
        user.iam().update_assume_role_policy(RoleName=other, PolicyDocument=json.dumps(BOTH))

    assert_error(caught.value, "AccessDenied", 403)


def test_new_trust_policy_survives_the_server_being_killed(installation: Installation) -> None:
    with installation.run() as server:
        name = server.create_role()
        server.iam().update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(BOTH))
        server.kill()

    with installation.run() as server:
        role = server.iam().get_role(RoleName=name)["Role"]
        assert role["AssumeRolePolicyDocument"] == BOTH


@pytest.mark.usefixtures("function_runtime")
def test_new_trust_policy_takes_effect_immediately(server: Server, iam: IAMClient) -> None:
    function = server.deploy("def handler(event, context): return 1")
    assert function.result() == 1

    iam.update_assume_role_policy(RoleName=function.role, PolicyDocument=json.dumps(SCHEDULER))
    with pytest.raises(ClientError) as caught:
        function.invoke()
    assert_error(caught.value, "AccessDeniedException", 403)

    iam.update_assume_role_policy(RoleName=function.role, PolicyDocument=json.dumps(LAMBDA))
    assert function.result() == 1
