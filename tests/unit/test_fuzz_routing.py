"""Properties of how paths, query strings, forms and JSON are read."""

import json
from typing import Any
from urllib.parse import quote, quote_from_bytes, unquote_to_bytes

from fuzzing import any_text, given, json_values
from hypothesis import example
from hypothesis import strategies as st

from minicloud.gateway.errors import RequestError, S3Error
from minicloud.gateway.json_api import page_token, parse_parameters, read_page_token, text
from minicloud.gateway.routing import Target, choose_operation, parse_query, parse_target

encoded = st.binary(max_size=20) | st.lists(
    st.sampled_from([b"/", b"%2F", b"%", b"%zz", b"%C3%A9", b"%ff", b"a", b"=", b"&", b"+", b".."])
).map(b"".join)


@given(st.text().filter(lambda bucket: "/" not in bucket), st.text())
def test_bucket_and_key_survive_a_round_trip(bucket: str, key: str) -> None:
    path = f"/{quote(bucket, safe='')}/{quote(key)}".encode()
    assert parse_target(path) == Target(bucket, key)
    # An encoded slash is one in the key all the same.
    path = f"/{quote(bucket, safe='')}/{quote(key, safe='')}".encode()
    assert parse_target(path) == Target(bucket, key)


@given(encoded)
def test_any_path_is_read_or_refused(path: bytes) -> None:
    try:
        target = parse_target(path)
    except S3Error as error:
        assert error.code == "InvalidURI"
    else:
        # Nothing is lost or resolved, such as "..".
        parts = [target.bucket, target.key] if b"/" in path.removeprefix(b"/") else [target.bucket]
        assert "/".join(parts).encode() == unquote_to_bytes(path.removeprefix(b"/"))


@given(st.dictionaries(st.text(), st.text()))
def test_query_survives_a_round_trip(query: dict[str, str]) -> None:
    written = "&".join(
        f"{quote(name, safe='')}={quote(value, safe='')}" for name, value in query.items()
    )
    # A parameter without a name or value looks like one that isn't there.
    assert parse_query(written.encode()) == query


@given(encoded)
def test_any_query_is_read_or_refused(query: bytes) -> None:
    try:
        found = parse_query(query)
    except S3Error as error:
        assert error.code in ("InvalidURI", "InvalidArgument")
    else:
        assert len(found) == len([parameter for parameter in query.split(b"&") if parameter])


@given(
    st.sampled_from(["GET", "HEAD", "PUT", "POST", "DELETE", "PATCH", "OPTIONS", ""]),
    st.builds(Target, st.sampled_from(["", "bucket"]), st.sampled_from(["", "key"])),
    st.dictionaries(
        st.sampled_from(
            [
                "acl",
                "delete",
                "list-type",
                "notification",
                "partNumber",
                "prefix",
                "uploadId",
                "uploads",
                "versionId",
                "x-id",
            ]
        ),
        st.sampled_from(["", "2", "GetObject", "PutObject"]),
    ),
)
def test_operation_understands_every_parameter(
    method: str, target: Target, query: dict[str, str]
) -> None:
    try:
        operation = choose_operation(method, target, query)
    except S3Error as error:
        assert error.code == "NotImplemented"
    else:
        assert {name for name in query if name != "x-id"} <= operation.query
        assert query.get("x-id", operation.name) == operation.name


# JSON


def outcome(body: bytes) -> dict[str, Any] | None:
    try:
        return parse_parameters(body)
    except RequestError as error:
        assert (error.code, error.status) == ("ValidationException", 400)
        return None


@given(st.dictionaries(any_text, json_values))
def test_json_survives_a_round_trip(parameters: dict[str, Any]) -> None:
    expected = {name: value for name, value in parameters.items() if value is not None}
    assert outcome(json.dumps(parameters).encode()) == expected


@given(st.binary() | json_values.map(lambda value: json.dumps(value).encode()))
@example(b"[" * 200_000)
@example(b'{"a":' * 200_000)
@example(b'{"a": ' + b"9" * 200_000 + b"}")
def test_any_body_is_an_object_or_refused(body: bytes) -> None:
    found = outcome(body)
    assert found is None or None not in found.values()


@given(json_values)
def test_text_is_text_that_can_be_stored(value: object) -> None:
    halves = isinstance(value, str) and any("\ud800" <= each <= "\udfff" for each in value)
    try:
        found = text({"Name": value}, "Name")
    except RequestError as error:
        assert (error.code, error.status) == ("ValidationException", 400)
        assert halves or not isinstance(value, str)
    else:
        assert found == value
        assert not halves


@given(st.text(), st.binary())
def test_page_tokens(name: str, other: bytes) -> None:
    assert read_page_token(page_token(name)) == name
    # Any other text is refused, or was made in the same way.
    for token in (name, quote_from_bytes(other), other.decode("latin-1")):
        found = read_page_token(token)
        assert found is None or page_token(found).rstrip("=") == token.rstrip("=")
