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
    md5: str
    crc32: str | None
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
