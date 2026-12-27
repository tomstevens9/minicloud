"""Reading manifests, which say what images consist of.

https://github.com/opencontainers/image-spec/blob/v1.1.1/manifest.md
https://github.com/opencontainers/image-spec/blob/v1.1.1/image-index.md
https://distribution.github.io/distribution/spec/manifest-v2-2/
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from minicloud.registry.errors import InvalidManifest
from minicloud.registry.names import is_digest

_IMAGES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
_LISTS = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
# Any text that can be a header. Clients don't agree on more than that.
_MEDIA_TYPE = re.compile(r"[ -~]{1,255}")


@dataclass(frozen=True)
class Contents:
    layers: frozenset[str]
    """The digests of the layers and the configuration, which must be there."""
    images: frozenset[str]
    """The digests of other manifests, if this is a list, such as one for each processor."""
    artifact_media_type: str | None


def read_manifest(content: bytes, media_type: str) -> Contents:
    """Raise InvalidManifest unless this is one of the kinds that images can have."""
    if media_type not in _IMAGES | _LISTS:
        raise InvalidManifest(f"The media type {media_type!a} is not supported.")
    try:
        document = json.loads(content)
    # The last is for deeply nested documents.
    except (ValueError, RecursionError):
        raise InvalidManifest("The manifest is not valid JSON.") from None
    if not isinstance(document, dict) or document.get("schemaVersion") != 2:
        raise InvalidManifest("The manifest must be a JSON object whose schemaVersion is 2.")
    if document.get("mediaType", media_type) != media_type:
        raise InvalidManifest("The manifest's mediaType is not the one in the Content-Type header.")
    # One that could be read as either is dangerous, because clients may disagree about it.
    if media_type in _IMAGES:
        return _read_image(document, unexpected="manifests")
    return _read_list(document, unexpected="layers")


def _read_image(document: Mapping[str, Any], *, unexpected: str) -> Contents:
    _refuse(document, unexpected)
    config = document.get("config")
    if not isinstance(config, dict):
        raise InvalidManifest("The manifest has no config.")
    layers = [layer for layer in _entries(document, "layers") if not _is_elsewhere(layer)]
    artifact = document.get("artifactType") or config.get("mediaType")
    if artifact is not None and not (isinstance(artifact, str) and _MEDIA_TYPE.fullmatch(artifact)):
        raise InvalidManifest("The artifactType and the config's mediaType must be media types.")
    return Contents(
        layers=frozenset(_digest(entry) for entry in [config, *layers]),
        images=frozenset(),
        artifact_media_type=artifact,
    )


def _read_list(document: Mapping[str, Any], *, unexpected: str) -> Contents:
    _refuse(document, unexpected)
    images = frozenset(_digest(entry) for entry in _entries(document, "manifests"))
    return Contents(layers=frozenset(), images=images, artifact_media_type=None)


def _refuse(document: Mapping[str, Any], name: str) -> None:
    if name in document:
        raise InvalidManifest(f"A manifest of this kind can't have {name}.")


def _entries(document: Mapping[str, Any], name: str) -> list[dict[str, Any]]:
    entries = document.get(name)
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise InvalidManifest(f"The manifest's {name} must be a list of objects.")
    return entries


def _digest(entry: Mapping[str, Any]) -> str:
    digest = entry.get("digest")
    if not isinstance(digest, str) or not is_digest(digest):
        raise InvalidManifest("Everything that a manifest lists must have a SHA-256 digest.")
    return digest


def _is_elsewhere(layer: Mapping[str, Any]) -> bool:
    """Layers that may not be copied, such as those of Windows, are fetched from their URLs."""
    media_type = str(layer.get("mediaType"))
    return bool(layer.get("urls")) and ("foreign" in media_type or "nondistributable" in media_type)
