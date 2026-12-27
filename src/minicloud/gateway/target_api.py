"""Services whose requests are JSON with the operation in the header X-Amz-Target.

https://smithy.io/2.0/aws/protocols/aws-json-1_1-protocol.html
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from minicloud.gateway.errors import RequestError
from minicloud.gateway.json_api import (
    SIGNING_HEADERS,
    not_implemented,
    parse_parameters,
    read_body,
    refuse_unknown,
    sha256,
)
from minicloud.gateway.signature import SignedRequest, authenticate, is_known
from minicloud.identity import AccessKey, Identity

_TARGET = "x-amz-target"
_CONTENT_TYPE = "application/x-amz-json-1.1"


@dataclass(frozen=True)
class TargetCall[C]:
    component: C
    """What the operation is about, such as the parameters."""
    given: Mapping[str, Any]
    """What is in the request's JSON."""
    caller: AccessKey
    authorise: Callable[[str], None]
    """Refuses unless the caller may perform the operation on an ARN."""
    authorise_action: Callable[[str, str], None]
    """The same for another action, such as `iam:PassRole`."""


@dataclass(frozen=True)
class TargetOperation[C]:
    handle: Callable[[TargetCall[C]], object]
    """Returns the answer. It must call `authorise` before anything else that uses the component."""
    known: frozenset[str]
    """What the request may have. Anything else is refused."""


@dataclass(frozen=True)
class TargetService[C]:
    """One of these services, which all work in the same way."""

    name: str
    """What its actions start with in a policy."""
    prefix: str
    """What the header has before the operation."""
    max_body: int
    error: Callable[[str, str], RequestError]
    """Makes one of its errors from a code and a message."""
    operations: Mapping[str, TargetOperation[C]]

    async def respond(
        self, request: Request, signed: SignedRequest, identity: Identity, component: C, region: str
    ) -> Response:
        known = await run_in_threadpool(is_known, signed, identity)
        too_long = self.error(
            "RequestEntityTooLargeException", f"A request may have {self.max_body} bytes."
        )
        body = await read_body(request, self.max_body, too_long, keep=known)
        answer = await run_in_threadpool(
            self._perform, request, signed, body, identity, component, region
        )
        return Response(json.dumps(answer), media_type=_CONTENT_TYPE)

    def _perform(
        self,
        request: Request,
        signed: SignedRequest,
        body: bytes,
        identity: Identity,
        component: C,
        region: str,
    ) -> object:
        caller = authenticate(signed, identity, region, datetime.now(UTC), body_sha256=sha256(body))
        target = request.headers.get(_TARGET, "")
        name = target.removeprefix(self.prefix)
        operation = self.operations.get(name) if target.startswith(self.prefix) else None
        if (
            operation is None
            or request.method != "POST"
            or signed.raw_path != b"/"
            or signed.query_string
        ):
            raise self.error("NotImplemented", "This operation is not implemented.")
        for header in request.headers:
            if header.startswith("x-amz-") and header not in SIGNING_HEADERS | {_TARGET}:
                raise not_implemented(header)
        given = parse_parameters(body)
        refuse_unknown(given, operation.known)
        action = f"{self.name}:{name}"

        def authorise_action(action: str, arn: str) -> None:
            if not identity.is_allowed(caller, action, arn):
                raise self.error(
                    "AccessDeniedException", f"You are not authorized to perform {action} on {arn}."
                )

        authorise = partial(authorise_action, action)
        return operation.handle(TargetCall(component, given, caller, authorise, authorise_action))


def error_response(error: RequestError) -> Response:
    return Response(
        json.dumps({"__type": error.code, "message": error.message}),
        error.status,
        {**error.headers, "x-amzn-errortype": error.code},
        _CONTENT_TYPE,
    )
