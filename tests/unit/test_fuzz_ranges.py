"""Properties of the Range header, for any size and any header."""

from fuzzing import given
from hypothesis import example
from hypothesis import strategies as st

from minicloud.gateway.errors import S3Error
from minicloud.gateway.ranges import parse_range

sizes = st.integers(0, 50)
positions = st.integers(0, 60)
zeros = st.sampled_from(["", "0", "000"])


def wanted(header: str, size: int) -> bytes | None:
    """The bytes that would be sent of an object with this size, or None if the range is refused."""
    data = bytes(range(size))
    try:
        found = parse_range(header, size)
    except S3Error as error:
        assert error.code == "InvalidRange"
        assert error.headers == {"Content-Range": f"bytes */{size}"}
        return None
    if found is None:
        return data
    assert found.length > 0
    assert 0 <= found.start < found.start + found.length <= size
    assert found.content_range(size) == (
        f"bytes {found.start}-{found.start + found.length - 1}/{size}"
    )
    return data[found.start : found.start + found.length]


@given(sizes, positions, positions, zeros)
def test_range_is_a_slice(size: int, first: int, last: int, zero: str) -> None:
    data = bytes(range(size))
    # A range that is the wrong way round isn't valid, and so it is ignored.
    expected = data[first : last + 1] or None if first <= last else data
    assert wanted(f"bytes={zero}{first}-{zero}{last}", size) == expected


@given(sizes, positions, zeros)
def test_open_range_is_a_slice(size: int, number: int, zero: str) -> None:
    data = bytes(range(size))
    assert wanted(f"bytes={zero}{number}-", size) == (data[number:] or None)
    assert wanted(f"bytes=-{zero}{number}", size) == (data[max(0, size - number) :] or None)


@given(
    st.text() | st.from_regex(r"(?i:bytes) ?= ?[0-9,\- ]*", fullmatch=True),
    st.integers(0, 10**13),
)
@example("bytes=\u0661-\u0662", 10)
@example("bytes=0-0\n", 10)
def test_range_never_leaves_the_object(header: str, size: int) -> None:
    try:
        found = parse_range(header, size)
    except S3Error as error:
        assert error.code == "InvalidRange"
    else:
        assert found is None or 0 <= found.start < found.start + found.length <= size
