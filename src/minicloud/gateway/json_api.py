"""What services whose requests and responses are JSON have in common."""

import hashlib
import json
from collections.abc import Mapping

from starlette.requests import Request
from starlette.responses import Response

from minicloud.gateway.errors import RequestError

SIGNING_HEADERS = frozenset({"x-amz-date", "x-amz-content-sha256", "x-amz-security-token"})

# The errors that signatures lead to, which are named after S3's.
SIGNATURE_ERRORS = {
    "AccessDenied": "AccessDeniedException",
    "AuthorizationHeaderMalformed": "InvalidSignatureException",
    "InvalidAccessKeyId": "UnrecognizedClientException",
    "InvalidToken": "UnrecognizedClientException",
    "RequestTimeTooSkewed": "InvalidSignatureException",
    "SignatureDoesNotMatch": "InvalidSignatureException",
}

# boto3 doesn't look at the answer until it has sent the whole body, so that has to be read even
# if it is too long. Beyond this, the client only sees that the connection was closed.
_MAX_DISCARDED_BODY = 128 * 1024 * 1024


async def read_body(request: Request, limit: int, too_long: RequestError, *, keep: bool) -> bytes:
    """Read the whole body. Without `keep`, it is thrown away, because it will be refused."""
    length = int(request.headers.get("content-length", "0"))
    if length > _MAX_DISCARDED_BODY:
        raise too_long
    body = bytearray()
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > _MAX_DISCARDED_BODY:
            raise too_long
        if keep and max(length, received) <= limit:
            body += chunk
        else:
            body.clear()
    if received > limit:
        raise too_long
    return bytes(body)


def sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def json_response(content: object, status: int = 200) -> Response:
    return Response(json.dumps(content), status, media_type="application/json")


def json_error(error: RequestError, extra: Mapping[str, str] | None = None) -> Response:
    fault = "User" if error.status < 500 else "Server"
    body = {"Type": fault, "Message": error.message, "message": error.message, **(extra or {})}
    return Response(
        json.dumps(body),
        error.status,
        {**error.headers, "x-amzn-errortype": error.code},
        "application/json",
    )
