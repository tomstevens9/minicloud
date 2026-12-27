"""What services whose requests and responses are JSON have in common."""

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from typing import Any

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


def service_code(error: RequestError) -> str:
    """The name of an error that isn't the service's own."""
    if error.code in ("NotImplemented", "ValidationException"):
        return error.code
    return SIGNATURE_ERRORS.get(error.code, "ValidationException")


def invalid(message: str) -> RequestError:
    return RequestError("ValidationException", 400, message)


def not_implemented(name: str) -> RequestError:
    return RequestError(
        "NotImplemented", 501, f"{name} is not implemented, or not with this value."
    )


def parse_parameters(body: bytes) -> dict[str, Any]:
    try:
        parameters = json.loads(body)
    # The last is for deeply nested documents.
    except (ValueError, RecursionError):
        raise invalid("The body could not be parsed as JSON.") from None
    if not isinstance(parameters, dict):
        raise invalid("The body must be a JSON object.")
    # A null means the same as leaving it out.
    return {name: value for name, value in parameters.items() if value is not None}


def refuse_unknown(given: Mapping[str, object], known: frozenset[str]) -> None:
    for name in sorted(given.keys() - known):
        raise not_implemented(name)


def text(parameters: Mapping[str, Any], name: str, default: str | None = None) -> str:
    value = parameters.get(name, default)
    if not isinstance(value, str):
        raise invalid(f"{name} is required, and must be a string.")
    try:
        # JSON can hold halves of characters, which can't be stored.
        value.encode()
    except UnicodeEncodeError:
        raise invalid(f"{name} is not valid Unicode.") from None
    return value


def page_token(name: str) -> str:
    """Encoded only so that nobody relies on what is in it."""
    return base64.urlsafe_b64encode(f"after:{name}".encode()).decode()


def read_page_token(token: str) -> str | None:
    """The name that a page starts after, or None if the token isn't one of ours."""
    try:
        name = base64.b64decode(token, altchars=b"-_", validate=True).decode()
    except (binascii.Error, ValueError):
        return None
    return name.removeprefix("after:") if name.startswith("after:") else None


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
