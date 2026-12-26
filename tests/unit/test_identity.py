"""The identity component on its own, for cases that are hard to reach through HTTP."""

import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from minicloud.identity import (
    AccessKey,
    EntityExists,
    EntityNotFound,
    Identity,
    InvalidInput,
    Kind,
    LimitExceeded,
    MalformedPolicy,
    Service,
)

ADMIN = AccessKey("admin", "secret")


@pytest.fixture
def identity(tmp_path: Path) -> Iterator[Identity]:
    identity = Identity(ADMIN, tmp_path)
    identity.create_user("alice")
    yield identity
    identity.close()


def policy(resource: str, *, action: str = "s3:GetObject", version: str = "2012-10-17") -> str:
    statement = {"Effect": "Allow", "Action": action, "Resource": resource}
    return json.dumps({"Version": version, "Statement": [statement]})


def may_read(identity: Identity, document: str, resource: str) -> bool:
    identity.put_policy(Kind.USER, "alice", "policy", document)
    key, _ = identity.create_access_key("alice")
    try:
        return identity.is_allowed(key, "s3:GetObject", resource)
    finally:
        identity.delete_access_key("alice", key.id)


@pytest.mark.parametrize(
    ("pattern", "resource", "expected"),
    [
        # Keys may contain characters that are wildcards in a policy.
        ("arn:aws:s3:::b/a*c", "arn:aws:s3:::b/a*x", False),
        ("arn:aws:s3:::b/a*c", "arn:aws:s3:::b/**a*c*c", False),
        ("arn:aws:s3:::b/*c", "arn:aws:s3:::b/**a*c*c", True),
        ("arn:aws:s3:::b/abc", "arn:aws:s3:::b/a*c", False),
        ("arn:aws:s3:::b/*ab", "arn:aws:s3:::b/aab", True),
        ("arn:aws:s3:::b/**", "arn:aws:s3:::b/", True),
        ("arn:aws:s3:::b/?", "arn:aws:s3:::b/", False),
        ("arn:aws:s3:::b/a\n", "arn:aws:s3:::b/a", False),
        ("arn:aws:s3:::b/*", "arn:aws:s3:::b/line\nbreak", True),
        # Otherwise a key could be chosen so that it looks like one in another bucket.
        ("arn:aws:s3:*:*:b/*", "arn:aws:s3:::other/x:b/y", False),
    ],
)
def test_wildcards(identity: Identity, pattern: str, resource: str, expected: bool) -> None:
    assert may_read(identity, policy(pattern), resource) is expected


def test_variable_is_ordinary_text_in_the_old_version(identity: Identity) -> None:
    document = policy("arn:aws:s3:::b/${aws:username}", version="2008-10-17")

    assert may_read(identity, document, "arn:aws:s3:::b/${aws:username}")
    assert not may_read(identity, document, "arn:aws:s3:::b/alice")


def test_many_wildcards_do_not_take_for_ever(identity: Identity) -> None:
    document = policy("arn:aws:s3:::" + "*a" * 900 + "b")
    started = time.monotonic()

    assert not may_read(identity, document, "arn:aws:s3:::" + "a" * 1024)

    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    "document",
    [
        "[" * 100_000,
        '{"Version": "2012-10-17", "Statement": ' + "9" * 10_000 + "}",
        '{"Version": ["2012-10-17"], "Statement": []}',
        '{"Version": "2012-10-17", "Statement": []}',
        policy("arn:aws"),
        policy("arn:aws:s3:::b", action="*:GetObject"),
        '{"Statement": {"Effect": "Allow", "Action": [], "Resource": "*"}}',
        '{"Statement": {"Effect": ["Allow"], "Action": "*", "Resource": "*"}}',
        '{"Statement": {"Effect": "Allow", "Action": "*", "Resource": null}}',
    ],
    ids=lambda document: document[:60],
)
def test_strange_policy_is_malformed(identity: Identity, document: str) -> None:
    with pytest.raises(MalformedPolicy):
        identity.put_policy(Kind.USER, "alice", "policy", document)


@pytest.mark.parametrize("document", ["", "\0", "\u0100", " " * 131_073])
def test_document_outside_the_limits_is_refused(identity: Identity, document: str) -> None:
    with pytest.raises(InvalidInput):
        identity.put_policy(Kind.USER, "alice", "policy", document)


def test_roles_have_their_own_limits(identity: Identity) -> None:
    trust = {
        "Effect": "Allow",
        "Principal": {"Service": ["lambda.amazonaws.com"]},
        "Action": ["sts:AssumeRole"],
    }
    identity.create_role("role", json.dumps({"Statement": trust}))
    identity.put_policy(Kind.ROLE, "role", "policy", policy("arn:aws:s3:::" + "x" * 10_000))

    with pytest.raises(LimitExceeded):
        identity.put_policy(Kind.ROLE, "role", "other", policy("arn:aws:s3:::" + "x" * 200))
    with pytest.raises(LimitExceeded):
        identity.create_role("big", json.dumps({"Statement": [trust] * 30}))


def test_deny_cannot_be_avoided_by_changing_the_case_of_a_name(identity: Identity) -> None:
    """A policy that denies user/alice doesn't match user/ALICE, so that must find no one."""
    with pytest.raises(EntityNotFound):
        identity.get_entity(Kind.USER, "ALICE")
    with pytest.raises(EntityNotFound):
        identity.create_access_key("ALICE")


def test_only_the_admin_key_itself_is_the_admin(identity: Identity) -> None:
    assert identity.is_allowed(ADMIN, "s3:GetObject", "arn:aws:s3:::b/key")
    assert not identity.is_allowed(AccessKey("admin", "other"), "s3:GetObject", "arn:aws:s3:::b/k")


def test_key_deleted_after_it_was_checked_allows_nothing(identity: Identity) -> None:
    identity.put_policy(Kind.USER, "alice", "policy", policy("*", action="*"))
    key, _ = identity.create_access_key("alice")
    found = identity.find_access_key(key.id)
    assert found == key
    assert identity.is_allowed(found, "s3:GetObject", "arn:aws:s3:::b/key")

    identity.delete_access_key("alice", key.id)

    assert identity.find_access_key(key.id) is None
    assert not identity.is_allowed(found, "s3:GetObject", "arn:aws:s3:::b/key")


def test_simultaneous_requests_cannot_exceed_the_limits(identity: Identity) -> None:
    def attempt(number: int) -> int:
        succeeded = 0
        try:
            identity.create_user("bob" if number % 2 else "BOB")
            succeeded += 1
        except EntityExists:
            pass
        try:
            identity.create_access_key("alice")
            succeeded += 10
        except LimitExceeded:
            pass
        return succeeded

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(attempt, range(16))) == 1 + 20


def test_principal_ids(identity: Identity) -> None:
    trust = """{"Version": "2012-10-17", "Statement": {"Effect": "Allow",
        "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}}"""
    role = identity.create_role("role", trust)
    user = identity.get_entity(Kind.USER, "alice")
    key, _ = identity.create_access_key("alice")

    assert identity.principal_id(ADMIN) == "000000000000"
    assert identity.principal_id(key) == user.id
    assert identity.principal_id(identity.start_session("role")) == role.id
    identity.delete_access_key("alice", key.id)
    assert identity.principal_id(key) == ""


def test_role_can_be_used_only_by_the_services_it_trusts(identity: Identity) -> None:
    trust = {
        "Effect": "Allow",
        "Principal": {"Service": "scheduler.amazonaws.com"},
        "Action": "sts:AssumeRole",
    }
    identity.create_role("role", json.dumps({"Statement": trust}))
    arn = "arn:aws:s3:::bucket/key"
    identity.put_policy(Kind.ROLE, "role", "policy", policy(arn))

    assert identity.role_allows("role", Service.SCHEDULER, "s3:GetObject", arn)
    assert not identity.role_allows("role", Service.SCHEDULER, "s3:GetObject", f"{arn}2")
    assert not identity.role_allows("role", Service.LAMBDA, "s3:GetObject", arn)
    assert not identity.role_allows("missing", Service.SCHEDULER, "s3:GetObject", arn)
    with pytest.raises(EntityNotFound):
        identity.start_session("role")
