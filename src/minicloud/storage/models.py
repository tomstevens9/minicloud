"""What the storage component returns."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Bucket:
    name: str
    created_at: datetime


@dataclass(frozen=True)
class ObjectProperties:
    """What the uploader says about an object."""

    content_type: str
    content_encoding: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)
    keep_crc32: bool = False
    """Whether to report the CRC32 later. S3 only does if the uploader sent one."""


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size: int
    etag: str
    """The MD5 or, after a multipart upload, a hash of the parts' MD5s and the number of parts."""
    crc32: str | None
    """After a multipart upload, a checksum of the parts' checksums and the number of parts."""
    content_type: str
    content_encoding: str | None
    metadata: Mapping[str, str]
    modified_at: datetime


@dataclass(frozen=True)
class Digests:
    """Checksums in the forms S3 uses: MD5 and SHA-256 in hexadecimal, CRC32 in Base64."""

    md5: str
    sha256: str
    crc32: str


@dataclass(frozen=True)
class Listing:
    entries: list[ObjectInfo | str]
    """Objects and, as strings, the common prefixes that stand for groups of them. In order."""
    truncated: bool


@dataclass(frozen=True)
class MultipartUpload:
    """An upload that has been started, and not completed or aborted."""

    key: str
    id: str
    keep_crc32: bool
    started_at: datetime


@dataclass(frozen=True)
class UploadListing:
    uploads: list[MultipartUpload]
    truncated: bool


@dataclass(frozen=True)
class Part:
    number: int
    size: int
    md5: str
    crc32: str
    modified_at: datetime


@dataclass(frozen=True)
class PartListing:
    upload: MultipartUpload
    parts: list[Part]
    truncated: bool


@dataclass(frozen=True)
class CompletedPart:
    """What a client says about a part when it completes an upload."""

    number: int
    md5: str
    crc32: str | None = None


@dataclass(frozen=True)
class Origin:
    """The request that something came from, for the events about it."""

    principal: str = ""
    """The ID of the user or role that sent it."""
    address: str = ""
    request_id: str = ""


@dataclass(frozen=True)
class Notification:
    """New objects in a bucket trigger this function, if their keys match."""

    id: str
    function: str
    """The function's name."""
    prefix: str | None = None
    """URL-encoded, like the suffix."""
    suffix: str | None = None


@dataclass(frozen=True)
class ObjectCreated:
    """An event: an upload made an object that triggers a function."""

    number: int
    """Greater than that of any earlier event."""
    id: str
    function: str
    notification: str
    bucket: str
    key: str
    size: int
    etag: str
    upload_id: str | None
    """The multipart upload that made the object, if one did."""
    origin: Origin
    happened_at: datetime
