"""The image for what this component runs in containers of its own.

They hold the network of a task, and fill volumes. Python's image has all that they need.
"""

from minicloud import container_image
from minicloud.container_image import Image
from minicloud.podman import PodmanUnavailable
from minicloud.services.errors import ServicesUnavailable

IMAGE = Image(
    name="localhost/minicloud-task:1",
    base="docker.io/library/python:3.14-slim",
    label="minicloud.image=task",
    install=["true"],
)


async def build_image(*, update: bool = False) -> bool:
    """Build the image if there is none yet, or to get newer packages.

    Return whether it was built.
    """
    try:
        return await container_image.build(IMAGE, update=update)
    except PodmanUnavailable as error:
        raise ServicesUnavailable(str(error)) from error
