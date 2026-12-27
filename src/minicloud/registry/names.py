"""What names, tags and digests may be.

https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_CreateRepository.html
https://github.com/opencontainers/distribution-spec/blob/v1.1.1/spec.md#pulling-manifests
"""

import re

from minicloud.registry.errors import InvalidName

_PART = r"[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*"
_NAME = re.compile(rf"{_PART}(/{_PART})*")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def check_name(name: str) -> None:
    if not 2 <= len(name) <= 256 or not _NAME.fullmatch(name):
        raise InvalidName(
            "A repository's name must have 2 to 256 characters: lowercase letters and digits, "
            "with . _ __ or - between them, and / between the parts of a path."
        )


def is_tag(text: str) -> bool:
    return _TAG.fullmatch(text) is not None


def is_digest(text: str) -> bool:
    """Whether it is a SHA-256. Neither ECR nor its clients use another algorithm."""
    return _DIGEST.fullmatch(text) is not None
