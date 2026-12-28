"""The files of volumes.

Each volume has a directory with these files:

    data/       What containers see
    new/        What becomes `data` once it is complete
    backup.tar  What `data` has to be made from, after a backup has been restored

The files belong to users of the containers, so only a container can change them.
"""

import asyncio
import hashlib
import os
from asyncio.subprocess import Process
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from minicloud.podman import (
    PodmanUnavailable,
    absolute,
    mount,
    podman,
    remove,
    run_container,
    start,
)
from minicloud.services.image import IMAGE

DATA = "data"
BACKUP = "backup.tar"
SHARED = "volumes"
_SCRATCH = "scratch"

# Like Docker, a new volume starts with what the image has in its place, and the same owner. Only
# this lets a program that doesn't run as root write to it.
_FILL = """
cd /volume
rm -rf new
mkdir --mode=755 new
if [ -f backup.tar ]; then
    tar --extract --numeric-owner --same-owner --preserve-permissions --file=backup.tar -C new
elif [ -d "/image/$1" ]; then
    cp --archive "/image/$1/." new/
fi
sync -f .
rm -rf data
mv new data
sync .
rm -f backup.tar
# If this were undone by a power cut, the backup would replace what was written since.
sync .
"""


def copy_command(volume: Path) -> list[str] | None:
    """What writes a tar file with the files of a volume. It has to run as the containers do."""
    volume = volume.absolute()
    if (volume / BACKUP).exists():
        # No container has used it since it was restored.
        return ["cat", str(volume / BACKUP)]
    if not (volume / DATA).exists():
        return None
    return ["tar", "--create", "--numeric-owner", "--sparse", f"--directory={volume / DATA}", "."]


def _is_filled(directory: Path) -> bool:
    """Otherwise, make the directory."""
    if (directory / DATA).exists() and not (directory / BACKUP).exists():
        return True
    directory.mkdir(parents=True, exist_ok=True)
    return False


class Volumes:
    def __init__(self, directory: Path, name: str) -> None:
        """`name` tells containers of this server from others."""
        self._directory = directory
        self._name = name
        # Held while something starts or stops to use a volume, and while it is copied.
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def prepare(self) -> None:
        for name in (SHARED, _SCRATCH):
            (self._directory / name).mkdir(exist_ok=True)

    @asynccontextmanager
    async def using(self, names: Iterable[str]) -> AsyncIterator[None]:
        """Keep shared volumes from being copied, or their tasks from changing, until it ends."""
        async with AsyncExitStack() as stack:
            # In the same order for everyone, so that no two wait for each other.
            for name in sorted(names):
                await stack.enter_async_context(self._locks[name])
            yield

    async def shared(self, name: str, image: str, path: str) -> Path:
        """The files of a volume that outlives tasks. The image is for a new one."""
        return await self._make(self._directory / SHARED / name, image, path)

    async def copy(self, name: str) -> Process | None:
        """Start a process that writes a tar file, unless there is nothing to copy."""
        command = copy_command(self._directory / SHARED / name)
        return await start(["unshare", *command]) if command else None

    async def scratch(self, task: str, name: str, image: str, path: str) -> Path:
        return await self._make(self._directory / _SCRATCH / task / name, image, path)

    async def remove_scratch(self, task: str = "") -> None:
        """Of one task, or of all."""
        directory = self._directory / _SCRATCH / task
        if await run_in_threadpool(directory.exists):
            await podman("unshare", "rm", "-rf", absolute(directory))
        await run_in_threadpool(self.prepare)

    async def _make(self, directory: Path, image: str, path: str) -> Path:
        data = directory / DATA
        if await run_in_threadpool(_is_filled, directory):
            return data
        options = [
            *("--network=none", "--log-driver=none", "--pull=never", "--read-only"),
            *("--memory=512m", "--pids-limit=20", "--cap-drop=all"),
            "--cap-add=CHOWN,DAC_OVERRIDE,FOWNER,FSETID",
            f"--mount=type=image,source={image},target=/image",
            mount(directory, "/volume", writable=True),
        ]
        key = hashlib.sha256(os.fsencode(absolute(directory))).hexdigest()[:16]
        name = f"{self._name}-volume-{key}"
        # A server that was killed may have left one at work.
        await remove([name])
        command = [IMAGE.name, "bash", "-euc", _FILL, "bash", path]
        finished = await run_container(name, options, command, b"", 4096)
        if finished.status:
            raise PodmanUnavailable(f"the volume can't be filled: {finished.error}")
        return data
