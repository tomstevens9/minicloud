"""The image that functions run in: Python, and boto3 because AWS's runtime has it.

The server itself never uses boto3. See "Rules" in CLAUDE.md.
"""

import uuid
from contextlib import suppress

from minicloud.functions.errors import FunctionsUnavailable
from minicloud.functions.podman import podman, remove

_BASE = "docker.io/library/python:3.14-slim"
_BOTO3 = "boto3==1.45.8"

# Increase the number whenever an older image would no longer do.
IMAGE = "localhost/minicloud-python3.14:1"
_LABEL = "minicloud.image=python3.14"


async def build_image(*, update: bool = False) -> bool:
    """Build the image if there is none yet, or to get newer packages.

    Return whether it was built.
    """
    old = await _images(f"reference={IMAGE}")
    if old and not update:
        return False
    old_base = await _images(f"reference={_BASE}")
    # Not `podman build`, which doesn't work in a service that has no login session.
    name = f"minicloud-build-{uuid.uuid4().hex}"
    install = ["pip", "install", "--no-cache-dir", "--root-user-action=ignore", _BOTO3]
    options = ["--pull=newer", "--network=host", "--cgroups=disabled", f"--name={name}"]
    try:
        await podman("run", *options, _BASE, *install)
        await podman("commit", "--quiet", f"--change=LABEL {_LABEL}", name, IMAGE)
    finally:
        await remove([name])
    # Podman only takes the names away from the old one, and from the Python image that it was made
    # from if there is a newer one. It can't remove that before the other.
    unnamed = await _images("dangling=true")
    old |= await _images("dangling=true", f"label={_LABEL}")
    old -= await _images(f"reference={IMAGE}")
    for image in [*old, *(old_base & unnamed - old)]:
        # Fails for an image that a function is using. The next update removes that.
        with suppress(FunctionsUnavailable):
            await podman("rmi", image)
    return True


async def _images(*filters: str) -> set[str]:
    options = [f"--filter={value}" for value in filters]
    return set((await podman("images", "--quiet", *options)).split())


async def require_image() -> None:
    if not await _images(f"reference={IMAGE}"):
        raise FunctionsUnavailable(
            "the image for functions is missing. Run `python -m minicloud build-runtime`"
        )
