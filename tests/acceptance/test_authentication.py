"""Signature Version 4 checks: who may make requests, and what a signature protects.

Reference:
- https://docs.aws.amazon.com/AmazonS3/latest/API/sigv4-auth-using-authorization-header.html
- https://docs.aws.amazon.com/AmazonS3/latest/API/API_Error.html (error codes and statuses)

Some tests use boto3's event hooks to send requests that boto3 would not normally send. There the
client is playing the part of a broken or hostile one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore import UNSIGNED
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSPreparedRequest, AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

if TYPE_CHECKING:
    from conftest import Installation, Server


def assert_error(error: ClientError, code: str, status: int) -> None:
    assert error.response["Error"]["Code"] == code
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status


def client_with_clock_offset(server: Server, offset: timedelta) -> S3Client:
    """A client with the right credentials whose clock is wrong by `offset`."""
    client = server.client()
    signer = S3SigV4Auth(
        Credentials(server.access_key_id, server.secret_access_key), "s3", client.meta.region_name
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
    client.meta.events.register("request-created.s3", sign_again)
    return client


# Credentials


def test_wrong_secret_is_refused(server: Server, s3: S3Client, bucket: str) -> None:
    s3.put_object(Bucket=bucket, Key="key", Body=b"original")
    impostor = server.client(secret_access_key="wrong-secret")

    with pytest.raises(ClientError) as put:
        impostor.put_object(Bucket=bucket, Key="key", Body=b"replaced")
    with pytest.raises(ClientError) as get:
        impostor.get_object(Bucket=bucket, Key="key")
    with pytest.raises(ClientError) as delete:
        impostor.delete_object(Bucket=bucket, Key="key")
    with pytest.raises(ClientError) as list_buckets:
        impostor.list_buckets()

    for caught in (put, get, delete, list_buckets):
        assert_error(caught.value, "SignatureDoesNotMatch", 403)
    assert s3.get_object(Bucket=bucket, Key="key")["Body"].read() == b"original"


def test_unknown_access_key_is_refused(server: Server) -> None:
    stranger = server.client(access_key_id="AKIAUNKNOWN000000000")

    with pytest.raises(ClientError) as caught:
        stranger.list_buckets()

    assert_error(caught.value, "InvalidAccessKeyId", 403)


def test_unsigned_request_is_refused(server: Server, bucket: str) -> None:
    anonymous = boto3.client(
        "s3",
        endpoint_url=server.endpoint_url,
        region_name="home-1",
        config=Config(signature_version=UNSIGNED),
    )

    with pytest.raises(ClientError) as list_buckets:
        anonymous.list_buckets()
    with pytest.raises(ClientError) as put:
        anonymous.put_object(Bucket=bucket, Key="key", Body=b"body")

    assert_error(list_buckets.value, "AccessDenied", 403)
    assert_error(put.value, "AccessDenied", 403)


def test_refusal_does_not_reveal_whether_a_bucket_exists(
    server: Server, bucket: str, bucket_name: str
) -> None:
    """The signature is checked before anything else, so both answers are the same."""
    impostor = server.client(secret_access_key="wrong-secret")

    for name in (bucket, f"{bucket_name}-missing"):
        with pytest.raises(ClientError) as caught:
            impostor.head_bucket(Bucket=name)
        assert_error(caught.value, "403", 403)


# What the signature covers


def test_header_changed_after_signing_is_refused(server: Server, s3: S3Client, bucket: str) -> None:
    def change_metadata(request: AWSPreparedRequest, **_: Any) -> None:
        del request.headers["x-amz-meta-owner"]
        request.headers["x-amz-meta-owner"] = "mallory"

    tampered = server.client()
    tampered.meta.events.register("before-send.s3.PutObject", change_metadata)

    with pytest.raises(ClientError) as caught:
        tampered.put_object(Bucket=bucket, Key="key", Body=b"body", Metadata={"owner": "alice"})

    assert_error(caught.value, "SignatureDoesNotMatch", 403)
    assert s3.list_objects_v2(Bucket=bucket)["KeyCount"] == 0


def test_key_changed_after_signing_is_refused(server: Server, s3: S3Client, bucket: str) -> None:
    def change_key(request: AWSPreparedRequest, **_: Any) -> None:
        request.url = request.url.replace("/harmless", "/precious")

    s3.put_object(Bucket=bucket, Key="precious", Body=b"body")
    tampered = server.client()
    tampered.meta.events.register("before-send.s3.DeleteObject", change_key)

    with pytest.raises(ClientError) as caught:
        tampered.delete_object(Bucket=bucket, Key="harmless")

    assert_error(caught.value, "SignatureDoesNotMatch", 403)
    assert s3.get_object(Bucket=bucket, Key="precious")["Body"].read() == b"body"


def test_query_changed_after_signing_is_refused(server: Server, bucket: str) -> None:
    def change_prefix(request: AWSPreparedRequest, **_: Any) -> None:
        request.url = request.url.replace("prefix=public", "prefix=secret")

    tampered = server.client()
    tampered.meta.events.register("before-send.s3.ListObjectsV2", change_prefix)

    with pytest.raises(ClientError) as caught:
        tampered.list_objects_v2(Bucket=bucket, Prefix="public")

    assert_error(caught.value, "SignatureDoesNotMatch", 403)


def test_body_changed_after_signing_is_refused(server: Server, s3: S3Client, bucket: str) -> None:
    """The signature covers a SHA-256 of the body, which the server must compare with the body.

    The client sends no CRC32, because that would also catch the change. AWS's error list has no
    code for this, so only the status is checked.
    """

    def change_body(request: AWSPreparedRequest, **_: Any) -> None:
        request.body = b"tampered"

    tampered = boto3.client(
        "s3",
        endpoint_url=server.endpoint_url,
        region_name="home-1",
        aws_access_key_id=server.access_key_id,
        aws_secret_access_key=server.secret_access_key,
        config=Config(request_checksum_calculation="when_required"),
    )
    tampered.meta.events.register("before-send.s3.PutObject", change_body)

    with pytest.raises(ClientError) as caught:
        tampered.put_object(Bucket=bucket, Key="key", Body=b"original")

    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 400
    assert s3.list_objects_v2(Bucket=bucket)["KeyCount"] == 0


# Clocks


@pytest.mark.parametrize("minutes", [-14, 14])
def test_clock_within_15_minutes_is_accepted(server: Server, minutes: int) -> None:
    client = client_with_clock_offset(server, timedelta(minutes=minutes))

    assert client.list_buckets()["ResponseMetadata"]["HTTPStatusCode"] == 200


@pytest.mark.parametrize("minutes", [-16, 16])
def test_clock_more_than_15_minutes_out_is_refused(server: Server, minutes: int) -> None:
    client = client_with_clock_offset(server, timedelta(minutes=minutes))

    with pytest.raises(ClientError) as caught:
        client.list_buckets()

    assert_error(caught.value, "RequestTimeTooSkewed", 403)


# Region


def test_request_signed_for_another_region_is_refused(
    server: Server, s3: S3Client, bucket: str
) -> None:
    """The message must name the right region, but the error must not have AWS's Region element.

    Given that element, boto3 silently signs again for the right region, which would hide the
    mistake. See "Differences from AWS" in SPEC.md.
    """
    misconfigured = server.client(region="us-east-1")

    with pytest.raises(ClientError) as list_buckets:
        misconfigured.list_buckets()
    with pytest.raises(ClientError) as put:
        misconfigured.put_object(Bucket=bucket, Key="key", Body=b"body")

    for caught in (list_buckets, put):
        assert_error(caught.value, "AuthorizationHeaderMalformed", 400)
        assert "home-1" in caught.value.response["Error"]["Message"]
    assert s3.list_objects_v2(Bucket=bucket)["KeyCount"] == 0


def test_region_can_be_configured(installation: Installation) -> None:
    with installation.run(region="shed-2") as server:
        s3 = server.client(region="shed-2")
        s3.create_bucket(Bucket="bucket")

        assert s3.head_bucket(Bucket="bucket")["BucketRegion"] == "shed-2"
        with pytest.raises(ClientError) as caught:
            server.client(region="home-1").list_buckets()

    assert_error(caught.value, "AuthorizationHeaderMalformed", 400)
