"""The registry protocol at /v2/, request by request. test_image_tools.py uses Docker and Podman.

SPEC.md, milestone 12. Reference:
- https://github.com/opencontainers/distribution-spec/blob/v1.1.1/spec.md
- https://docs.aws.amazon.com/AmazonECR/latest/userguide/registry_auth.html
- https://docs.aws.amazon.com/AmazonECR/latest/userguide/image-push-iam.html
- https://docs.aws.amazon.com/AmazonECR/latest/userguide/repository-policy-examples.html
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest
from image_client import (
    DOCKER_LIST,
    DOCKER_MANIFEST,
    INDEX,
    MANIFEST,
    Image,
    ImageClient,
    Reply,
    digest_of,
    index_of,
    new_image,
    stored_bytes,
)
from mypy_boto3_ecr import ECRClient

if TYPE_CHECKING:
    from conftest import Installation, Server, User

ARN = "arn:aws:ecr:home-1:000000000000:repository"
MIB = 1024 * 1024
MISSING = digest_of(b"missing")

PULL = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
PUSH = [
    "ecr:BatchCheckLayerAvailability",
    "ecr:CompleteLayerUpload",
    "ecr:InitiateLayerUpload",
    "ecr:PutImage",
    "ecr:UploadLayerPart",
]


@pytest.fixture
def images(ecr: ECRClient) -> ImageClient:
    """Pushes and pulls with the admin's permissions."""
    return ImageClient.sign_in(ecr)


def allow(actions: list[str], repository: str) -> list[dict[str, object]]:
    """Statements that let someone sign in, and do this in one repository."""
    return [
        {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
        {"Effect": "Allow", "Action": actions, "Resource": f"{ARN}/{repository}"},
    ]


def wait_until(condition: Callable[[], bool], within_seconds: float = 15) -> None:
    deadline = time.monotonic() + within_seconds
    while not condition():
        assert time.monotonic() < deadline, "it took too long"
        time.sleep(0.1)


# Signing in


def test_signing_in(server: Server, images: ImageClient) -> None:
    assert images.send("GET", "/v2/").status == 200

    refused = ImageClient(server.endpoint_url, None).send("GET", "/v2/")
    assert refused.error() == (401, "UNAUTHORIZED")
    # Without this, Docker and Podman don't send their credentials.
    assert refused.headers["www-authenticate"].startswith("Basic realm=")
    assert refused.headers["docker-distribution-api-version"] == "registry/2.0"


@pytest.mark.parametrize("path", ["/v2/", "a/manifests/b", f"a/blobs/{MISSING}", "a/other"])
def test_wrong_password(server: Server, images: ImageClient, path: str) -> None:
    assert images.credentials
    password = images.credentials.removeprefix("AWS:")
    changed = password[:-6] + ("abcdef" if password[-6:] != "abcdef" else "fedcba")
    for credentials in (
        f"AWS:{changed}",
        f"aws:{password}",
        "AWS:",
        "AWS",
        "",
        "caf\u00e9:\x00",
        # The key itself isn't a password.
        f"{server.access_key_id}:{server.secret_access_key}",
        f"AWS:{server.secret_access_key}",
    ):
        reply = replace(images, credentials=credentials).send("GET", path)
        assert reply.error() == (401, "UNAUTHORIZED")


def test_other_ways_to_sign_in_are_refused(server: Server) -> None:
    nobody = ImageClient(server.endpoint_url, None)
    for header in ("Bearer abc", "Basic", "Basic !!", "nonsense", ""):
        reply = nobody.send("GET", "/v2/", headers={"Authorization": header})
        assert reply.error() == (401, "UNAUTHORIZED")


def test_password_stops_working_with_the_access_key(
    server: Server, user: User, repository: str
) -> None:
    user.set_policy(*allow(PULL, repository))
    images = ImageClient.sign_in(user.ecr())
    assert images.send("GET", "/v2/").status == 200

    server.iam().delete_access_key(UserName=user.name, AccessKeyId=user.access_key_id)

    assert images.send("GET", "/v2/").error() == (401, "UNAUTHORIZED")


def test_password_works_after_a_restart(installation: Installation) -> None:
    with installation.run() as server:
        images = ImageClient.sign_in(server.ecr())
    with installation.run() as server:
        again = replace(images, endpoint_url=server.endpoint_url)
        assert again.send("GET", "/v2/").status == 200


# Permissions


def test_pushing_and_pulling_need_permission(
    images: ImageClient, user: User, repository: str
) -> None:
    image = new_image()
    images.push(repository, image, "latest")
    user.set_policy(*allow(PULL, repository))
    reader = ImageClient.sign_in(user.ecr())

    reader.assert_complete(repository, "latest", image)
    location = images.start_upload(repository)
    layer = digest_of(image.layers[0])
    for reply in (
        reader.send("POST", f"{repository}/blobs/uploads/"),
        # Even for someone who learned where another upload goes
        reader.send("PATCH", location, b"part"),
        reader.finish_upload(location, digest_of(b"")),
        reader.send("GET", location),
        reader.send("DELETE", location),
        reader.put_manifest(repository, "latest", image.manifest),
    ):
        assert reply.error() == (403, "DENIED")

    # The permissions can change while a password is valid.
    user.set_policy(*allow(PUSH, repository))
    other = new_image()
    reader.push(repository, other, "other")
    images.assert_complete(repository, "other", other)
    assert reader.send("GET", f"{repository}/manifests/latest").error() == (403, "DENIED")
    assert reader.send("GET", f"{repository}/blobs/{layer}").error() == (403, "DENIED")


def test_permission_is_for_one_repository(server: Server, user: User, repository: str) -> None:
    other = server.create_repository()
    user.set_policy(*allow([*PULL, *PUSH], repository))
    images = ImageClient.sign_in(user.ecr())
    images.push(repository, new_image(), "latest")

    # Nor does a refusal say whether it exists.
    for name in (other, "missing"):
        assert images.send("POST", f"{name}/blobs/uploads/").error() == (403, "DENIED")
        assert images.send("GET", f"{name}/manifests/latest").error() == (403, "DENIED")
        assert images.send("HEAD", f"{name}/blobs/{MISSING}").status == 403


def test_every_part_of_a_push_needs_its_permission(
    images: ImageClient, user: User, repository: str
) -> None:
    image = new_image()
    for content in (*image.layers, image.config):
        images.push_blob(repository, content)
    location = images.start_upload(repository)
    manifest = f"{repository}/manifests/latest"
    media_type = {"Content-Type": MANIFEST}
    requests: dict[str, Callable[[ImageClient], Reply]] = {
        "ecr:BatchCheckLayerAvailability": lambda client: client.send(
            "HEAD", f"{repository}/blobs/{digest_of(image.config)}"
        ),
        "ecr:InitiateLayerUpload": lambda client: client.send(
            "POST", f"{repository}/blobs/uploads/"
        ),
        "ecr:UploadLayerPart": lambda client: client.send("PATCH", location, b"part"),
        "ecr:CompleteLayerUpload": lambda client: client.finish_upload(
            location, digest_of(b"part")
        ),
        "ecr:PutImage": lambda client: client.send("PUT", manifest, image.manifest, media_type),
    }
    assert sorted(requests) == PUSH
    for action, request_ in requests.items():
        user.set_policy(*allow([other for other in PUSH if other != action], repository))
        client = ImageClient.sign_in(user.ecr())
        assert request_(client).status == 403
        user.set_policy(*allow([action], repository))
        assert request_(client).status in (200, 201, 202)


# Layers


def test_layer_in_one_request(images: ImageClient, repository: str) -> None:
    content = secrets.token_bytes(3 * MIB)
    location = images.start_upload(repository)
    reply = images.finish_upload(location, digest_of(content), content)

    assert reply.status == 201
    assert reply.headers["docker-content-digest"] == digest_of(content)
    got = images.send("GET", reply.headers["location"])
    assert (got.status, got.body) == (200, content)
    assert got.headers["docker-content-digest"] == digest_of(content)
    head = images.send("HEAD", f"{repository}/blobs/{digest_of(content)}")
    assert (head.status, head.headers["content-length"]) == (200, str(len(content)))


def test_layer_in_pieces(images: ImageClient, repository: str) -> None:
    content = secrets.token_bytes(2 * MIB + 7)
    location = images.start_upload(repository)
    # Docker's, which doesn't say how long it is
    reply = images.send("PATCH", location, iter([content[:10], content[10:MIB]]))
    assert (reply.status, reply.headers["range"]) == (202, f"0-{MIB - 1}")
    # One that says where it belongs
    ranged = {"Content-Range": f"{MIB}-{2 * MIB - 1}"}
    reply = images.send("PATCH", reply.headers["location"], content[MIB : 2 * MIB], ranged)
    assert (reply.status, reply.headers["range"]) == (202, f"0-{2 * MIB - 1}")
    status = images.send("GET", reply.headers["location"])
    assert (status.status, status.headers["range"]) == (204, f"0-{2 * MIB - 1}")

    reply = images.finish_upload(status.headers["location"], digest_of(content), content[2 * MIB :])
    assert reply.status == 201
    assert images.send("GET", f"{repository}/blobs/{digest_of(content)}").body == content


def test_pieces_in_the_wrong_order(images: ImageClient, repository: str) -> None:
    content = secrets.token_bytes(300)
    location = images.start_upload(repository)
    assert images.send("PATCH", location, content[:100]).status == 202

    for wrong in ("200-299", "0-99"):
        reply = images.send("PATCH", location, content[200:], {"Content-Range": wrong})
        assert reply.status == 416
    # What was there is still good.
    ranged = {"Content-Range": "100-299"}
    assert images.send("PATCH", location, content[100:], ranged).status == 202
    assert images.finish_upload(location, digest_of(content)).status == 201


def test_layer_that_is_not_what_it_claims(images: ImageClient, repository: str) -> None:
    location = images.start_upload(repository)
    reply = images.finish_upload(location, MISSING, b"something else")
    assert reply.error() == (400, "DIGEST_INVALID")
    assert images.send("HEAD", f"{repository}/blobs/{MISSING}").status == 404

    for digest in ("nonsense", "sha256:abc", MISSING.upper(), "md5:" + "0" * 32):
        reply = images.finish_upload(images.start_upload(repository), digest, b"content")
        assert reply.error() == (400, "DIGEST_INVALID")
    reply = images.send("PUT", images.start_upload(repository), b"content")
    assert reply.error() == (400, "DIGEST_INVALID")


def test_empty_layer(images: ImageClient, repository: str) -> None:
    images.push_blob(repository, b"")
    got = images.send("GET", f"{repository}/blobs/{digest_of(b'')}")
    assert (got.status, got.body) == (200, b"")


def test_unknown_upload(server: Server, images: ImageClient, repository: str) -> None:
    location = images.start_upload(repository)
    other = server.create_repository()
    upload = location.rstrip("/").rpartition("/")[2].partition("?")[0]
    for path in (f"{repository}/blobs/uploads/{uuid.uuid4()}", f"{other}/blobs/uploads/{upload}"):
        for reply in (
            images.send("PATCH", path, b"part"),
            images.finish_upload(path, digest_of(b"")),
            images.send("GET", path),
            images.send("DELETE", path),
        ):
            assert reply.error() == (404, "BLOB_UPLOAD_UNKNOWN")


def test_upload_is_cancelled(images: ImageClient, repository: str) -> None:
    location = images.start_upload(repository)
    images.send("PATCH", location, b"part")

    assert images.send("DELETE", location).status == 204
    assert images.send("PATCH", location, b"part").error() == (404, "BLOB_UPLOAD_UNKNOWN")


def test_mounting_starts_an_upload(server: Server, images: ImageClient, repository: str) -> None:
    """Layers are stored once per repository, so there is nothing to share between two."""
    digest = images.push_blob(repository, b"shared")
    other = server.create_repository()

    reply = images.send("POST", f"{other}/blobs/uploads/?mount={digest}&from={repository}")

    assert reply.status == 202
    assert images.finish_upload(reply.headers["location"], digest, b"shared").status == 201


def test_part_of_a_layer(images: ImageClient, repository: str) -> None:
    content = secrets.token_bytes(1000)
    path = f"{repository}/blobs/{images.push_blob(repository, content)}"

    for header, expected in (
        ("bytes=0-9", content[:10]),
        ("bytes=990-", content[990:]),
        ("bytes=-5", content[-5:]),
    ):
        got = images.send("GET", path, headers={"Range": header})
        assert (got.status, got.body) == (206, expected)
    got = images.send("GET", path, headers={"Range": "bytes=10-19"})
    assert got.headers["content-range"] == "bytes 10-19/1000"
    assert images.send("GET", path, headers={"Range": "bytes=1000-"}).status == 416


# Manifests


@pytest.mark.parametrize("media_type", [MANIFEST, DOCKER_MANIFEST])
def test_manifest_is_kept_as_it_was(images: ImageClient, repository: str, media_type: str) -> None:
    image = replace(new_image(10, 20), media_type=media_type)
    images.push(repository, image, "latest")

    for reference in ("latest", image.digest):
        got = images.send("GET", f"{repository}/manifests/{reference}")
        assert (got.status, got.body) == (200, image.manifest)
        assert got.headers["content-type"] == media_type
        assert got.headers["docker-content-digest"] == image.digest
        head = images.send("HEAD", f"{repository}/manifests/{reference}")
        assert (head.status, head.body) == (200, b"")
        assert head.headers["content-length"] == str(len(image.manifest))
        assert head.headers["docker-content-digest"] == image.digest


def test_answer_to_a_manifest(images: ImageClient, repository: str) -> None:
    image = new_image()
    images.push(repository, image)

    reply = images.put_manifest(repository, "latest", image.manifest)

    assert reply.headers["docker-content-digest"] == image.digest
    assert images.send("GET", reply.headers["location"]).body == image.manifest


def test_manifest_needs_its_layers(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    image = new_image(10, 20)
    images.push_blob(repository, image.config)
    images.push_blob(repository, image.layers[0])

    reply = images.put_manifest(repository, "latest", image.manifest)
    assert reply.error() == (404, "MANIFEST_BLOB_UNKNOWN")
    reply = images.put_manifest(repository, "latest", index_of(image), INDEX)
    assert reply.error() == (404, "MANIFEST_BLOB_UNKNOWN")
    assert ecr.list_images(repositoryName=repository)["imageIds"] == []


def test_invalid_manifest(ecr: ECRClient, images: ImageClient, repository: str) -> None:
    image = new_image()
    images.push(repository, image, "good")
    document: Any = json.loads(image.manifest)

    def changed(**changes: object) -> bytes:
        return json.dumps({**document, **changes}).encode()

    bad_layer = {**document["layers"][0], "digest": "nonsense"}
    cases = [
        (b"", MANIFEST),
        (b"{", MANIFEST),
        (b"[" * 100_000, MANIFEST),
        (b"[]", MANIFEST),
        (b"\xff", MANIFEST),
        (changed(schemaVersion=1), MANIFEST),
        (changed(layers="none"), MANIFEST),
        (changed(layers=[1]), MANIFEST),
        (changed(layers=[bad_layer]), MANIFEST),
        (changed(config=None), MANIFEST),
        # Half of a character, which JSON allows.
        (changed(config={**document["config"], "mediaType": "\ud800"}), MANIFEST),
        (changed(artifactType="\ud800"), MANIFEST),
        # Its own media type is another one.
        (image.manifest, DOCKER_MANIFEST),
        (image.manifest, INDEX),
        (image.manifest, DOCKER_LIST),
        (image.manifest, "application/vnd.docker.distribution.manifest.v1+json"),
        (image.manifest, "application/json"),
    ]
    for body, media_type in cases:
        reply = images.put_manifest(repository, "bad", body, media_type)
        assert reply.error() == (400, "MANIFEST_INVALID")
    reply = images.put_manifest(repository, "bad", b" " * (4 * MIB + 1))
    assert reply.status == 413
    listed = ecr.list_images(repositoryName=repository)["imageIds"]
    assert listed == [{"imageDigest": image.digest, "imageTag": "good"}]


def test_reference(images: ImageClient, repository: str) -> None:
    image = new_image()
    images.push(repository, image, "a", "A.b_c-9", "_", "x" * 128)
    images.assert_complete(repository, "x" * 128, image)

    reply = images.put_manifest(repository, MISSING, image.manifest)
    assert reply.error() == (400, "DIGEST_INVALID")
    for invalid in ("x" * 129, "-a", ".a", "a%20b", "sha256:abc"):
        for reply in (
            images.put_manifest(repository, invalid, image.manifest),
            images.send("GET", f"{repository}/manifests/{invalid}"),
        ):
            assert reply.status in (400, 404)
            assert reply.error()[1] in ("DIGEST_INVALID", "MANIFEST_INVALID", "MANIFEST_UNKNOWN")


def test_repository_must_exist(images: ImageClient) -> None:
    """ECR doesn't create one for the first push."""
    image = new_image()
    for reply in (
        images.send("POST", "missing/blobs/uploads/"),
        images.send("GET", "missing/manifests/latest"),
        images.send("GET", f"missing/blobs/{MISSING}"),
        images.put_manifest("missing", "latest", image.manifest),
    ):
        assert reply.error() == (404, "NAME_UNKNOWN")


def test_unsupported_requests(images: ImageClient, repository: str) -> None:
    image = new_image()
    images.push(repository, image, "latest")
    for method, path in (
        ("DELETE", f"{repository}/manifests/latest"),
        ("DELETE", f"{repository}/blobs/{digest_of(image.config)}"),
        ("GET", f"{repository}/tags/list"),
        ("GET", "_catalog"),
        ("POST", f"{repository}/manifests/latest"),
        ("PUT", "/v2/"),
    ):
        assert images.send(method, path).error() == (405, "UNSUPPORTED")
    images.assert_complete(repository, "latest", image)


def test_what_is_attached_to_an_image_is_found_by_tag(images: ImageClient, repository: str) -> None:
    """Clients do so only if the answer is 404.

    https://github.com/opencontainers/distribution-spec/blob/v1.1.1/spec.md#unavailable-referrers-api
    """
    image = new_image()
    images.push(repository, image, "latest")
    reply = images.send("GET", f"{repository}/referrers/{image.digest}")
    assert reply.error() == (404, "UNSUPPORTED")


# Space


def test_layers_are_stored_once(installation: Installation) -> None:
    shared = secrets.token_bytes(5 * MIB)
    with installation.run() as server:
        images = ImageClient.sign_in(server.ecr())
        repository = server.create_repository()
        for _ in range(3):
            images.push(repository, Image([shared, secrets.token_bytes(100)]), "latest")
        # Also if the client doesn't ask first
        images.push_blob(repository, shared)

        assert 5 * MIB < stored_bytes(installation.data_dir) < 6 * MIB


def test_deleting_an_image_frees_its_space(installation: Installation) -> None:
    """But not layers that another image uses."""
    shared = secrets.token_bytes(3 * MIB)
    first, second = (Image([shared, secrets.token_bytes(5 * MIB)]) for _ in range(2))
    with installation.run(unused_layer_delay=1) as server:
        ecr, repository = server.ecr(), server.create_repository()
        images = ImageClient.sign_in(ecr)
        images.push(repository, first, "first")
        images.push(repository, second, "second")
        assert stored_bytes(installation.data_dir) > 13 * MIB

        ecr.batch_delete_image(repositoryName=repository, imageIds=[{"imageTag": "first"}])
        wait_until(lambda: stored_bytes(installation.data_dir) < 9 * MIB)
        time.sleep(2)
        images.assert_complete(repository, "second", second)
        assert images.send("HEAD", f"{repository}/blobs/{digest_of(first.config)}").status == 404
        # It can come back.
        images.push(repository, first, "first")
        images.assert_complete(repository, "first", first)

        ecr.delete_repository(repositoryName=repository, force=True)
        wait_until(lambda: stored_bytes(installation.data_dir) < MIB)


def test_layers_stay_while_a_push_may_need_them(installation: Installation) -> None:
    image = new_image(MIB, 100)
    with installation.run(unused_layer_delay=3) as server:
        ecr, repository = server.ecr(), server.create_repository()
        images = ImageClient.sign_in(ecr)
        images.push(repository, image, "first")
        time.sleep(3)
        # Another push finds the layer, and so doesn't send it.
        path = f"{repository}/blobs/{digest_of(image.layers[0])}"
        assert images.send("HEAD", path).status == 200
        ecr.batch_delete_image(repositoryName=repository, imageIds=[{"imageTag": "first"}])

        # It is still busy with another layer for longer than the delay.
        location = images.start_upload(repository)
        for _ in range(8):
            assert images.send("PATCH", location, b"more").status == 202
            time.sleep(0.5)
        last = b"more" * 8
        assert images.finish_upload(location, digest_of(last)).status == 201
        other = Image([image.layers[0], last])
        images.push_blob(repository, other.config)
        assert images.put_manifest(repository, "second", other.manifest).status == 201
        images.assert_complete(repository, "second", other)


def test_interrupted_upload_leaves_nothing(installation: Installation) -> None:
    image = new_image(8 * MIB)
    layer = image.layers[0]
    with installation.run(unused_layer_delay=1) as server:
        ecr, repository = server.ecr(), server.create_repository()
        images = ImageClient.sign_in(ecr)
        assert images.credentials
        location = urlsplit(images.start_upload(repository))
        token = base64.b64encode(images.credentials.encode()).decode()
        address = urlsplit(server.endpoint_url)
        with socket.create_connection((address.hostname, address.port)) as connection:
            head = f"PATCH {location.path}?{location.query} HTTP/1.1\r\nHost: {address.netloc}\r\n"
            head += f"Authorization: Basic {token}\r\nContent-Length: {len(layer)}\r\n\r\n"
            connection.sendall(head.encode() + layer[: 5 * MIB])
            wait_until(lambda: stored_bytes(installation.data_dir) > 3 * MIB)

        assert images.send("HEAD", f"{repository}/blobs/{digest_of(layer)}").status == 404
        assert ecr.list_images(repositoryName=repository)["imageIds"] == []
        wait_until(lambda: stored_bytes(installation.data_dir) < MIB)

        # It can be repeated.
        images.push(repository, image, "latest")
        images.assert_complete(repository, "latest", image)


def test_push_without_enough_space(installation: Installation) -> None:
    kept, image = new_image(), new_image(20 * MIB)
    with installation.run() as server:
        repository = server.create_repository()
        ImageClient.sign_in(server.ecr()).push(repository, kept, "kept")
    before = stored_bytes(installation.data_dir)

    with installation.run(min_free_mib=shutil.disk_usage("/").total // MIB + 1) as server:
        images = replace(ImageClient.sign_in(server.ecr()), endpoint_url=server.endpoint_url)
        reply = images.send("POST", f"{repository}/blobs/uploads/")
        assert reply.error() == (403, "DENIED")
        assert "space" in reply.body.decode()
        # Pulling and deleting still work.
        images.assert_complete(repository, "kept", kept)
        server.ecr().batch_delete_image(repositoryName=repository, imageIds=[{"imageTag": "kept"}])
        assert server.ecr().list_images(repositoryName=repository)["imageIds"] == []

    # There is room for the start of it, but not for all.
    free = shutil.disk_usage(installation.data_dir).free // MIB
    with installation.run(min_free_mib=free - 10, unused_layer_delay=1) as server:
        images = ImageClient.sign_in(server.ecr())
        location = images.start_upload(repository)
        reply = images.finish_upload(location, digest_of(image.layers[0]), image.layers[0])
        assert reply.error() == (403, "DENIED")
        wait_until(lambda: stored_bytes(installation.data_dir) < before + MIB)


@pytest.mark.parametrize("size", [100, 3 * MIB])
def test_space_runs_out_during_an_upload(installation: Installation, size: int) -> None:
    """Something else uses it up. The answer says so, however much of the layer is left to read."""
    free = shutil.disk_usage(installation.data_dir.parent).free // MIB
    content = secrets.token_bytes(size)
    other = installation.data_dir.parent / "other"
    with installation.run(min_free_mib=free - 200) as server:
        images = ImageClient.sign_in(server.ecr())
        repository = server.create_repository()
        location = images.start_upload(repository)
        with other.open("wb") as file:
            os.posix_fallocate(file.fileno(), 0, 400 * MIB)
        try:
            reply = images.finish_upload(location, digest_of(content), content)
        finally:
            other.unlink()
        assert reply.error() == (403, "DENIED")
        assert "space" in reply.body.decode()
        assert images.send("GET", location).error() == (404, "BLOB_UPLOAD_UNKNOWN")
        # There is space again.
        images.push(repository, new_image(size), "latest")


# Durability


def test_images_survive_a_kill_and_a_backup(installation: Installation, tmp_path: Path) -> None:
    image, deleted = new_image(2 * MIB, 10), new_image()
    with installation.run() as server:
        repository = server.create_repository()
        images = ImageClient.sign_in(server.ecr())
        images.push(repository, deleted, "deleted")
        server.ecr().batch_delete_image(
            repositoryName=repository, imageIds=[{"imageTag": "deleted"}]
        )
        images.push(repository, image, "latest")
        server.kill()

    backup, copy = tmp_path / "backup", tmp_path / "copy"
    command = [sys.executable, "-m", "minicloud"]
    with installation.run() as server:
        images = ImageClient.sign_in(server.ecr())
        images.assert_complete(repository, "latest", image)
        subprocess.run(
            [*command, "backup", "--data-dir", str(installation.data_dir), str(backup)], check=True
        )
        server.ecr().delete_repository(repositoryName=repository, force=True)
    subprocess.run([*command, "restore", "--data-dir", str(copy), str(backup)], check=True)
    with type(installation)(copy, tmp_path / "copy.log").run() as server:
        ImageClient.sign_in(server.ecr()).assert_complete(repository, "latest", image)
        [found] = server.ecr().describe_images(repositoryName=repository)["imageDetails"]
        assert found["imageTags"] == ["latest"]


def test_passwords_are_not_logged(installation: Installation) -> None:
    with installation.run() as server:
        images = ImageClient.sign_in(server.ecr())
        images.push(server.create_repository(), new_image(), "latest")
        images.send("GET", "missing/manifests/latest")
        log = server.log_path.read_text()
    assert images.credentials
    assert "NAME_UNKNOWN" in log
    assert images.credentials.removeprefix("AWS:") not in log
    assert base64.b64encode(images.credentials.encode()).decode() not in log
