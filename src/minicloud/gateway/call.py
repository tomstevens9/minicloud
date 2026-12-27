"""One authenticated request, as the operations see it."""

import base64
import binascii
import hashlib
import re
import zlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from minicloud.functions import Functions
from minicloud.gateway.errors import S3Error
from minicloud.gateway.xml import Content, render
from minicloud.storage import Digests, Origin, Storage

UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"

# Enough for DeleteObjects with 1,000 of the longest keys, all of them escaped.
_MAX_DOCUMENT = 8 * 1024 * 1024


@dataclass(frozen=True)
class Call:
    storage: Storage
    functions: Functions
    region: str
    request: Request
    bucket: str
    key: str
    query: Mapping[str, str]
    is_allowed: Callable[[str, str], bool]
    """Whether the caller may perform an action on an ARN. It may block on the disk."""
    request_id: str
    principal_id: Callable[[], str]
    """The unique ID of the caller. It may block on the disk."""

    async def origin(self) -> Origin:
        """What events say about this request."""
        client = self.request.client
        # Functions use a Unix socket, which has no address, but they are on this machine.
        address = client.host if client and client.host else "127.0.0.1"
        return Origin(await run_in_threadpool(self.principal_id), address, self.request_id)

    def header(self, name: str) -> str | None:
        """The value of a header, joining repeated ones as S3 does."""
        values = self.request.headers.getlist(name)
        return ",".join(values) if values else None

    def whole_number(self, name: str) -> int | None:
        """The value of a query parameter that must be a whole number, and not negative."""
        value = self.query.get(name)
        if value is None:
            return None
        # The length limit avoids converting absurdly long numbers.
        if not (value.isascii() and value.isdecimal() and len(value) <= 10):
            raise S3Error("InvalidArgument", f"{name} must be a whole number, and not negative.")
        return int(value)

    def page_size(self, name: str, largest: int) -> int:
        """How many entries to list. Asking for too many is not an error."""
        size = self.whole_number(name)
        return largest if size is None else min(size, largest)

    def key_encoder(self) -> Callable[[str], str]:
        """Keys can hold characters that XML can't, so clients may ask for URL-encoded ones."""
        match self.query.get("encoding-type"):
            case None:
                return str
            case "url":
                return quote
            case _:
                raise S3Error("InvalidArgument", "The encoding type must be 'url'.")

    async def read_document(self) -> bytes:
        """Read and verify a small body."""
        body = bytearray()
        async for chunk in self.request.stream():
            body += chunk
            if len(body) > _MAX_DOCUMENT:
                raise S3Error("MaxMessageLengthExceeded")
        self.check_integrity(
            Digests(
                md5=hashlib.md5(body, usedforsecurity=False).hexdigest(),
                sha256=hashlib.sha256(body).hexdigest(),
                crc32=base64.b64encode(zlib.crc32(body).to_bytes(4, "big")).decode(),
            )
        )
        return bytes(body)

    def check_integrity(self, received: Digests) -> None:
        """Compare what was received with every checksum the client sent."""
        sha256 = self.header("x-amz-content-sha256")
        if sha256 not in (UNSIGNED_PAYLOAD, received.sha256):
            raise S3Error("XAmzContentSHA256Mismatch")
        crc32 = self.header("x-amz-checksum-crc32")
        if crc32 is not None and crc32 != received.crc32:
            raise S3Error("BadDigest", "The CRC32 you specified did not match what we received.")
        checksum = self.header("x-amz-checksum-sha256")
        if checksum is not None and checksum != encode_sha256(received):
            raise S3Error("BadDigest", "The SHA256 you specified did not match what we received.")
        md5 = self.header("content-md5")
        if md5 is not None and _decode_md5(md5) != received.md5:
            raise S3Error(
                "BadDigest", "The Content-MD5 you specified did not match what we received."
            )


@dataclass(frozen=True)
class Operation:
    name: str
    """What AWS calls it."""
    action: str
    """What identity is asked about, such as s3:GetObject."""
    handle: Callable[[Call], Awaitable[Response]]
    query: frozenset[str] = frozenset()
    """Query parameters it understands. Any other is refused."""
    headers: frozenset[str] = frozenset()
    """Headers it understands, of those that are otherwise refused."""
    default_headers: Mapping[str, str] = field(default_factory=dict)
    """Headers that may only have this value, which asks for what happens anyway."""
    accepts_metadata: bool = False
    checks_each_object: bool = False
    """The objects are named in the body, so the operation must ask about each one itself."""


def encode_sha256(digests: Digests) -> str:
    """In Base64, as in the header for it."""
    return base64.b64encode(bytes.fromhex(digests.sha256)).decode()


def arn(bucket: str, key: str = "") -> str:
    path = f"{bucket}/{key}" if key else bucket
    return f"arn:aws:s3:::{path or '*'}"


def check_body_headers(call: Call, operation: Operation) -> None:
    """Refuse checksums and encodings that would otherwise be ignored, before reading the body."""
    sha256 = call.header("x-amz-content-sha256")
    if sha256 is None:
        raise S3Error("InvalidRequest", "Missing required header: x-amz-content-sha256")
    # Either header can say that the body has chunk headers mixed in with the data.
    encoding = call.header("content-encoding") or ""
    if sha256.startswith("STREAMING-") or "aws-chunked" in encoding.lower():
        raise S3Error("NotImplemented", "Chunked uploads are not implemented.")
    if sha256 != UNSIGNED_PAYLOAD and not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise S3Error("InvalidArgument", "x-amz-content-sha256 is not valid.")

    algorithm = call.header("x-amz-sdk-checksum-algorithm")
    if algorithm is not None:
        name = f"x-amz-checksum-{algorithm.lower()}"
        if name not in operation.headers:
            raise S3Error("NotImplemented", f"The checksum {algorithm!a} is not implemented here.")
        if call.header(name) is None:
            raise S3Error("InvalidRequest", f"The {name} header is missing.")
    md5 = call.header("content-md5")
    if md5 is not None:
        _decode_md5(md5)


def _decode_md5(value: str) -> str:
    try:
        digest = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise S3Error("InvalidDigest") from None
    if len(digest) != 16:
        raise S3Error("InvalidDigest")
    return digest.hex()


def xml_response(name: str, content: Content) -> Response:
    return Response(render(name, content), media_type="application/xml")
