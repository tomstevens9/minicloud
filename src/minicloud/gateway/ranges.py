"""The Range header, for a single range of bytes.

https://www.rfc-editor.org/rfc/rfc9110.html#name-range
"""

import re
from dataclasses import dataclass

from minicloud.gateway.errors import S3Error

# Python refuses to convert very long numbers. This is far larger than any object.
_HUGE = 10**20

_RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)", re.IGNORECASE)


@dataclass(frozen=True)
class ByteRange:
    start: int
    length: int

    def content_range(self, size: int) -> str:
        return f"bytes {self.start}-{self.start + self.length - 1}/{size}"


def parse_range(header: str | None, size: int) -> ByteRange | None:
    """Return the range to send, or None to send the whole object.

    A header that isn't a valid single range is ignored, as the standard allows. S3 doesn't support
    several ranges in one request.
    """
    match = _RANGE.fullmatch(header.strip()) if header else None
    if match is None or match[1] == match[2] == "":
        return None
    if match[1]:
        start = _number(match[1])
        end = _number(match[2]) if match[2] else size - 1
        if match[2] and end < start:
            return None
        end = min(end, size - 1)
    else:
        start = max(0, size - _number(match[2]))
        end = size - 1
    if start >= size:
        raise S3Error("InvalidRange", headers={"Content-Range": f"bytes */{size}"})
    return ByteRange(start, end - start + 1)


def _number(digits: str) -> int:
    significant = digits.lstrip("0")
    return int(significant or "0") if len(significant) <= 20 else _HUGE
