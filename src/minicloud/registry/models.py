"""What the registry component returns."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


@dataclass(frozen=True)
class Repository:
    name: str
    created_at: datetime


@dataclass(frozen=True)
class ImageId:
    """What a request calls an image, or one of its tags."""

    digest: str | None = None
    tag: str | None = None

    def position(self) -> str:
        """Where it is in a list of all of them."""
        return f"{self.digest or ''} {self.tag or ''}"


@dataclass(frozen=True)
class Image:
    digest: str
    tags: Sequence[str]
    size: int
    """In bytes, of its layers and configuration. For a list of images, that of the largest."""
    media_type: str
    """Of its manifest."""
    artifact_media_type: str | None
    """Says what it contains, if that is known."""
    pushed_at: datetime


@dataclass(frozen=True)
class Manifest:
    """The document that says what an image consists of."""

    digest: str
    media_type: str
    content: bytes


class Failure(StrEnum):
    """Why an image was not deleted. The values are ECR's."""

    INVALID_DIGEST = "InvalidImageDigest"
    INVALID_TAG = "InvalidImageTag"
    TAG_OF_ANOTHER = "ImageTagDoesNotMatchDigest"
    NOT_FOUND = "ImageNotFound"
    NOTHING_GIVEN = "MissingDigestAndTag"
    IN_A_LIST = "ImageReferencedByManifestList"


@dataclass(frozen=True)
class Deletion:
    deleted: Sequence[ImageId]
    failures: Sequence[tuple[ImageId, Failure]]


@dataclass(frozen=True)
class Page[T]:
    """Part of a list, and whether there is more after it."""

    entries: Sequence[T]
    truncated: bool
