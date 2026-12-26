"""Signature Version 4, in the Authorization header.

https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv-create-signed-request.html
"""

import hashlib
import hmac
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, unquote_to_bytes

from minicloud.gateway.errors import S3Error
from minicloud.identity import AccessKey, Identity

_ALGORITHM = "AWS4-HMAC-SHA256"
_MAX_CLOCK_DIFFERENCE = timedelta(minutes=15)


@dataclass(frozen=True)
class SignedRequest:
    """The parts of a request that a signature covers, exactly as they arrived."""

    method: str
    raw_path: bytes
    query_string: bytes
    headers: Sequence[tuple[bytes, bytes]]
    """Names must be lowercase."""

    def header(self, name: str) -> str | None:
        values = self.header_values(name)
        return b",".join(values).decode("latin-1") if values else None

    def header_values(self, name: str) -> list[bytes]:
        return [value for key, value in self.headers if key == name.encode("latin-1")]


@dataclass(frozen=True)
class _Authorization:
    access_key_id: str
    date: str
    region: str
    service: str
    signed_headers: list[str]
    signature: str


def signed_service(request: SignedRequest) -> str:
    """The service that a request says it was signed for. Nothing has been checked yet."""
    return _parse_authorization(request.header("authorization")).service


def is_known(request: SignedRequest, identity: Identity) -> bool:
    """Whether the access key exists. This proves nothing, but needs only the headers."""
    key_id = _parse_authorization(request.header("authorization")).access_key_id
    return identity.find_access_key(key_id) is not None


def authenticate(
    request: SignedRequest,
    identity: Identity,
    region: str,
    now: datetime,
    *,
    body_sha256: str | None = None,
) -> AccessKey:
    """Return the access key that signed the request.

    Every signature covers a SHA-256 of the body. S3's clients send it in a header, which must be
    compared with the body later. For other services, the caller must work it out beforehand.
    """
    authorization = _parse_authorization(request.header("authorization"))
    if authorization.region != region:
        # AWS also names the region in a Region element. boto3 would act on that by silently
        # signing again, so it is left out. See "Differences from AWS" in SPEC.md.
        raise S3Error(
            "AuthorizationHeaderMalformed",
            f"The authorization header is malformed; the region '{authorization.region}' is "
            f"wrong; expecting '{region}'",
        )

    access_key = identity.find_access_key(authorization.access_key_id)
    if access_key is None:
        raise S3Error("InvalidAccessKeyId")

    timestamp = _check_clock(request.header("x-amz-date"), authorization.date, now)
    _check_required_headers_are_signed(request, authorization.signed_headers)
    if body_sha256 is None:
        body_sha256 = request.header("x-amz-content-sha256") or ""
    expected = _signature(request, authorization, timestamp, access_key.secret, body_sha256)
    if not hmac.compare_digest(expected, authorization.signature):
        raise S3Error("SignatureDoesNotMatch")
    # A temporary key has a token, and no other key may come with one.
    token = request.header("x-amz-security-token") or ""
    if not hmac.compare_digest(token.encode(), (access_key.token or "").encode()):
        raise S3Error("InvalidToken")
    return access_key


def _parse_authorization(header: str | None) -> _Authorization:
    if header is None:
        raise S3Error("AccessDenied")
    algorithm, _, rest = header.partition(" ")
    if algorithm != _ALGORITHM:
        raise S3Error("InvalidRequest", f"Please use {_ALGORITHM}.")

    fields = dict(part.strip().partition("=")[::2] for part in rest.split(","))
    scope = fields.get("Credential", "").rsplit("/", 4)
    signed_headers = fields.get("SignedHeaders", "")
    signature = fields.get("Signature", "")
    if (
        len(scope) != 5
        or scope[4] != "aws4_request"
        or not signed_headers
        or not re.fullmatch(r"[0-9a-f]{64}", signature)
    ):
        raise S3Error("AuthorizationHeaderMalformed")
    access_key_id, date, region, service, _ = scope
    return _Authorization(
        access_key_id, date, region, service, signed_headers.split(";"), signature
    )


def _check_clock(timestamp: str | None, scope_date: str, now: datetime) -> str:
    if timestamp is None or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", timestamp):
        raise S3Error("AccessDenied", "A valid x-amz-date header is required.")
    try:
        signed_at = datetime.strptime(timestamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise S3Error("AccessDenied", "A valid x-amz-date header is required.") from None
    if abs(now - signed_at) > _MAX_CLOCK_DIFFERENCE:
        raise S3Error("RequestTimeTooSkewed")
    if not timestamp.startswith(scope_date):
        raise S3Error("AuthorizationHeaderMalformed", "The credential date does not match.")
    return timestamp


def _check_required_headers_are_signed(request: SignedRequest, signed: Sequence[str]) -> None:
    """Without this, anyone who intercepted a request could add headers to it."""
    names = {name.decode("latin-1") for name, _ in request.headers}
    required = {"host"} | {name for name in names if name.startswith("x-amz-")}
    if not required <= set(signed):
        raise S3Error("AccessDenied", "The host and all x-amz- headers must be signed.")


def _signature(
    request: SignedRequest,
    authorization: _Authorization,
    timestamp: str,
    secret: str,
    body_sha256: str,
) -> str:
    scope = f"{authorization.date}/{authorization.region}/{authorization.service}/aws4_request"
    path = quote(unquote_to_bytes(request.raw_path), safe="/")
    if authorization.service != "s3":
        # Only S3's paths are encoded once. This shows for a function's ARN, which has colons. An
        # encoded slash is part of a name, so it has to stay different from one between names.
        parts = [quote(_encode(part)) for part in request.raw_path.split(b"/")]
        path = "/".join(parts)
    canonical_request = _canonical_request(request, path, authorization.signed_headers, body_sha256)
    string_to_sign = "\n".join(
        [_ALGORITHM, timestamp, scope, hashlib.sha256(canonical_request).hexdigest()]
    )
    key = f"AWS4{secret}".encode()
    for part in (*scope.split("/"), string_to_sign):
        key = hmac.digest(key, part.encode(), "sha256")
    return key.hex()


def _canonical_request(
    request: SignedRequest, path: str, signed_headers: Sequence[str], body_sha256: str
) -> bytes:
    parameters = sorted(
        (_encode(name), _encode(value))
        for name, _, value in (
            parameter.partition(b"=") for parameter in request.query_string.split(b"&") if parameter
        )
    )
    headers = [
        name.encode("latin-1")
        + b":"
        + b",".join(b" ".join(value.split()) for value in request.header_values(name))
        + b"\n"
        for name in signed_headers
    ]
    return b"\n".join(
        [
            request.method.encode(),
            path.encode(),
            "&".join(f"{name}={value}" for name, value in parameters).encode(),
            b"".join(headers),
            ";".join(signed_headers).encode("latin-1"),
            body_sha256.encode("latin-1"),
        ]
    )


def _encode(value: bytes) -> str:
    return quote(unquote_to_bytes(value), safe="")
