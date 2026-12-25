"""Storing inline policies on users and roles, and refusing those that can't be followed exactly.

SPEC.md: "A policy containing an unsupported element is rejected, not ignored."

Reference:
- https://docs.aws.amazon.com/IAM/latest/APIReference/API_PutUserPolicy.html, and the pages for
  Get, List and Delete, and for roles
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_grammar.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_elements.html
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html (sizes)
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Literal

import pytest
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient

if TYPE_CHECKING:
    from conftest import User

STATEMENT: dict[str, Any] = {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"}


def policy(*statements: object, **others: object) -> str:
    return json.dumps({"Version": "2012-10-17", "Statement": statements, **others})


def without(name: str) -> dict[str, Any]:
    return {key: value for key, value in STATEMENT.items() if key != name}


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


class Owner:
    """A user or a role, so that each test can be run on both."""

    def __init__(self, iam: IAMClient, kind: Literal["user", "role"]) -> None:
        self._iam = iam
        self._kind = kind
        self.name = f"{kind}-{uuid.uuid4().hex}"
        if kind == "user":
            iam.create_user(UserName=self.name)
        else:
            trust = {
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
            iam.create_role(RoleName=self.name, AssumeRolePolicyDocument=policy(trust))

    def put(self, name: str, document: str) -> None:
        if self._kind == "user":
            self._iam.put_user_policy(UserName=self.name, PolicyName=name, PolicyDocument=document)
        else:
            self._iam.put_role_policy(RoleName=self.name, PolicyName=name, PolicyDocument=document)

    def get(self, name: str) -> object:
        if self._kind == "user":
            user_policy = self._iam.get_user_policy(UserName=self.name, PolicyName=name)
            assert (user_policy["UserName"], user_policy["PolicyName"]) == (self.name, name)
            return user_policy["PolicyDocument"]
        role_policy = self._iam.get_role_policy(RoleName=self.name, PolicyName=name)
        assert (role_policy["RoleName"], role_policy["PolicyName"]) == (self.name, name)
        return role_policy["PolicyDocument"]

    def names(self, page_size: int = 100) -> list[str]:
        pages: Iterable[Any]
        if self._kind == "user":
            pages = self._iam.get_paginator("list_user_policies").paginate(
                UserName=self.name, PaginationConfig={"PageSize": page_size}
            )
        else:
            pages = self._iam.get_paginator("list_role_policies").paginate(
                RoleName=self.name, PaginationConfig={"PageSize": page_size}
            )
        return [name for page in pages for name in page["PolicyNames"]]

    def delete(self, name: str) -> None:
        if self._kind == "user":
            self._iam.delete_user_policy(UserName=self.name, PolicyName=name)
        else:
            self._iam.delete_role_policy(RoleName=self.name, PolicyName=name)


@pytest.fixture(params=["user", "role"])
def owner(iam: IAMClient, request: pytest.FixtureRequest) -> Owner:
    return Owner(iam, request.param)


# Storing them


def test_policy_comes_back_as_it_was_sent(owner: Owner) -> None:
    # These characters must survive form encoding, XML and the URL encoding of the response.
    statement = {
        **STATEMENT,
        "Sid": "Read1",
        "Resource": "arn:aws:s3:::photos/a b+c%20&<caf\u00e9>",
    }

    owner.put("read", policy(statement))

    assert owner.get("read") == json.loads(policy(statement))
    assert owner.names() == ["read"]


def test_policy_with_the_same_name_is_replaced(owner: Owner) -> None:
    owner.put("policy", policy(STATEMENT))
    replacement = policy({**STATEMENT, "Effect": "Deny"})

    owner.put("policy", replacement)

    assert owner.get("policy") == json.loads(replacement)
    assert owner.names() == ["policy"]


def test_list_policies_in_pages(owner: Owner) -> None:
    for name in ("one", "two", "three"):
        owner.put(name, policy(STATEMENT))

    assert sorted(owner.names(page_size=2)) == ["one", "three", "two"]


def test_deleted_policy_is_gone(owner: Owner) -> None:
    owner.put("one", policy(STATEMENT))
    owner.put("two", policy(STATEMENT))

    owner.delete("one")

    assert owner.names() == ["two"]
    with pytest.raises(ClientError) as get:
        owner.get("one")
    with pytest.raises(ClientError) as delete:
        owner.delete("one")
    assert_error(get.value, "NoSuchEntity", 404)
    assert_error(delete.value, "NoSuchEntity", 404)


def test_missing_owner_is_not_found(owner: Owner) -> None:
    owner.name = "nobody"

    with pytest.raises(ClientError) as put:
        owner.put("policy", policy(STATEMENT))
    with pytest.raises(ClientError) as names:
        owner.names()

    assert_error(put.value, "NoSuchEntity", 404)
    assert_error(names.value, "NoSuchEntity", 404)


# What a document may say


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(json.dumps({"Version": "2012-10-17", "Statement": STATEMENT}), id="no-list"),
        # AWS takes this to mean 2008-10-17.
        pytest.param(json.dumps({"Statement": [STATEMENT]}), id="no-Version"),
        pytest.param(
            json.dumps({"Version": "2008-10-17", "Statement": [STATEMENT]}), id="old-Version"
        ),
        pytest.param(
            policy(
                {**STATEMENT, "Action": ["s3:Get*", "iam:*"], "Resource": ["*", "arn:aws:s3:::b"]}
            ),
            id="lists",
        ),
    ],
)
def test_valid_document_is_accepted(owner: Owner, document: str) -> None:
    owner.put("policy", document)

    assert owner.get("policy") == json.loads(document)


@pytest.mark.parametrize(
    "document",
    [
        # Elements that AWS has and this server doesn't.
        pytest.param(
            policy({**STATEMENT, "Condition": {"Bool": {"aws:SecureTransport": "true"}}}),
            id="Condition",
        ),
        pytest.param(policy({**STATEMENT, "Condition": {}}), id="empty-Condition"),
        pytest.param(policy({**without("Action"), "NotAction": "s3:GetObject"}), id="NotAction"),
        pytest.param(policy({**without("Resource"), "NotResource": "*"}), id="NotResource"),
        pytest.param(
            policy({**STATEMENT, "Resource": "arn:aws:s3:::home/${aws:username}/*"}), id="variable"
        ),
        # Elements that AWS doesn't allow in a policy on a user or role either.
        pytest.param(policy({**STATEMENT, "Principal": "*"}), id="Principal"),
        pytest.param(policy(STATEMENT, Id="id"), id="Id"),
        pytest.param(policy({**STATEMENT, "Comment": "hello"}), id="unknown-in-statement"),
        pytest.param(policy(STATEMENT, Comment="hello"), id="unknown-in-policy"),
        # Things missing or misspelt.
        pytest.param(policy(without("Effect")), id="no-Effect"),
        pytest.param(policy(without("Action")), id="no-Action"),
        pytest.param(policy(without("Resource")), id="no-Resource"),
        pytest.param(json.dumps({"Version": "2012-10-17"}), id="no-Statement"),
        pytest.param(policy({**STATEMENT, "Effect": "allow"}), id="Effect-in-lower-case"),
        pytest.param(policy(STATEMENT, Version="2012-10-18"), id="unknown-Version"),
        pytest.param(policy({**STATEMENT, "Action": "GetObject"}), id="Action-without-service"),
        pytest.param(policy({**STATEMENT, "Action": 1}), id="Action-not-a-string"),
        pytest.param(policy({**STATEMENT, "Resource": "photos/*"}), id="Resource-not-an-ARN"),
        pytest.param(
            policy({**STATEMENT, "Resource": "arn:aws:s*:::photos/*"}), id="wildcard-in-service"
        ),
        pytest.param(policy({**STATEMENT, "Sid": "not allowed"}), id="Sid-with-space"),
        pytest.param(
            policy({**STATEMENT, "Sid": "Same"}, {**STATEMENT, "Sid": "Same"}), id="same-Sid-twice"
        ),
        # Most JSON parsers would keep only the last one.
        pytest.param(
            '{"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Effect": "Allow",'
            ' "Action": "*", "Resource": "*"}]}',
            id="same-key-twice",
        ),
        pytest.param("not JSON", id="not-JSON"),
        pytest.param("[]", id="not-an-object"),
    ],
)
def test_document_that_cannot_be_followed_is_refused(owner: Owner, document: str) -> None:
    owner.put("policy", policy(STATEMENT))

    with pytest.raises(ClientError) as caught:
        owner.put("policy", document)

    assert_error(caught.value, "MalformedPolicyDocument", 400)
    # The old one is still in force.
    assert owner.get("policy") == json.loads(policy(STATEMENT))


def test_name_with_a_slash_is_refused(owner: Owner) -> None:
    with pytest.raises(ClientError) as caught:
        owner.put("a/b", policy(STATEMENT))

    assert_error(caught.value, "ValidationError", 400)


# Size. A user's policies may have 2,048 characters between them, not counting white space.


def test_users_policies_have_a_total_size_limit(iam: IAMClient, user: User) -> None:
    empty = policy({**STATEMENT, "Resource": "arn:aws:s3:::"})
    padding = 1100 - len("".join(empty.split()))
    document = policy({**STATEMENT, "Resource": f"arn:aws:s3:::{'x' * padding}"})
    iam.put_user_policy(UserName=user.name, PolicyName="one", PolicyDocument=document)

    with pytest.raises(ClientError) as caught:
        iam.put_user_policy(UserName=user.name, PolicyName="two", PolicyDocument=document)

    assert_error(caught.value, "LimitExceeded", 409)
    assert iam.list_user_policies(UserName=user.name)["PolicyNames"] == ["one"]
    # Replacing a policy frees what it used.
    iam.put_user_policy(UserName=user.name, PolicyName="one", PolicyDocument=document)


def test_white_space_does_not_count_towards_the_limit(iam: IAMClient, user: User) -> None:
    document = policy(STATEMENT) + " \n" * 2000

    iam.put_user_policy(UserName=user.name, PolicyName="policy", PolicyDocument=document)

    assert iam.list_user_policies(UserName=user.name)["PolicyNames"] == ["policy"]
