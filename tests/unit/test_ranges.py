import pytest

from minicloud.gateway.errors import S3Error
from minicloud.gateway.ranges import ByteRange, parse_range


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("bytes=0-0", ByteRange(0, 1)),
        ("bytes=2-", ByteRange(2, 8)),
        ("bytes=-3", ByteRange(7, 3)),
        ("bytes=-99", ByteRange(0, 10)),
        ("bytes=9-9999", ByteRange(9, 1)),
        # Longer than Python converts to a number by default.
        ("bytes=0-" + "9" * 5000, ByteRange(0, 10)),
        ("bytes=-" + "9" * 5000, ByteRange(0, 10)),
        ("bytes=" + "0" * 5000 + "2-3", ByteRange(2, 2)),
    ],
)
def test_valid_ranges(header: str, expected: ByteRange) -> None:
    assert parse_range(header, 10) == expected


@pytest.mark.parametrize(
    "header", [None, "", "bytes=-", "bytes=5-2", "bytes=a-b", "items=0-1", "bytes=0-1,3-4"]
)
def test_other_headers_are_ignored(header: str | None) -> None:
    assert parse_range(header, 10) is None


@pytest.mark.parametrize(
    ("header", "size"),
    [("bytes=10-", 10), ("bytes=" + "9" * 5000 + "-", 10), ("bytes=-0", 10), ("bytes=-5", 0)],
)
def test_ranges_with_nothing_to_send_are_refused(header: str, size: int) -> None:
    with pytest.raises(S3Error) as caught:
        parse_range(header, size)

    assert caught.value.code == "InvalidRange"
