"""The image that functions run in: Python, and boto3 because AWS's runtime has it.

The server itself never uses boto3. See "Rules" in CLAUDE.md.
"""

from minicloud import container_image
from minicloud.container_image import Image
from minicloud.functions.errors import as_unavailable

IMAGE = Image(
    name="localhost/minicloud-python3.14:1",
    base="docker.io/library/python:3.14-slim",
    label="minicloud.image=python3.14",
    install=[
        *("pip", "install", "--no-cache-dir", "--root-user-action=ignore"),
        "boto3==1.45.8",
    ],
)


async def build_image(*, update: bool = False) -> bool:
    """Build the image if there is none yet, or to get newer packages.

    Return whether it was built.
    """
    with as_unavailable():
        return await container_image.build(IMAGE, update=update)
