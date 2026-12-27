"""A minimal client of the registry protocol, for requests that Docker and Podman don't let a test
control. test_image_tools.py uses the real ones.

https://github.com/opencontainers/distribution-spec/blob/v1.1.1/spec.md
https://github.com/opencontainers/image-spec/blob/v1.1.1/manifest.md
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from http.client import HTTPConnection
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, urlsplit

from mypy_boto3_ecr import ECRClient

MANIFEST = "application/vnd.oci.image.manifest.v1+json"
INDEX = "application/vnd.oci.image.index.v1+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
_CONFIG = "application/vnd.oci.image.config.v1+json"
_LAYER = "application/vnd.oci.image.layer.v1.tar"


def digest_of(content: bytes) -> str:
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


@dataclass(frozen=True)
class Image:
    layers: Sequence[bytes]
    config: bytes = field(default_factory=lambda: json.dumps({"id": secrets.token_hex(8)}).encode())
    media_type: str = MANIFEST

    @property
    def manifest(self) -> bytes:
        def describe(media_type: str, content: bytes) -> dict[str, object]:
            return {"mediaType": media_type, "digest": digest_of(content), "size": len(content)}

        document = {
            "schemaVersion": 2,
            "mediaType": self.media_type,
            "config": describe(_CONFIG, self.config),
            "layers": [describe(_LAYER, layer) for layer in self.layers],
        }
        # The registry must keep every byte, and so the spaces too.
        return json.dumps(document, indent=3).encode()

    @property
    def digest(self) -> str:
        return digest_of(self.manifest)


def new_image(*sizes: int) -> Image:
    """An image that is like no other, with layers of these sizes."""
    return Image([secrets.token_bytes(size) for size in sizes or (1000,)])


def index_of(*images: Image) -> bytes:
    """A manifest that lists images, such as those for several processors."""
    manifests = [
        {"mediaType": image.media_type, "digest": image.digest, "size": len(image.manifest)}
        for image in images
    ]
    return json.dumps({"schemaVersion": 2, "mediaType": INDEX, "manifests": manifests}).encode()


def stored_bytes(directory: Path) -> int:
    """How much space the files in a directory take up, which a server may be changing."""
    total = 0
    for path in directory.rglob("*"):
        with suppress(FileNotFoundError):
            total += path.stat().st_size if path.is_file() else 0
    return total


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Mapping[str, str]
    """By their names in lower case."""
    body: bytes

    def error(self) -> tuple[int, str]:
        """The status and the code of the first error."""
        return self.status, json.loads(self.body)["errors"][0]["code"]


@dataclass(frozen=True)
class ImageClient:
    endpoint_url: str
    credentials: str | None
    """`user:password`"""

    @classmethod
    def sign_in(cls, ecr: ECRClient) -> ImageClient:
        """A client with the permissions of whoever a boto3 client is signed in as."""
        [found] = ecr.get_authorization_token()["authorizationData"]
        return cls(found["proxyEndpoint"], base64.b64decode(found["authorizationToken"]).decode())

    def send(
        self,
        method: str,
        path: str,
        body: bytes | Iterable[bytes] | None = None,
        headers: Mapping[str, str] = MappingProxyType({}),
    ) -> Reply:
        """`path` starts after /v2/, unless it is absolute, as in a Location header."""
        address = urlsplit(self.endpoint_url)
        path = path.removeprefix(self.endpoint_url)
        given = dict(headers)
        if self.credentials is not None:
            given["Authorization"] = f"Basic {base64.b64encode(self.credentials.encode()).decode()}"
        connection = HTTPConnection(address.hostname or "", address.port, timeout=30)
        try:
            connection.request(method, path if path[:1] == "/" else f"/v2/{path}", body, given)
            response = connection.getresponse()
            found = {name.lower(): value for name, value in response.getheaders()}
            return Reply(response.status, found, response.read())
        finally:
            connection.close()

    def start_upload(self, repository: str) -> str:
        """Where to send a layer."""
        reply = self.send("POST", f"{repository}/blobs/uploads/")
        assert reply.status == 202, reply
        return reply.headers["location"]

    def finish_upload(self, location: str, digest: str, body: bytes = b"") -> Reply:
        mark = "&" if "?" in location else "?"
        return self.send("PUT", f"{location}{mark}digest={quote(digest)}", body)

    def push_blob(self, repository: str, content: bytes) -> str:
        digest = digest_of(content)
        reply = self.finish_upload(self.start_upload(repository), digest, content)
        assert reply.status == 201, reply
        return digest

    def put_manifest(
        self, repository: str, reference: str, manifest: bytes, media_type: str = MANIFEST
    ) -> Reply:
        return self.send(
            "PUT", f"{repository}/manifests/{reference}", manifest, {"Content-Type": media_type}
        )

    def push(self, repository: str, image: Image, *tags: str) -> str:
        """Push an image as Docker does: only the layers that the registry doesn't have yet.

        Return its digest. Without a tag, it is pushed by that.
        """
        for content in (*image.layers, image.config):
            if self.send("HEAD", f"{repository}/blobs/{digest_of(content)}").status == 404:
                self.push_blob(repository, content)
        for reference in tags or (image.digest,):
            reply = self.put_manifest(repository, reference, image.manifest, image.media_type)
            assert reply.status == 201, reply
        return image.digest

    def assert_complete(self, repository: str, reference: str, image: Image) -> None:
        """Pull an image, and compare every byte."""
        got = self.send("GET", f"{repository}/manifests/{reference}")
        assert (got.status, got.body) == (200, image.manifest)
        document: Any = json.loads(got.body)
        for entry, content in zip(
            [*document["layers"], document["config"]], [*image.layers, image.config], strict=True
        ):
            blob = self.send("GET", f"{repository}/blobs/{entry['digest']}")
            assert blob.status == 200
            assert blob.body == content
