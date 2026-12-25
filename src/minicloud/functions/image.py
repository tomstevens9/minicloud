"""The image that functions run in: Python, and boto3 because AWS's runtime has it.

The server itself never uses boto3. See "Rules" in CLAUDE.md.
"""

import uuid

from minicloud.functions.errors import FunctionsUnavailable
from minicloud.functions.podman import podman, remove

_BASE = "docker.io/library/python:3.14-slim"
_BOTO3 = "boto3==1.45.8"

# Increase the number whenever an older image would no longer do.
IMAGE = "localhost/minicloud-python3.14:1"


async def has_image() -> bool:
    return bool(await podman("images", "--quiet", "--filter", f"reference={IMAGE}"))


async def build_image(*, update: bool = False) -> bool:
    """Build the image if there is none yet, or to get newer packages.

    Return whether it was built.
    """
    old = (await podman("images", "--quiet", "--filter", f"reference={IMAGE}")).split()
    if old and not update:
        return False
    # Not `podman build`, which doesn't work in a service that has no login session.
    name = f"minicloud-build-{uuid.uuid4().hex}"
    install = ["pip", "install", "--no-cache-dir", "--root-user-action=ignore", _BOTO3]
    options = ["--pull=newer", "--network=host", "--cgroups=disabled", f"--name={name}"]
    try:
        await podman("run", *options, _BASE, *install)
        await podman("commit", "--quiet", name, IMAGE)
    finally:
        await remove([name])
    return True


async def require_image() -> None:
    if not await has_image():
        raise FunctionsUnavailable(
            "the image for functions is missing. Run `python -m minicloud build-runtime`"
        )
