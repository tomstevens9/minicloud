"""The protocol that Docker and Podman push and pull images with, at /v2/.

https://github.com/opencontainers/distribution-spec/blob/v1.1.1/spec.md

Its requests aren't signed. They have a password from ECR's GetAuthorizationToken, and need the
same permissions as the operations of ECR's API that do the same.
"""

import base64
import binascii
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from urllib.parse import unquote_to_bytes

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from minicloud.gateway import registry_token
from minicloud.gateway.errors import RequestError, S3Error
from minicloud.gateway.json_api import read_body
from minicloud.gateway.ranges import parse_range
from minicloud.gateway.routing import parse_query
from minicloud.gateway.streams import FileResponse, write_body
from minicloud.identity import AccessKey, Identity
from minicloud.registry import (
    ImageNotFound,
    InvalidDigest,
    InvalidManifest,
    LayerNotFound,
    MissingContent,
    NoSpaceForImages,
    Registry,
    RegistryError,
    RepositoryNotFound,
    Upload,
    UploadInUse,
    UploadNotFound,
    WrongPosition,
)

_ROOT = b"/v2/"
_VERSION = {"Docker-Distribution-API-Version": "registry/2.0"}
# Clients can rely on this much.
_MAX_MANIFEST = 4 * 1024 * 1024
# Clients look at the answer only after they have sent everything. Beyond this, they just see that
# the connection was closed.
_MAX_DISCARDED = 1024 * 1024 * 1024

_STATUS = {
    "BLOB_UNKNOWN": 404,
    "BLOB_UPLOAD_INVALID": 400,
    "BLOB_UPLOAD_UNKNOWN": 404,
    # Clients show the message of this, and don't try again.
    "DENIED": 403,
    "DIGEST_INVALID": 400,
    "MANIFEST_BLOB_UNKNOWN": 404,
    "MANIFEST_INVALID": 400,
    "MANIFEST_UNKNOWN": 404,
    "NAME_UNKNOWN": 404,
    "SIZE_INVALID": 413,
    "UNAUTHORIZED": 401,
    "UNKNOWN": 500,
    "UNSUPPORTED": 405,
}

_REGISTRY_ERRORS: dict[type[RegistryError], str] = {
    ImageNotFound: "MANIFEST_UNKNOWN",
    InvalidDigest: "DIGEST_INVALID",
    InvalidManifest: "MANIFEST_INVALID",
    LayerNotFound: "BLOB_UNKNOWN",
    MissingContent: "MANIFEST_BLOB_UNKNOWN",
    NoSpaceForImages: "DENIED",
    RepositoryNotFound: "NAME_UNKNOWN",
    UploadInUse: "BLOB_UPLOAD_INVALID",
    UploadNotFound: "BLOB_UPLOAD_UNKNOWN",
}


@dataclass(frozen=True)
class _Call:
    registry: Registry
    request: Request
    repository: str
    reference: str
    """What the last part of the path says: a tag, a digest or the ID of an upload."""

    def query(self) -> Mapping[str, str]:
        return parse_query(self.request.scope["query_string"])


@dataclass(frozen=True)
class _Operation:
    method: str
    path: re.Pattern[str]
    action: str
    handle: Callable[[_Call], Awaitable[Response]]


def is_registry_path(raw_path: bytes) -> bool:
    """This can't be a bucket, because their names have at least three characters."""
    return raw_path == _ROOT.rstrip(b"/") or raw_path.startswith(_ROOT)


# Images


async def _get_manifest(call: _Call) -> Response:
    manifest = await run_in_threadpool(call.registry.get_manifest, call.repository, call.reference)
    headers = {"Content-Type": manifest.media_type, "Docker-Content-Digest": manifest.digest}
    return Response(manifest.content, headers=headers)


async def _put_manifest(call: _Call) -> Response:
    too_long = error("SIZE_INVALID", f"A manifest may have {_MAX_MANIFEST} bytes.")
    content = await read_body(call.request, _MAX_MANIFEST, too_long, keep=True)
    media_type = call.request.headers.get("content-type", "").partition(";")[0].strip()
    digest = await run_in_threadpool(
        call.registry.put_manifest, call.repository, call.reference, content, media_type
    )
    return _created(call, "manifests", digest)


# Layers


async def _head_layer(call: _Call) -> Response:
    size = await run_in_threadpool(call.registry.layer_size, call.repository, call.reference)
    return Response(headers=_layer_headers(call.reference, size))


async def _get_layer(call: _Call) -> Response:
    size, file = await run_in_threadpool(call.registry.open_layer, call.repository, call.reference)
    try:
        headers = _layer_headers(call.reference, size)
        wanted = parse_range(call.request.headers.get("range"), size)
        if wanted is None:
            return FileResponse(file, size, 200, headers)
        await run_in_threadpool(file.seek, wanted.start)
    except BaseException:
        file.close()
        raise
    headers |= {
        "Content-Length": str(wanted.length),
        "Content-Range": wanted.content_range(size),
    }
    return FileResponse(file, wanted.length, 206, headers)


def _layer_headers(digest: str, size: int) -> dict[str, str]:
    return {
        "Accept-Ranges": "bytes",
        "Content-Length": str(size),
        "Content-Type": "application/octet-stream",
        "Docker-Content-Digest": digest,
    }


async def _start_upload(call: _Call) -> Response:
    """A request to share another repository's layer gets the same answer as any other.

    That is what the protocol has for registries that can't. Clients then send the layer.
    """
    upload = await run_in_threadpool(call.registry.start_upload, call.repository)
    return _upload_response(call, upload, 202)


async def _describe_upload(call: _Call) -> Response:
    return _upload_response(call, await _find_upload(call), 204)


async def _continue_upload(call: _Call) -> Response:
    upload = await _find_upload(call)
    with call.registry.using(upload):
        await _receive(call.request, upload)
        return _upload_response(call, upload, 202)


async def _finish_upload(call: _Call) -> Response:
    digest = call.query().get("digest", "")
    upload = await _find_upload(call)
    with call.registry.using(upload):
        await _receive(call.request, upload)
        await run_in_threadpool(call.registry.finish_upload, call.repository, upload, digest)
    return _created(call, "blobs", digest)


async def _cancel_upload(call: _Call) -> Response:
    upload = await _find_upload(call)
    with call.registry.using(upload):
        await run_in_threadpool(call.registry.cancel_upload, upload)
    return Response(status_code=204)


async def _find_upload(call: _Call) -> Upload:
    return await run_in_threadpool(call.registry.find_upload, call.repository, call.reference)


async def _receive(request: Request, upload: Upload) -> None:
    """Add the request's body to a layer."""
    header = request.headers.get("content-range")
    if header is not None:
        # The header has only the positions, unlike in other uses of HTTP.
        found = re.fullmatch(r"([0-9]{1,18})-([0-9]{1,18})", header)
        if found is None:
            raise error("BLOB_UPLOAD_INVALID", "The Content-Range must be like 0-1023.")
        upload.check_start(int(found[1]))
    body = request.stream()
    try:
        await write_body(body, upload.write)
    except NoSpaceForImages:
        discarded = 0
        # What is left of it, if anything
        async for chunk in body:
            discarded += len(chunk)
            if discarded > _MAX_DISCARDED:
                break
        raise


def _upload_response(call: _Call, upload: Upload, status: int) -> Response:
    headers = {
        "Docker-Upload-UUID": upload.id,
        "Location": f"/v2/{call.repository}/blobs/uploads/{upload.id}",
        "Range": f"0-{max(0, upload.size - 1)}",
    }
    return Response(status_code=status, headers=headers)


def _created(call: _Call, kind: str, digest: str) -> Response:
    headers = {
        "Docker-Content-Digest": digest,
        "Location": f"/v2/{call.repository}/{kind}/{digest}",
    }
    return Response(status_code=201, headers=headers)


# Requests

_MANIFEST = re.compile(r"(.+)/manifests/([^/]+)")
_UPLOADS = re.compile(r"(.+)/blobs/uploads/?()")
_UPLOAD = re.compile(r"(.+)/blobs/uploads/([^/]+)")
_LAYER = re.compile(r"(.+)/blobs/([^/]+)")
_REFERRERS = re.compile(r".+/referrers/[^/]+")

# The first whose method and path match
_OPERATIONS = [
    _Operation("GET", _MANIFEST, "BatchGetImage", _get_manifest),
    _Operation("HEAD", _MANIFEST, "BatchGetImage", _get_manifest),
    _Operation("PUT", _MANIFEST, "PutImage", _put_manifest),
    _Operation("POST", _UPLOADS, "InitiateLayerUpload", _start_upload),
    _Operation("GET", _UPLOAD, "UploadLayerPart", _describe_upload),
    _Operation("PATCH", _UPLOAD, "UploadLayerPart", _continue_upload),
    _Operation("PUT", _UPLOAD, "CompleteLayerUpload", _finish_upload),
    _Operation("DELETE", _UPLOAD, "UploadLayerPart", _cancel_upload),
    _Operation("HEAD", _LAYER, "BatchCheckLayerAvailability", _head_layer),
    _Operation("GET", _LAYER, "GetDownloadUrlForLayer", _get_layer),
]


async def respond(request: Request, identity: Identity, registry: Registry) -> Response:
    caller = await run_in_threadpool(_authenticate, request, identity)
    # The digests in it may be encoded.
    path = unquote_to_bytes(request.scope["raw_path"]).decode("latin-1")
    path = path.removeprefix(_ROOT.decode())
    if request.method in ("GET", "HEAD") and path in ("", "/v2"):
        # How clients find out whether their password works.
        return Response("{}", headers=_VERSION, media_type="application/json")
    for operation in _OPERATIONS:
        found = operation.path.fullmatch(path)
        if operation.method == request.method and found:
            repository, reference = found.groups()
            await run_in_threadpool(
                partial(_authorise, identity, caller, operation.action, registry.arn(repository))
            )
            response = await operation.handle(_Call(registry, request, repository, reference))
            response.headers.update(_VERSION)
            return response
    message = "This operation is not supported."
    if request.method == "GET" and _REFERRERS.fullmatch(path):
        # Only this status makes clients look for a tag instead.
        raise RequestError("UNSUPPORTED", 404, message)
    raise error("UNSUPPORTED", message)


def _authenticate(request: Request, identity: Identity) -> AccessKey:
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    key = None
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(credentials.strip(), validate=True).decode()
        except (binascii.Error, ValueError):
            decoded = ""
        user, _, password = decoded.partition(":")
        key = registry_token.find_access_key(user, password, identity, datetime.now(UTC))
    if key is None:
        raise error(
            "UNAUTHORIZED",
            "Sign in with a password from ECR's GetAuthorizationToken. They work for 12 hours.",
            {"WWW-Authenticate": 'Basic realm="minicloud",service="ecr"'},
        )
    return key


def _authorise(identity: Identity, caller: AccessKey, action: str, arn: str) -> None:
    if not identity.is_allowed(caller, f"ecr:{action}", arn):
        raise error("DENIED", f"You are not authorized to perform ecr:{action} on {arn}.")


# Errors


def error(code: str, message: str, headers: Mapping[str, str] | None = None) -> RequestError:
    return RequestError(code, _STATUS[code], message, headers)


def describe_error(failure: Exception) -> RequestError:
    """What the protocol says about an error."""
    if isinstance(failure, WrongPosition):
        position = {"Range": f"0-{max(0, failure.size - 1)}"}
        return RequestError("BLOB_UPLOAD_INVALID", 416, str(failure), position)
    if isinstance(failure, RegistryError):
        return error(_REGISTRY_ERRORS[type(failure)], str(failure))
    if isinstance(failure, S3Error):
        # From reading the Range header, or a query that isn't valid.
        code = "UNSUPPORTED" if failure.status == 501 else "BLOB_UNKNOWN"
        return RequestError(code, failure.status, failure.message, failure.headers)
    if isinstance(failure, RequestError):
        return failure
    return error("UNKNOWN", "The request failed because of an internal error.")


def error_response(failure: RequestError) -> Response:
    body = {"errors": [{"code": failure.code, "message": failure.message}]}
    headers = {**failure.headers, **_VERSION}
    return Response(json.dumps(body), failure.status, headers, "application/json")
