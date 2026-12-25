"""Signature Version 4, checked against AWS's own worked examples.

https://docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html
"""

from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from minicloud.gateway.errors import S3Error
from minicloud.gateway.signature import SignedRequest, authenticate, signed_service
from minicloud.identity import AccessKey, Identity

KEY = AccessKey("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
NOW = datetime(2013, 5, 24, tzinfo=UTC)


def signed(
    method: str, path: str, query: str, headers: dict[str, str], signature: str, region: str
) -> SignedRequest:
    headers = {"host": "examplebucket.s3.amazonaws.com", "x-amz-date": "20130524T000000Z"} | headers
    authorization = (
        f"AWS4-HMAC-SHA256 Credential={KEY.id}/20130524/{region}/s3/aws4_request,"
        f"SignedHeaders={';'.join(sorted(headers))},Signature={signature}"
    )
    all_headers = headers | {"authorization": authorization}
    return SignedRequest(
        method,
        path.encode(),
        query.encode(),
        [(name.encode(), value.encode()) for name, value in all_headers.items()],
    )


GET_OBJECT = signed(
    "GET",
    "/test.txt",
    "",
    {"range": "bytes=0-9", "x-amz-content-sha256": EMPTY_SHA256},
    "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
    "us-east-1",
)
PUT_OBJECT = signed(
    "PUT",
    "/test%24file.text",
    "",
    {
        "date": "Fri, 24 May 2013 00:00:00 GMT",
        "x-amz-storage-class": "REDUCED_REDUNDANCY",
        "x-amz-content-sha256": "44ce7dd67c959e0d3524ffac1771dfbba87d2b6b4b4e99e42034a8b803f8b072",
    },
    "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd",
    "us-east-1",
)
LIST_OBJECTS = signed(
    "GET",
    "/",
    # Deliberately out of order. The signature covers the sorted parameters.
    "prefix=J&max-keys=2",
    {"x-amz-content-sha256": EMPTY_SHA256},
    "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
    "us-east-1",
)
EMPTY_PARAMETER = signed(
    "GET",
    "/",
    "lifecycle",
    {"x-amz-content-sha256": EMPTY_SHA256},
    "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543",
    "us-east-1",
)


def check(request: SignedRequest, *, region: str = "us-east-1", now: datetime = NOW) -> AccessKey:
    with TemporaryDirectory() as directory:
        identity = Identity(KEY, Path(directory))
        try:
            return authenticate(request, identity, region, now)
        finally:
            identity.close()


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(GET_OBJECT, id="GET-object"),
        pytest.param(PUT_OBJECT, id="PUT-object"),
        pytest.param(LIST_OBJECTS, id="GET-with-query"),
        pytest.param(EMPTY_PARAMETER, id="GET-with-valueless-parameter"),
    ],
)
def test_aws_examples_are_accepted(request_: SignedRequest) -> None:
    assert check(request_) == KEY
    assert signed_service(request_) == "s3"


def with_headers(request: SignedRequest, **changes: str) -> SignedRequest:
    headers = dict(request.headers) | {
        name.replace("_", "-").encode(): value.encode() for name, value in changes.items()
    }
    return SignedRequest(
        request.method, request.raw_path, request.query_string, list(headers.items())
    )


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        pytest.param(
            SignedRequest("GET", b"/", b"", [(b"host", b"localhost")]), "AccessDenied", id="absent"
        ),
        pytest.param(
            with_headers(GET_OBJECT, authorization="AWS key:signature"),
            "InvalidRequest",
            id="version-2",
        ),
        pytest.param(
            with_headers(GET_OBJECT, authorization="AWS4-HMAC-SHA256 nonsense"),
            "AuthorizationHeaderMalformed",
            id="malformed",
        ),
        pytest.param(
            with_headers(GET_OBJECT, range="bytes=0-99"), "SignatureDoesNotMatch", id="changed"
        ),
        pytest.param(
            with_headers(GET_OBJECT, x_amz_meta_added="value"), "AccessDenied", id="unsigned-x-amz"
        ),
        pytest.param(with_headers(GET_OBJECT, x_amz_date="yesterday"), "AccessDenied", id="date"),
    ],
)
def test_bad_authorization_is_refused(request_: SignedRequest, code: str) -> None:
    with pytest.raises(S3Error) as caught:
        check(request_)

    assert caught.value.code == code
