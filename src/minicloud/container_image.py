"""Builds the images that components run containers from."""

import uuid
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass

from minicloud.podman import PodmanUnavailable, podman, remove


@dataclass(frozen=True)
class Image:
    name: str
    """With a number at the end, to be increased whenever an older image would no longer do."""
    base: str
    label: str
    """Tells images of this kind from others, also once they have lost their name."""
    install: Sequence[str]
    """A command that turns a container of the base into what is needed. It has the internet."""


async def build(image: Image, *, update: bool = False) -> bool:
    """Build an image if there is none yet, or to get newer packages.

    Return whether it was built.
    """
    old = await _images(f"reference={image.name}")
    if old and not update:
        return False
    old_base = await _images(f"reference={image.base}")
    # Not `podman build`, which doesn't work in a service that has no login session.
    name = f"minicloud-build-{uuid.uuid4().hex}"
    options = ["--pull=newer", "--network=host", "--cgroups=disabled", f"--name={name}"]
    try:
        await podman("run", *options, image.base, *image.install)
        await podman("commit", "--quiet", f"--change=LABEL {image.label}", name, image.name)
    finally:
        await remove([name])
    # Podman only takes the names away from the old one, and from the image that it was made from
    # if there is a newer one. It can't remove that before the other.
    unnamed = await _images("dangling=true")
    old |= await _images("dangling=true", f"label={image.label}")
    old -= await _images(f"reference={image.name}")
    for unused in [*old, *(old_base & unnamed - old)]:
        # Fails for an image that a container is using. The next update removes that.
        with suppress(PodmanUnavailable):
            await podman("rmi", unused)
    return True


async def require(image: Image, purpose: str) -> None:
    if not await _images(f"reference={image.name}"):
        raise PodmanUnavailable(
            f"the image for {purpose} is missing. Run `python -m minicloud build-runtime`"
        )


async def _images(*filters: str) -> set[str]:
    options = [f"--filter={value}" for value in filters]
    return set((await podman("images", "--quiet", *options)).split())
