"""What services have in common whose requests are forms and whose answers are XML: IAM and RDS."""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import parse_qsl

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from minicloud.gateway.errors import RequestError
from minicloud.gateway.signature import SignedRequest, authenticate
from minicloud.gateway.xml import Content, render
from minicloud.identity import AccessKey, Identity

type Result = list[tuple[str, Content]]
type MakeError = Callable[[str, str], RequestError]
"""Given a code and a message, makes an error of the service."""

# Enough for the longest policy, with every character escaped. The body has to be read before the
# signature can be checked, so anyone can make the server hold this much.
_MAX_BODY = 1024 * 1024
_MAX_PARAMETERS = 100

# The errors that signatures lead to, which are named after S3's.
SIGNATURE_ERRORS = {
    "AccessDenied": "AccessDenied",
    "AuthorizationHeaderMalformed": "SignatureDoesNotMatch",
    "InvalidAccessKeyId": "InvalidClientTokenId",
    "InvalidToken": "InvalidClientTokenId",
    "RequestTimeTooSkewed": "SignatureDoesNotMatch",
    "SignatureDoesNotMatch": "SignatureDoesNotMatch",
}

_SIGNING_HEADERS = ("x-amz-date", "x-amz-content-sha256", "x-amz-security-token")


async def read_request(
    request: Request, signed: SignedRequest, identity: Identity, region: str, error: MakeError
) -> tuple[AccessKey, str, dict[str, str]]:
    """Who sent a request, the name of its operation, and its other parameters."""
    body = await _read_body(request, error)
    caller = await run_in_threadpool(
        authenticate,
        signed,
        identity,
        region,
        datetime.now(UTC),
        body_sha256=hashlib.sha256(body).hexdigest(),
    )
    if request.method != "POST" or signed.raw_path != b"/" or signed.query_string:
        raise error("NotImplemented", "Requests must be a POST to / with a form as the body.")
    for name in request.headers:
        if name.startswith("x-amz-") and name not in _SIGNING_HEADERS:
            raise error("NotImplemented", f"The header {name!a} is not implemented.")
    parameters = _parse_form(body, error)
    action = parameters.pop("Action", None)
    if action is None:
        raise error("MissingAction", "The request has no Action.")
    return caller, action, parameters


async def _read_body(request: Request, error: MakeError) -> bytes:
    too_long = error("ValidationError", f"A request may have {_MAX_BODY} bytes.")
    if int(request.headers.get("content-length", "0")) > _MAX_BODY:
        raise too_long
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY:
            raise too_long
    return bytes(body)


def _parse_form(body: bytes, error: MakeError) -> dict[str, str]:
    try:
        pairs = parse_qsl(
            body.decode(),
            keep_blank_values=True,
            strict_parsing=bool(body),
            errors="strict",
            max_num_fields=_MAX_PARAMETERS,
        )
    except ValueError:
        raise error("ValidationError", "The body is not a valid form.") from None
    parameters = dict(pairs)
    if len(parameters) != len(pairs):
        raise error("ValidationError", "A parameter was given twice.")
    return parameters


def render_result(action: str, result: Result, request_id: str, namespace: str) -> bytes:
    content: Result = [("ResponseMetadata", [("RequestId", request_id)])]
    if result:
        content.insert(0, (f"{action}Result", result))
    return render(f"{action}Response", content, namespace=namespace)


def render_error(error: RequestError, request_id: str, namespace: str) -> bytes:
    fault = "Sender" if error.status < 500 else "Receiver"
    return render(
        "ErrorResponse",
        [
            ("Error", [("Type", fault), ("Code", error.code), ("Message", error.message)]),
            ("RequestId", request_id),
        ],
        namespace=namespace,
    )
