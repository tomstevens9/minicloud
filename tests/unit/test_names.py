import pytest

from minicloud.storage import InvalidKey
from minicloud.storage.names import check_key

# https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-keys.html


@pytest.mark.parametrize(
    "key",
    ["videos/2014/../../video1.wmv", "a/..", "a/./b", "./a", "a/..b/...", "..a", "/a/../b", "a//b"],
)
def test_valid_keys(key: str) -> None:
    check_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "videos/../../video1.wmv",
        "videos/../../2014/video1.wmv",
        "..",
        "../a",
        "a/../../b/c",
        "./../a",
    ],
)
def test_keys_that_climb_above_their_start_are_refused(key: str) -> None:
    with pytest.raises(InvalidKey):
        check_key(key)
