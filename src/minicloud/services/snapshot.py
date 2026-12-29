"""What a backup contains of this component, and how to remove a volume.

Both work whether or not a server is running, and in a process of their own.
"""

import asyncio
import fcntl
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from minicloud.database import copy_database
from minicloud.live_copy import Output, ask_for_copy
from minicloud.podman import act_as_container
from minicloud.services import schema
from minicloud.services.errors import InvalidSetting
from minicloud.services.store import DATABASE, Store
from minicloud.services.volumes import BACKUP, SHARED, copy_command
from minicloud.verification import Findings, check_archive, checked_database

_LOCK = "lock"
# How long to wait for a server that is starting or stopping.
_PATIENCE = 300


class FilesLock:
    """Held by whoever decides when the files of volumes change: the server, or a backup."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / _LOCK
        self._file: IO[bytes] | None = None

    def take(self) -> bool:
        """Return whether nobody else has it."""
        if self._file is None:
            self._file = self._path.open("ab")
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def release(self) -> None:
        if self._file:
            self._file.close()
            self._file = None


@contextmanager
def snapshot(
    directory: Path, scratch: Path, min_free: int
) -> Iterator[dict[str, tuple[Path, int]]]:
    """Files that belong together, by their name in the directory, with their sizes.

    They stay as they are until the block ends. `scratch` is an empty directory to work in, and
    has a copy of every shared volume afterwards. At least `min_free` bytes are left on its disk.
    Raises FileNotFoundError if there is no data.
    """
    copy = scratch / DATABASE
    copy_database(directory / DATABASE, copy)
    files = {DATABASE: (copy, copy.stat().st_size)}
    for volume in sorted((directory / SHARED).glob("*")):
        target = scratch / f"{volume.name}.tar"
        if _copy_volume(directory, volume, target, min_free):
            files[f"{SHARED}/{volume.name}/{BACKUP}"] = (target, target.stat().st_size)
    yield files


def _copy_volume(directory: Path, volume: Path, target: Path, min_free: int) -> bool:
    """Return whether the volume still exists, and has files."""
    lock = FilesLock(directory)
    deadline = time.monotonic() + _PATIENCE
    try:
        while time.monotonic() < deadline:
            command = copy_command(volume)
            if command is None:
                return False
            with target.open("wb") as file:
                output = Output(file, target, min_free)
                if lock.take():
                    _copy_files(command, output, target.parent / "podman")
                    return True
                if _ask_server(directory, volume.name, output):
                    return True
            time.sleep(0.5)
    finally:
        lock.release()
    raise TimeoutError(
        f"the volume {volume.name} can't be copied. Either the server was starting or stopping "
        "the whole time, or its log says what went wrong"
    )


def _ask_server(directory: Path, name: str, output: Output) -> bool:
    try:
        return ask_for_copy(directory, name, output.write)
    except (ConnectionError, FileNotFoundError):
        # The server is just starting or stopping.
        return False


def _copy_files(command: list[str], output: Output, storage: Path) -> None:
    status = asyncio.run(act_as_container(command, storage, output.write))
    if status:
        raise OSError(f"copying the files of a volume failed with status {status}")


def remove_volume(directory: Path, name: str) -> None:
    """Remove a shared volume and its files.

    Raises InvalidSetting if a service uses it, and FileNotFoundError if there is none.
    """
    volume = directory / SHARED / name
    if Path(name).name != name or not volume.is_dir():
        raise FileNotFoundError(f"there is no volume {name}")
    store = Store(directory)
    try:
        if service := store.user_of_volume(name):
            raise InvalidSetting(
                f"the service {service} uses the volume. Delete the service, or set its desired "
                "count to 0"
            )
    finally:
        store.close()
    # A task that is just stopping goes on with the files, but no new one can find them.
    removed = Path(tempfile.mkdtemp(prefix="removed-", dir=directory))
    volume.rename(removed / "volume")
    command = ["rm", "-rf", str(removed.absolute() / "volume")]
    if asyncio.run(act_as_container(command, removed / "podman")):
        raise OSError(f"some files are left in {removed}")
    shutil.rmtree(removed)


def verify(directory: Path, findings: Findings) -> None:
    """Check what a backup of this component was restored to.

    This only checks that the archive of each shared volume can be read, not what is in its files.
    """
    with checked_database(directory / DATABASE, schema.STEPS, findings):
        pass
    for volume in sorted((directory / SHARED).glob("*")):
        findings.checked["archives of volumes"] += 1
        check_archive(volume / BACKUP, f"the volume {volume.name}", findings)
