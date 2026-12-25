"""The ASGI application: one request in, one response and one log line out."""

import functools
import json
import logging
import time
import traceback
import uuid
from datetime import UTC, datetime

from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from minicloud.gateway.call import Call, arn
from minicloud.gateway.errors import S3Error
from minicloud.gateway.routing import check_headers, choose_operation, parse_query, parse_target
from minicloud.gateway.signature import SignedRequest, authenticate
from minicloud.gateway.xml import render
from minicloud.identity import Identity
from minicloud.storage import (
    BucketExists,
    BucketNotEmpty,
    BucketNotFound,
    InvalidBucketName,
    InvalidKey,
    KeyTooLong,
    MetadataTooLarge,
    ObjectNotFound,
    PartNotFound,
    PartsOutOfOrder,
    PartTooSmall,
    Storage,
    StorageError,
    UploadNotFound,
)

_STORAGE_ERRORS: dict[type[StorageError], str] = {
    BucketExists: "BucketAlreadyOwnedByYou",
    BucketNotEmpty: "BucketNotEmpty",
    BucketNotFound: "NoSuchBucket",
    InvalidBucketName: "InvalidBucketName",
    # AWS says such keys are not valid, but not which error they get.
    InvalidKey: "InvalidURI",
    KeyTooLong: "KeyTooLongError",
    MetadataTooLarge: "MetadataTooLarge",
    ObjectNotFound: "NoSuchKey",
    PartNotFound: "InvalidPart",
    PartsOutOfOrder: "InvalidPartOrder",
    PartTooSmall: "EntityTooSmall",
    UploadNotFound: "NoSuchUpload",
}

_log = logging.getLogger("minicloud.requests")

# Unread bodies up to this size are read and thrown away so that the connection can be reused.
_MAX_DISCARDED_BODY = 1024 * 1024


class _TrackedReceive:
    """Passes on the request body, and notes when the end of it has arrived."""

    def __init__(self, receive: Receive) -> None:
        self._receive = receive
        self.finished = False

    async def __call__(self) -> Message:
        message = await self._receive()
        if message["type"] == "http.request" and not message.get("more_body", False):
            self.finished = True
        return message


class Gateway:
    def __init__(self, identity: Identity, storage: Storage, region: str) -> None:
        self._identity = identity
        self._storage = storage
        self._region = region

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        body = _TrackedReceive(receive)
        request = Request(scope, body)
        started = time.monotonic()
        entry: dict[str, object] = {
            "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "request_id": uuid.uuid4().hex.upper(),
            "method": request.method,
            # Not the query string, which holds the signature in a presigned URL.
            "path": scope["raw_path"].decode("latin-1"),
        }
        try:
            response = await self._respond(request, entry)
            response.headers["x-amz-request-id"] = str(entry["request_id"])
            entry["status"] = response.status_code
            if not body.finished:
                await _finish_body(request, response)
            await response(scope, receive, send)
        except ClientDisconnect:
            entry["disconnected"] = True
        finally:
            entry["milliseconds"] = round((time.monotonic() - started) * 1000, 1)
            _log.info(json.dumps(entry))

    async def _respond(self, request: Request, entry: dict[str, object]) -> Response:
        try:
            return await self._handle(request)
        except S3Error as error:
            refusal = error
        except StorageError as error:
            refusal = S3Error(_STORAGE_ERRORS[type(error)])
        except ClientDisconnect:
            raise
        except Exception:
            entry["exception"] = traceback.format_exc()
            refusal = S3Error("InternalError")
        entry["error"] = refusal.code
        body = render(
            "Error",
            [
                ("Code", refusal.code),
                ("Message", refusal.message),
                ("RequestId", str(entry["request_id"])),
            ],
            namespace=False,
        )
        return Response(body, refusal.status, refusal.headers, "application/xml")

    async def _handle(self, request: Request) -> Response:
        scope = request.scope
        signed = SignedRequest(
            request.method, scope["raw_path"], scope["query_string"], scope["headers"]
        )
        caller, service = authenticate(signed, self._identity, self._region, datetime.now(UTC))
        if service != "s3":
            raise S3Error("NotImplemented", f"The service '{service}' is not implemented.")

        target = parse_target(scope["raw_path"])
        query = parse_query(scope["query_string"])
        operation = choose_operation(request.method, target, query)
        is_allowed = functools.partial(self._identity.is_allowed, caller, operation.action)
        if not operation.checks_each_object and not is_allowed(arn(target.bucket, target.key)):
            raise S3Error("AccessDenied")
        call = Call(
            self._storage, self._region, request, target.bucket, target.key, query, is_allowed
        )
        check_headers(call, operation)
        return await operation.handle(call)


async def _finish_body(request: Request, response: Response) -> None:
    """Deal with a body that was not read, which would be mistaken for the next request."""
    # A chunked body doesn't say how long it is, so it could go on for ever.
    chunked = "transfer-encoding" in request.headers
    length = int(request.headers.get("content-length", "0"))
    if length == 0 and not chunked:
        return
    # A client that sent Expect is waiting for permission to send its body, so there is nothing
    # to read. It gets the refusal instead.
    if "expect" not in request.headers and not chunked and length <= _MAX_DISCARDED_BODY:
        async for _ in request.stream():
            pass
    else:
        response.headers["connection"] = "close"
