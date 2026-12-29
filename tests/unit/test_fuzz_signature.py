"""Properties of signatures. botocore signs the requests, as an independent reference."""

import hashlib
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote_to_bytes

import pytest
from botocore.auth import S3SigV4Auth, SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from fuzzing import given
from hypothesis import assume, example
from hypothesis import strategies as st

from minicloud.gateway.errors import S3Error
from minicloud.gateway.signature import SignedRequest, authenticate, is_known, signed_service
from minicloud.identity import AccessKey, Identity

KEY = AccessKey("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
REGION = "home-1"

# What a request without a valid signature may get.
REFUSALS = {
    "AccessDenied",
    "AuthorizationHeaderMalformed",
    "InvalidAccessKeyId",
    "InvalidRequest",
    "InvalidToken",
    "RequestTimeTooSkewed",
    "SignatureDoesNotMatch",
}

some_text = st.text(max_size=8)
# A server never passes on control characters, or spaces around a value.
header_values = st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=12).map(
    str.strip
)
headers = st.dictionaries(
    st.sampled_from(["range", "content-type", "x-amz-acl", "x-amz-meta-a", "x-amz-target"]),
    header_values,
)


@dataclass(frozen=True)
class Parts:
    """What a client signs, before anything is encoded."""

    method: str
    path: str
    query: Sequence[tuple[str, str]]
    headers: dict[str, str]
    body: bytes
    service: str


def normalised(path: str) -> bool:
    """Clients resolve these before they sign, except for S3."""
    return not {"", ".", ".."} & set(path.split("/")[1:-1]) and path[1:] not in (".", "..")


requests = st.builds(
    Parts,
    st.sampled_from(["GET", "PUT", "POST", "DELETE", "HEAD"]),
    some_text.map(lambda path: f"/{path}"),
    st.lists(st.tuples(some_text.filter(bool), some_text), max_size=4),
    headers,
    st.binary(max_size=8),
    st.sampled_from(["s3", "iam", "lambda"]),
).filter(
    lambda parts: (
        parts.service == "s3" or (normalised(parts.path) and not parts.path.endswith(("/.", "/..")))
    )
)


def encode(parts: Parts) -> tuple[str, str]:
    query = "&".join(
        f"{quote(name, safe='')}={quote(value, safe='')}" for name, value in parts.query
    )
    return quote(parts.path, safe="/"), query


def sign(parts: Parts) -> SignedRequest:
    path, query = encode(parts)
    request = AWSRequest(parts.method, f"http://localhost{path}?{query}", data=parts.body)
    request.headers["Host"] = "localhost"
    for name, value in parts.headers.items():
        request.headers[name] = value
    request.context["payload_signing_enabled"] = True
    signer = S3SigV4Auth if parts.service == "s3" else SigV4Auth
    signer(Credentials(KEY.id, KEY.secret), parts.service, REGION).add_auth(request)
    return SignedRequest(
        parts.method,
        path.encode(),
        query.encode(),
        [(name.lower().encode(), value.encode()) for name, value in request.headers.items()],
    )


def signed_at(request: SignedRequest) -> datetime:
    date = request.header("x-amz-date")
    assert date
    return datetime.strptime(date, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def check(identity: Identity, request: SignedRequest, body: bytes) -> AccessKey:
    is_s3 = signed_service(request) == "s3"
    return authenticate(
        request,
        identity,
        REGION,
        signed_at(request),
        body_sha256=None if is_s3 else hashlib.sha256(body).hexdigest(),
    )


@pytest.fixture(scope="module")
def identity(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Identity]:
    directory: Path = tmp_path_factory.mktemp("identity")
    with closing(Identity(KEY, directory)) as identity:
        yield identity


@given(requests)
def test_what_botocore_signs_is_accepted(identity: Identity, parts: Parts) -> None:
    request = sign(parts)
    assert signed_service(request) == parts.service
    assert is_known(request, identity)
    assert check(identity, request, parts.body) == KEY


@given(requests, st.data())
def test_other_ways_to_write_a_request_are_accepted(
    identity: Identity, parts: Parts, data: st.DataObject
) -> None:
    """Clients and proxies may encode more or less than necessary, and change the order."""
    request = sign(parts)

    def rewrite(encoded: bytes, keep: bytes) -> bytes:
        written = b""
        for byte in unquote_to_bytes(encoded):
            character = bytes([byte])
            plain = 32 < byte < 127 and character not in keep
            ways = [b"%%%02X" % byte, b"%%%02x" % byte, *([character] if plain else [])]
            written += data.draw(st.sampled_from(ways))
        return written

    path = b"/".join(rewrite(part, b"%/?#") for part in request.raw_path.split(b"/"))
    query = [
        b"=".join(rewrite(part, b"%&=#+") for part in parameter.split(b"="))
        for parameter in request.query_string.split(b"&")
        if parameter
    ]
    rewritten = replace(
        request,
        raw_path=path,
        query_string=b"&".join(data.draw(st.permutations(query))),
        headers=data.draw(st.permutations(request.headers)),
    )
    assert check(identity, rewritten, parts.body) == KEY


@given(requests, requests)
def test_signature_of_another_request_is_refused(
    identity: Identity, signed: Parts, sent: Parts
) -> None:
    def meaning(parts: Parts) -> object:
        path, query = encode(parts)
        # Others needn't be signed, and one that is missing counts as empty.
        needed = signed.headers.keys() | {each for each in parts.headers if each[:6] == "x-amz-"}
        spaced = {name: " ".join(parts.headers.get(name, "").split()) for name in needed}
        return parts.method, path, sorted(query.split("&")), spaced, parts.body

    # Only the Authorization header names the service.
    sent = replace(sent, service=signed.service)
    assume(meaning(signed) != meaning(sent))
    authorization = sign(signed).header("authorization")
    assert authorization
    request = sign(sent)
    forged = [
        (name, authorization.encode() if name == b"authorization" else value)
        for name, value in request.headers
    ]
    with pytest.raises(S3Error) as caught:
        check(identity, replace(request, headers=forged), sent.body)
    assert caught.value.code in REFUSALS


@given(requests, st.sampled_from(["x-amz-acl", "x-amz-new", "x-amz-security-token"]), header_values)
def test_added_header_is_refused(identity: Identity, parts: Parts, name: str, value: str) -> None:
    request = sign(parts)
    added = [*request.headers, (name.encode(), value.encode())]
    # An empty value after another changes it too, because repeated headers are joined.
    with pytest.raises(S3Error) as caught:
        check(identity, replace(request, headers=added), parts.body)
    assert caught.value.code in REFUSALS


@given(requests, st.integers(-3000, 3000))
@example(Parts("GET", "/", [], {}, b"", "s3"), 900)
@example(Parts("GET", "/", [], {}, b"", "s3"), -901)
def test_clock_may_differ_by_15_minutes(identity: Identity, parts: Parts, seconds: int) -> None:
    request = sign(parts)
    now = signed_at(request) + timedelta(seconds=seconds)
    sha256 = hashlib.sha256(parts.body).hexdigest()
    if abs(seconds) <= 15 * 60:
        assert authenticate(request, identity, REGION, now, body_sha256=sha256) == KEY
    else:
        with pytest.raises(S3Error) as caught:
            authenticate(request, identity, REGION, now, body_sha256=sha256)
        assert caught.value.code == "RequestTimeTooSkewed"


# Nearly valid headers, and any others.
latin_1 = st.text(st.characters(max_codepoint=255))
scopes = st.lists(
    st.sampled_from([KEY.id, "20130524", REGION, "s3", "aws4_request", "", "/", "\u00e9"]),
    max_size=7,
).map("/".join)
fields = st.lists(
    st.one_of(
        st.builds("Credential={}".format, scopes | latin_1),
        st.builds("SignedHeaders={}".format, st.sampled_from(["host", "host;x-amz-date", ";", ""])),
        st.builds("Signature={}".format, st.sampled_from(["0" * 64, "0" * 63, "\u00b2" * 64, ""])),
        latin_1,
    ),
    max_size=5,
).map(",".join)


@given(
    st.builds("AWS4-HMAC-SHA256 {}".format, fields) | latin_1, st.sampled_from(["", "x"]) | latin_1
)
def test_any_other_authorization_is_refused(
    identity: Identity, authorization: str, date: str
) -> None:
    request = SignedRequest(
        "GET",
        b"/",
        b"",
        [
            (b"host", b"localhost"),
            (b"authorization", authorization.encode("latin-1")),
            (b"x-amz-date", (date or "20130524T000000Z").encode("latin-1")),
        ],
    )
    with pytest.raises(S3Error) as caught:
        authenticate(request, identity, REGION, datetime(2013, 5, 24, tzinfo=UTC))
    assert caught.value.code in REFUSALS
