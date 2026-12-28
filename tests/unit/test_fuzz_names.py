"""Properties of the names of parameters, repositories, tags and digests."""

import re
from collections.abc import Callable

from fuzzing import given
from hypothesis import example
from hypothesis import strategies as st

from minicloud.parameters import InvalidParameter, TooManyLevels
from minicloud.parameters.names import check_name, check_new_name
from minicloud.registry import InvalidName
from minicloud.registry import names as registry_names

LETTERS = set("abcdefghijklmnopqrstuvwxyz")
DIGITS = set("0123456789")
UPPER = {letter.upper() for letter in LETTERS}

parameter_names = st.text() | st.lists(
    st.sampled_from(["a", "Z", "9", "_", ".", "-", "/", "//", "aws", "SSM", " ", "\n", "\u00e9"]),
    max_size=40,
).map("".join)
repository_names = st.text() | st.lists(
    st.sampled_from(["a", "9", "_", "__", ".", "-", "--", "/", "A", "\n", "\u0661"]), max_size=12
).map("".join)


def is_parameter_name(name: str) -> bool:
    parts = name.split("/")
    if len(parts) > 1 and parts.pop(0):
        return False
    return all(part and set(part) <= LETTERS | UPPER | DIGITS | set("_.-") for part in parts)


@given(parameter_names)
@example("/a" * 15)
@example("/a" * 16)
@example("/awsome")
@example("SSM-name")
@example("/a/aws")
@example("a/")
def test_parameter_names(name: str) -> None:
    def accepted(check: Callable[[str], None]) -> bool:
        try:
            check(name)
        except (InvalidParameter, TooManyLevels):
            return False
        return True

    assert accepted(check_name) == is_parameter_name(name)
    reserved = name.lower().lstrip("/").startswith(("aws", "ssm"))
    assert accepted(check_new_name) == (
        is_parameter_name(name) and not reserved and name.count("/") <= 15
    )


def is_repository_name(name: str) -> bool:
    def is_part(part: str) -> bool:
        words = re.split(r"\.|__|_|-+", part)
        return all(word and set(word) <= LETTERS | DIGITS for word in words)

    return 2 <= len(name) <= 256 and all(map(is_part, name.split("/")))


@given(repository_names)
@example("a" * 256)
@example("a" * 257)
@example("a-" * 127 + "!")
def test_repository_names(name: str) -> None:
    try:
        registry_names.check_name(name)
    except InvalidName:
        assert not is_repository_name(name)
    else:
        assert is_repository_name(name)


@given(st.text() | st.text("aZ9_.-", max_size=130))
@example("a" * 128)
@example("a" * 129)
@example("a\n")
def test_tags(tag: str) -> None:
    word = LETTERS | UPPER | DIGITS | {"_"}
    expected = 0 < len(tag) <= 128 and tag[0] in word and set(tag) <= word | set(".-")
    assert registry_names.is_tag(tag) == expected


@given(st.text(), st.text("0123456789abcdefABCDEF\u0661", min_size=63, max_size=65))
def test_digests(other: str, digits: str) -> None:
    expected = len(digits) == 64 and set(digits) <= DIGITS | set("abcdef")
    assert registry_names.is_digest(f"sha256:{digits}") == expected
    assert not registry_names.is_digest(f"sha512:{digits}")
    assert not registry_names.is_digest(f"sha256:{digits}\n")
    assert not registry_names.is_digest(other)
