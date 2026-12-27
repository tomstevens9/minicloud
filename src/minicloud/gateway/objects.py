"""Operations on single objects."""

from collections.abc import Callable, Iterator

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from minicloud.gateway.call import Call, arn, encode_sha256
from minicloud.gateway.errors import S3Error
from minicloud.gateway.ranges import ByteRange, parse_range
from minicloud.gateway.times import http_date
from minicloud.storage import (
    Digests,
    ObjectInfo,
    ObjectNotFound,
    ObjectProperties,
    ObjectReader,
    Upload,
)

_METADATA_PREFIX = "x-amz-meta-"
_DEFAULT_CONTENT_TYPE = "binary/octet-stream"

# The most that PutObject or UploadPart accepts. Larger objects need a multipart upload.
_MAX_UPLOAD = 5 * 1024 * 1024 * 1024

# Moving work to a thread has a cost, so the body is handled in pieces of about this size.
_CHUNK = 1024 * 1024


async def put_object(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html"""
    keep_crc32 = call.header("x-amz-checksum-crc32") is not None
    properties = object_properties(call, keep_crc32=keep_crc32)
    condition = call.header("if-none-match")
    if condition not in (None, "*"):
        raise S3Error("NotImplemented", "If-None-Match may only be an asterisk.")
    origin = await call.origin()
    digests = await receive_upload(
        call,
        lambda size: call.storage.create_upload(
            call.bucket, call.key, properties, size, origin, replace=condition is None
        ),
    )
    headers = {"ETag": f'"{digests.md5}"'}
    if keep_crc32:
        headers |= _checksum_headers(digests.crc32)
    if call.header("x-amz-checksum-sha256") is not None:
        headers |= {
            "x-amz-checksum-sha256": encode_sha256(digests),
            "x-amz-checksum-type": "FULL_OBJECT",
        }
    return Response(headers=headers)


def object_properties(call: Call, *, keep_crc32: bool) -> ObjectProperties:
    return ObjectProperties(
        content_type=call.header("content-type") or _DEFAULT_CONTENT_TYPE,
        content_encoding=call.header("content-encoding"),
        metadata={
            name.removeprefix(_METADATA_PREFIX): call.header(name) or ""
            for name in call.request.headers
            if name.startswith(_METADATA_PREFIX)
        },
        keep_crc32=keep_crc32,
    )


async def receive_upload(call: Call, create: Callable[[int], Upload]) -> Digests:
    """Store the body of a request, after checking it against every checksum the client sent.

    `create` gets the size of the body.
    """
    length = call.header("content-length")
    if length is None or not length.isdecimal():
        raise S3Error("MissingContentLength")
    if int(length) > _MAX_UPLOAD:
        raise S3Error("EntityTooLarge")

    with await run_in_threadpool(create, int(length)) as upload:
        waiting = bytearray()
        async for chunk in call.request.stream():
            waiting += chunk
            if len(waiting) >= _CHUNK:
                await run_in_threadpool(upload.write, waiting)
                waiting = bytearray()
        await run_in_threadpool(upload.write, waiting)
        digests = upload.digests()
        call.check_integrity(digests)
        await run_in_threadpool(upload.commit)
    return digests


def _find[T](call: Call, look_up: Callable[[str, str], T]) -> T:
    """Only a caller who could list the bucket is told that an object doesn't exist."""
    try:
        return look_up(call.bucket, call.key)
    except ObjectNotFound:
        if call.is_allowed("s3:ListBucket", arn(call.bucket)):
            raise
        raise S3Error("AccessDenied") from None


async def get_object(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html"""
    info, file = await run_in_threadpool(_find, call, call.storage.open_object)
    try:
        if not _matches(call.header("if-match"), info.etag):
            raise S3Error("PreconditionFailed")
        byte_range = parse_range(call.header("range"), info.size)
        status, headers = _describe(call, info, byte_range)
        # A missing file is found now, while an error can still be reported.
        await run_in_threadpool(file.seek, byte_range.start if byte_range else 0)
    except BaseException:
        file.close()
        raise
    length = byte_range.length if byte_range else info.size
    return _FileResponse(file, length, status, headers)


def _matches(if_match: str | None, etag: str) -> bool:
    """https://www.rfc-editor.org/rfc/rfc9110.html#name-if-match

    boto3 sends whatever it was given, so the quotes may be missing.
    """
    if if_match is None or if_match.strip() == "*":
        return True
    return etag in [candidate.strip().strip('"') for candidate in if_match.split(",")]


async def head_object(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html"""
    info = await run_in_threadpool(_find, call, call.storage.get_object_info)
    status, headers = _describe(call, info, parse_range(call.header("range"), info.size))
    return Response(status_code=status, headers=headers)


async def delete_object(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObject.html"""
    await run_in_threadpool(call.storage.delete_objects, call.bucket, [call.key])
    return Response(status_code=204)


def _describe(
    call: Call, info: ObjectInfo, byte_range: ByteRange | None
) -> tuple[int, dict[str, str]]:
    """The status and headers that GetObject and HeadObject share."""
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(byte_range.length if byte_range else info.size),
        "Content-Type": info.content_type,
        "ETag": f'"{info.etag}"',
        "Last-Modified": http_date(info.modified_at),
    }
    if info.content_encoding is not None:
        headers["Content-Encoding"] = info.content_encoding
    headers |= {f"{_METADATA_PREFIX}{name}": value for name, value in info.metadata.items()}
    if byte_range:
        headers["Content-Range"] = byte_range.content_range(info.size)
        return 206, headers
    # The checksum covers the whole object, so it would be wrong for a range.
    if info.crc32 is not None and call.header("x-amz-checksum-mode") == "ENABLED":
        headers |= _checksum_headers(info.crc32)
    return 200, headers


def _checksum_headers(crc32: str) -> dict[str, str]:
    # A composite checksum ends with a dash and the number of parts.
    checksum_type = "COMPOSITE" if "-" in crc32 else "FULL_OBJECT"
    return {"x-amz-checksum-crc32": crc32, "x-amz-checksum-type": checksum_type}


class _FileResponse(StreamingResponse):
    """Sends part of an open file, and always closes it, even if the client goes away."""

    def __init__(
        self, file: ObjectReader, length: int, status: int, headers: dict[str, str]
    ) -> None:
        super().__init__(_read(file, length), status, headers)
        self._file = file

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._file.close()


def _read(file: ObjectReader, length: int) -> Iterator[bytes]:
    while length and (chunk := file.read(min(_CHUNK, length))):
        length -= len(chunk)
        yield chunk
