"""Properties of manifests, and of pushing and pulling through the gateway."""

import base64
import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import pytest
from fuzzing import ADMIN, Answer, Client, given, json_values, make_client, usually
from hypothesis import example
from hypothesis import strategies as st

from minicloud.gateway import registry_token
from minicloud.registry import InvalidManifest
from minicloud.registry.manifests import read_manifest

IMAGE = "application/vnd.oci.image.manifest.v1+json"
DOCKER_IMAGE = "application/vnd.docker.distribution.manifest.v2+json"
LIST = "application/vnd.oci.image.index.v1+json"
media_types = st.sampled_from([IMAGE, DOCKER_IMAGE, LIST])


def digest_of(content: bytes) -> str:
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


EMPTY = {"schemaVersion": 2, "config": {"digest": digest_of(b"")}, "layers": []}
digests = st.binary(max_size=2).map(digest_of)
entries = st.fixed_dictionaries(
    {"digest": digests},
    optional={
        "mediaType": st.sampled_from([IMAGE, "application/vnd.docker.image.rootfs.foreign.diff"]),
        "urls": st.lists(st.just("https://example.com"), max_size=1),
        "size": st.integers(),
    },
)
# Each part is usually right.
nearly = st.fixed_dictionaries(
    {
        "schemaVersion": usually(st.just(2), json_values),
        "config": usually(entries, json_values),
        "layers": usually(st.lists(entries, max_size=3), json_values),
    },
    optional={
        "mediaType": usually(media_types, json_values),
        "manifests": usually(st.lists(entries, max_size=3), json_values),
        "artifactType": usually(st.just("text/plain"), json_values),
    },
)
lists = st.fixed_dictionaries(
    {"schemaVersion": st.just(2), "manifests": st.lists(entries | json_values, max_size=3)},
    optional={"mediaType": media_types, "layers": json_values},
)


def is_foreign(entry: dict[str, Any]) -> bool:
    return bool(entry.get("urls")) and "foreign" in entry.get("mediaType", "")


@given(nearly | lists | json_values, media_types)
@example(EMPTY, IMAGE)
@example({**EMPTY, "manifests": []}, IMAGE)
@example({"schemaVersion": 2, "layers": [], "manifests": []}, LIST)
def test_manifest_is_understood_or_refused(document: Any, media_type: str) -> None:
    try:
        contents = read_manifest(json.dumps(document).encode(), media_type)
    except InvalidManifest:
        return
    assert document["schemaVersion"] == 2
    assert document.get("mediaType", media_type) == media_type
    if media_type == LIST:
        assert "layers" not in document
        assert contents.images == {entry["digest"] for entry in document["manifests"]}
        assert not contents.layers
    else:
        assert "manifests" not in document
        needed = [entry for entry in document["layers"] if not is_foreign(entry)]
        assert contents.layers == {entry["digest"] for entry in [document["config"], *needed]}
        assert not contents.images


@given(st.binary() | st.text().map(str.encode), media_types | st.text())
@example(b"[" * 100_000, IMAGE)
def test_any_other_manifest_is_refused(content: bytes, media_type: str) -> None:
    with pytest.raises(InvalidManifest):
        read_manifest(content, media_type)


# Through the gateway


@pytest.fixture(scope="module")
def client() -> Iterator[Client]:
    with make_client() as client:
        answer = client.call(
            "ecr",
            "AmazonEC2ContainerRegistry_V20150921.CreateRepository",
            {"repositoryName": "app"},
        )
        assert answer.status == 200
        yield client


def send(
    client: Client,
    method: str,
    path: str,
    body: bytes = b"",
    query: str = "",
    headers: dict[str, str] | None = None,
) -> Answer:
    password, _ = registry_token.issue(ADMIN, datetime.now(UTC))
    credentials = base64.b64encode(f"AWS:{password}".encode()).decode()
    basic = {"Authorization": f"Basic {credentials}", "Content-Length": str(len(body))}
    return client.send_unsigned(method, path, query, body, headers=basic | (headers or {}))


@given(st.lists(st.binary(max_size=50), max_size=4), st.integers(0, 150), st.integers(0, 150))
def test_layer_in_parts_can_be_read_in_parts(
    client: Client, parts: list[bytes], first: int, last: int
) -> None:
    started = send(client, "POST", "/v2/app/blobs/uploads/")
    assert started.status == 202
    upload = started.headers["location"]
    content = b""
    for part in parts:
        # One that starts anywhere else is refused, and changes nothing.
        for wrong in {len(content) + 1, max(0, len(content) - 1), first} - {len(content)}:
            position = {"Content-Range": f"{wrong}-{wrong + 9}"}
            refused = send(client, "PATCH", upload, b"0123456789", headers=position)
            assert refused.status == 416
            assert refused.headers["range"] == f"0-{max(0, len(content) - 1)}"
        end = len(content) + len(part)
        position = {"Content-Range": f"{len(content)}-{end - 1}"} if part else {}
        accepted = send(client, "PATCH", upload, part, headers=position)
        assert accepted.status == 202
        content += part
        assert accepted.headers["range"] == f"0-{max(0, end - 1)}"
    digest = digest_of(content)
    assert send(client, "PUT", upload, query=f"digest={digest}").status == 201

    whole = send(client, "GET", f"/v2/app/blobs/{digest}")
    assert (whole.status, whole.body) == (200, content)
    wanted = {"Range": f"bytes={first}-{last}"}
    answer = send(client, "GET", f"/v2/app/blobs/{digest}", headers=wanted)
    if last < first:
        assert (answer.status, answer.body) == (200, content)
    elif first >= len(content):
        assert answer.status == 416
    else:
        assert (answer.status, answer.body) == (206, content[first : last + 1])
        assert answer.headers["content-length"] == str(len(answer.body))


@given(st.binary(max_size=20), st.binary(max_size=20))
def test_layer_with_another_digest_is_refused(client: Client, content: bytes, other: bytes) -> None:
    upload = send(client, "POST", "/v2/app/blobs/uploads/").headers["location"]
    digest = digest_of(other)
    answer = send(client, "PUT", upload, content, query=f"digest={digest}")
    if content == other:
        assert answer.status == 201
    else:
        assert (answer.status, answer.json()["errors"][0]["code"]) == (400, "DIGEST_INVALID")
        # The upload has ended.
        assert send(client, "GET", upload).status == 404


@given(st.data())
def test_manifest_is_returned_as_it_was(client: Client, data: st.DataObject) -> None:
    layer = data.draw(st.binary(max_size=20))
    upload = send(client, "POST", "/v2/app/blobs/uploads/").headers["location"]
    send(client, "PUT", upload, layer, query=f"digest={digest_of(layer)}")
    document = data.draw(st.dictionaries(st.sampled_from(["annotations", "x"]), json_values))
    document |= {"schemaVersion": 2, "config": {"digest": digest_of(layer)}, "layers": []}
    content = json.dumps(document, indent=data.draw(st.none() | st.integers(0, 3))).encode()

    pushed = send(client, "PUT", "/v2/app/manifests/tag", content, headers={"Content-Type": IMAGE})
    assert (pushed.status, pushed.headers["docker-content-digest"]) == (201, digest_of(content))
    for reference in ("tag", digest_of(content)):
        pulled = send(client, "GET", f"/v2/app/manifests/{reference}")
        assert (pulled.status, pulled.body) == (200, content)
        assert pulled.headers["content-type"] == IMAGE


paths = st.lists(
    st.sampled_from(["app", "blobs", "uploads", "manifests", "tag", "..", "", "sha256:0", "tags"])
    | st.binary(max_size=4).map(lambda part: quote(part, safe="")),
    max_size=5,
).map("/".join)


@given(
    st.sampled_from(["GET", "HEAD", "PUT", "POST", "PATCH", "DELETE"]),
    paths,
    st.binary(max_size=20),
    st.sampled_from(["", "digest=x", "digest=%ff", "digest=a&digest=b", "mount=a&from=b"]),
    st.dictionaries(
        st.sampled_from(["Range", "Content-Range", "Content-Type"]),
        st.sampled_from(["bytes=5-", "0-1", "9-1", "bytes 0-1/2", IMAGE, "", "\u00e9"]),
    ),
)
def test_any_request_gets_an_answer(
    client: Client, method: str, path: str, body: bytes, query: str, headers: dict[str, str]
) -> None:
    answer = send(client, method, f"/v2/{path}", body, query, headers)
    assert answer.status < 500, answer
    if answer.status >= 400:
        [error] = answer.json()["errors"]
        assert error.keys() == {"code", "message"}


@given(st.text(), st.text() | st.binary().map(lambda raw: base64.b64encode(raw).decode()))
def test_no_other_password_works(client: Client, user: str, password: str) -> None:
    credentials = base64.b64encode(f"{user}:{password}".encode()).decode()
    for value in (f"Basic {credentials}", f"Basic {quote(password)}", quote(password)):
        answer = client.send_unsigned("GET", "/v2/", "", b"", headers={"Authorization": value})
        assert answer.status == 401
