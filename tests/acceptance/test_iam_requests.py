"""IAM requests in general: signatures, unsupported requests, and what survives a restart.

boto3 signs a SHA-256 of an IAM request's body, but unlike for S3 doesn't send it in a header.

Reference:
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv-troubleshooting.html
- https://docs.aws.amazon.com/IAM/latest/APIReference/CommonErrors.html
- https://docs.aws.amazon.com/cli/latest/userguide/cli-chap-troubleshooting.html
  (InvalidClientTokenId)
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore import UNSIGNED
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSPreparedRequest, AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.exceptions import ClientError
from mypy_boto3_iam import IAMClient

if TYPE_CHECKING:
    from conftest import Installation, Server

MILESTONE_2_VERSION = 2
NEWER_VERSION = 1_000_000
ALLOW_ALL = {"Effect": "Allow", "Action": "*", "Resource": "*"}
POLICY = json.dumps({"Version": "2012-10-17", "Statement": [ALLOW_ALL]})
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


# Signatures


def test_wrong_secret_is_refused(server: Server) -> None:
    with pytest.raises(ClientError) as caught:
        server.iam(secret_access_key="wrong-secret").list_users()

    assert_error(caught.value, "SignatureDoesNotMatch", 403)


def test_unknown_access_key_is_refused(server: Server) -> None:
    with pytest.raises(ClientError) as caught:
        server.iam(access_key_id="AKIAUNKNOWN000000000").list_users()

    assert_error(caught.value, "InvalidClientTokenId", 403)


def test_unsigned_request_is_refused(server: Server) -> None:
    anonymous = boto3.client(
        "iam",
        endpoint_url=server.endpoint_url,
        region_name="home-1",
        config=Config(signature_version=UNSIGNED),
    )

    with pytest.raises(ClientError) as caught:
        anonymous.list_users()

    assert_error(caught.value, "MissingAuthenticationToken", 403)


@pytest.mark.parametrize("minutes", [-14, 14])
def test_clock_within_15_minutes_is_accepted(server: Server, minutes: int) -> None:
    client = client_with_clock_offset(server, timedelta(minutes=minutes))

    assert client.list_users()["ResponseMetadata"]["HTTPStatusCode"] == 200


@pytest.mark.parametrize("minutes", [-16, 16])
def test_clock_more_than_15_minutes_out_is_refused(server: Server, minutes: int) -> None:
    """See "Decisions made" in SPEC.md for the choice of error."""
    client = client_with_clock_offset(server, timedelta(minutes=minutes))

    with pytest.raises(ClientError) as caught:
        client.list_users()

    assert_error(caught.value, "SignatureDoesNotMatch", 403)


def client_with_clock_offset(server: Server, offset: timedelta) -> IAMClient:
    """A client with the right credentials whose clock is wrong by `offset`."""
    client = server.iam()
    signer = SigV4Auth(
        Credentials(server.access_key_id, server.secret_access_key), "iam", client.meta.region_name
    )

    def sign_again(request: AWSRequest, **_: Any) -> None:
        timestamp = (datetime.now(UTC) + offset).strftime("%Y%m%dT%H%M%SZ")
        request.context["timestamp"] = timestamp
        del request.headers["Authorization"]
        del request.headers["X-Amz-Date"]
        request.headers["X-Amz-Date"] = timestamp
        signature = signer.signature(
            signer.string_to_sign(request, signer.canonical_request(request)), request
        )
        signed_headers = signer.signed_headers(signer.headers_to_sign(request))
        request.headers["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={signer.scope(request)}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

    # boto3 signs on this event too, and handlers run in the order they were registered.
    client.meta.events.register("request-created.iam", sign_again)
    return client


def test_body_changed_after_signing_is_refused(server: Server, iam: IAMClient) -> None:
    name = uuid.uuid4().hex

    def change_body(request: AWSPreparedRequest, **_: Any) -> None:
        assert isinstance(request.body, str)
        body = request.body.replace("harmless", name)
        assert body != request.body
        request.body = body
        request.headers["Content-Length"] = str(len(body))

    tampered = server.iam()
    tampered.meta.events.register("before-send.iam.CreateUser", change_body)

    with pytest.raises(ClientError) as caught:
        tampered.create_user(UserName="harmless")

    assert_error(caught.value, "SignatureDoesNotMatch", 403)
    with pytest.raises(ClientError) as get:
        iam.get_user(UserName=name)
    assert_error(get.value, "NoSuchEntity", 404)


def test_request_signed_for_another_region_is_refused(server: Server) -> None:
    with pytest.raises(ClientError) as caught:
        server.iam(region="us-east-1").list_users()

    assert_error(caught.value, "SignatureDoesNotMatch", 403)
    assert "home-1" in caught.value.response["Error"]["Message"]


# Requests outside the current scope


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(lambda iam, _: iam.create_group(GroupName="group"), id="CreateGroup"),
        pytest.param(
            lambda iam, _: iam.create_policy(PolicyName="policy", PolicyDocument=POLICY),
            id="CreatePolicy",
        ),
        pytest.param(
            lambda iam, name: iam.attach_user_policy(
                UserName=name, PolicyArn="arn:aws:iam::aws:policy/ReadOnlyAccess"
            ),
            id="AttachUserPolicy",
        ),
        # Ignoring this would leave a key working that someone meant to switch off.
        pytest.param(
            lambda iam, name: iam.update_access_key(
                UserName=name, AccessKeyId="AKIADOESNOTEXIST0000", Status="Inactive"
            ),
            id="UpdateAccessKey",
        ),
        # Supported operations, with parameters that aren't.
        pytest.param(
            lambda iam, name: iam.create_user(UserName=f"{name}-new", Path="/team/"),
            id="CreateUser-Path",
        ),
        pytest.param(
            lambda iam, name: iam.create_user(
                UserName=f"{name}-new", Tags=[{"Key": "team", "Value": "red"}]
            ),
            id="CreateUser-Tags",
        ),
        pytest.param(
            lambda iam, name: iam.create_user(
                UserName=f"{name}-new",
                PermissionsBoundary="arn:aws:iam::aws:policy/ReadOnlyAccess",
            ),
            id="CreateUser-PermissionsBoundary",
        ),
        pytest.param(
            lambda iam, name: iam.create_role(
                RoleName=f"{name}-new",
                AssumeRolePolicyDocument=TRUST_POLICY,
                MaxSessionDuration=7200,
            ),
            id="CreateRole-MaxSessionDuration",
        ),
        pytest.param(
            lambda iam, name: iam.create_role(
                RoleName=f"{name}-new",
                AssumeRolePolicyDocument=TRUST_POLICY,
                Description="Makes thumbnails",
            ),
            id="CreateRole-Description",
        ),
        pytest.param(lambda iam, _: iam.list_users(PathPrefix="/team/"), id="ListUsers-PathPrefix"),
    ],
)
def test_unsupported_request_is_refused(
    iam: IAMClient, request_: Callable[[IAMClient, str], object]
) -> None:
    name = uuid.uuid4().hex
    iam.create_user(UserName=name)

    with pytest.raises(ClientError) as caught:
        request_(iam, name)

    assert_error(caught.value, "NotImplemented", 501)
    with pytest.raises(ClientError) as get:
        iam.get_user(UserName=f"{name}-new")
    assert_error(get.value, "NoSuchEntity", 404)


# Durability and upgrades


def test_everything_survives_the_server_being_killed(installation: Installation) -> None:
    with installation.run() as server:
        user = server.create_user("alice")
        user.set_policy(ALLOW_ALL)
        deleted = server.create_user("bob")
        server.iam().delete_access_key(UserName="bob", AccessKeyId=deleted.access_key_id)
        server.iam().create_role(RoleName="role", AssumeRolePolicyDocument=TRUST_POLICY)
        server.iam().put_role_policy(RoleName="role", PolicyName="p", PolicyDocument=POLICY)
        role = server.iam().get_role(RoleName="role")["Role"]
        server.kill()

    with installation.run() as server:
        keys = {"access_key_id": user.access_key_id, "secret_access_key": user.secret_access_key}
        server.client(**keys).create_bucket(Bucket="bucket")
        assert server.iam(**keys).get_user()["User"]["UserName"] == "alice"
        assert server.iam().get_role(RoleName="role")["Role"] == role
        got = server.iam().get_role_policy(RoleName="role", PolicyName="p")
        assert got["PolicyDocument"] == json.loads(POLICY)
        with pytest.raises(ClientError) as caught:
            server.client(
                access_key_id=deleted.access_key_id, secret_access_key=deleted.secret_access_key
            ).list_buckets()
        assert_error(caught.value, "InvalidAccessKeyId", 403)


def test_server_from_milestone_2_refuses_the_data(installation: Installation) -> None:
    """It knows nothing about users, so it would run as if there were none.

    It looks only at the version of the storage database, and refuses any above its own.
    """
    with installation.run():
        pass

    database = installation.data_dir / "storage" / "metadata.sqlite3"
    with closing(sqlite3.connect(database)) as connection:
        [version] = connection.execute("PRAGMA user_version").fetchone()
    assert version > MILESTONE_2_VERSION


def test_identities_from_a_newer_server_are_refused_and_unchanged(
    installation: Installation,
) -> None:
    with installation.run() as server:
        server.create_user("alice")
    database = installation.data_dir / "identity" / "metadata.sqlite3"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(f"PRAGMA user_version = {NEWER_VERSION:d}")
    before = database.read_bytes()

    with (
        pytest.raises(pytest.fail.Exception, match="exited with status 1") as caught,
        installation.run(),
    ):
        pass

    assert "newer" in str(caught.value)
    assert "Traceback" not in str(caught.value)
    assert database.read_bytes() == before
