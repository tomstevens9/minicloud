"""Operations on single objects."""

from collections.abc import Iterator
from typing import BinaryIO

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from minicloud.gateway.call import Call
from minicloud.gateway.errors import S3Error
from minicloud.gateway.ranges import ByteRange, parse_range
from minicloud.gateway.times import http_date
from minicloud.storage import ObjectInfo, ObjectProperties, Upload

_METADATA_PREFIX = "x-amz-meta-"
_DEFAULT_CONTENT_TYPE = "binary/octet-stream"

# The most that PutObject accepts. Larger objects need a multipart upload.
_MAX_OBJECT = 5 * 1024 * 1024 * 1024

# Moving work to a thread has a cost, so the body is handled in pieces of about this size.
_CHUNK = 1024 * 1024


async def put_object(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html"""
    length = call.header("content-length")
    if length is None or not length.isdecimal():
        raise S3Error("MissingContentLength")
    if int(length) > _MAX_OBJECT:
        raise S3Error("EntityTooLarge")

    upload = await run_in_threadpool(
        call.storage.create_upload, call.bucket, call.key, _properties(call)
    )
    with upload:
        await _receive(call, upload)
        digests = upload.digests()
        call.check_integrity(digests)
        await run_in_threadpool(upload.commit)

    headers = {"ETag": f'"{digests.md5}"'}
    if upload.properties.keep_crc32:
        headers |= _checksum_headers(digests.crc32)
    return Response(headers=headers)


def _properties(call: Call) -> ObjectProperties:
    encoding = call.header("content-encoding")
    if encoding is not None and "aws-chunked" in encoding.lower():
        raise S3Error("NotImplemented", "Chunked uploads are not implemented.")
    return ObjectProperties(
        content_type=call.header("content-type") or _DEFAULT_CONTENT_TYPE,
        content_encoding=encoding,
        metadata={
            name.removeprefix(_METADATA_PREFIX): call.header(name) or ""
            for name in call.request.headers
            if name.startswith(_METADATA_PREFIX)
        },
        keep_crc32=call.header("x-amz-checksum-crc32") is not None,
    )


async def _receive(call: Call, upload: Upload) -> None:
    waiting = bytearray()
    async for chunk in call.request.stream():
        waiting += chunk
        if len(waiting) >= _CHUNK:
            await run_in_threadpool(upload.write, waiting)
            waiting = bytearray()
    await run_in_threadpool(upload.write, waiting)


async def get_object(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html"""
    info, file = await run_in_threadpool(call.storage.open_object, call.bucket, call.key)
    try:
        byte_range = parse_range(call.header("range"), info.size)
        status, headers = _describe(call, info, byte_range)
    except BaseException:
        file.close()
        raise
    return _FileResponse(file, byte_range or ByteRange(0, info.size), status, headers)


async def head_object(call: Call) -> Response:
    """https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html"""
    info = await run_in_threadpool(call.storage.get_object_info, call.bucket, call.key)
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
        "ETag": f'"{info.md5}"',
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
    return {"x-amz-checksum-crc32": crc32, "x-amz-checksum-type": "FULL_OBJECT"}


class _FileResponse(StreamingResponse):
    """Sends part of an open file, and always closes it, even if the client goes away."""

    def __init__(
        self, file: BinaryIO, byte_range: ByteRange, status: int, headers: dict[str, str]
    ) -> None:
        super().__init__(_read(file, byte_range), status, headers)
        self._file = file

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._file.close()


def _read(file: BinaryIO, byte_range: ByteRange) -> Iterator[bytes]:
    file.seek(byte_range.start)
    remaining = byte_range.length
    while remaining:
        chunk = file.read(min(_CHUNK, remaining))
        if not chunk:
            raise OSError("An object's file is shorter than its recorded size.")
        remaining -= len(chunk)
        yield chunk
