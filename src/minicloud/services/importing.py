"""Creates a shared volume from a tar file, such as one with the files of a volume of Docker.

The volume gets the file under the name that a restored backup has. Its files are made from that
when a container first uses it, with their owners, which only a container can do.
"""

import fcntl
import os
import shutil
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import IO

from minicloud.services.definitions import check_volume_name
from minicloud.services.errors import InvalidSetting
from minicloud.services.store import DATABASE, Store
from minicloud.services.volumes import BACKUP, SHARED

# Containers have the users and groups below this, as Podman sets them up by default.
_OWNERS = 65536
_WORK = "import-"


def import_volume(directory: Path, name: str, source: Path, min_free: int) -> None:
    """Create the volume, or raise InvalidSetting or OSError and change nothing.

    At least `min_free` bytes are left on the disk, also once the files have been unpacked.
    """
    check_volume_name(name)
    if not (directory / DATABASE).exists():
        raise FileNotFoundError(
            f"{directory.parent} is not a data directory, or this version of the server has not "
            "been started on it"
        )
    if source.exists() and not source.is_file():
        raise InvalidSetting(f"{source} is not a file")
    volume = directory / SHARED / name
    # First, because copying may take a while.
    _check_unused(directory, volume)
    with (
        _locked(directory, fcntl.LOCK_SH),
        tempfile.TemporaryDirectory(prefix=_WORK, dir=directory) as work,
    ):
        new = Path(work) / "volume"
        new.mkdir()
        with source.open("rb") as file, (new / BACKUP).open("w+b") as copy:
            _check_space(file, directory, min_free)
            shutil.copyfileobj(file, copy, 1024 * 1024)
            _check_files(copy)
            copy.flush()
            os.fsync(copy.fileno())
        _flush(new)
        volume.parent.mkdir(exist_ok=True)
        _check_unused(directory, volume)
        # This would fail if there were files in the volume by now.
        new.rename(volume)
        _flush(volume.parent)


def remove_interrupted_imports(directory: Path) -> None:
    """Remove what imports that were killed have left, unless another one is running now."""
    try:
        with _locked(directory, fcntl.LOCK_EX | fcntl.LOCK_NB):
            for work in directory.glob(f"{_WORK}*"):
                shutil.rmtree(work)
    except BlockingIOError:
        # The next start of the server removes them.
        pass


@contextmanager
def _locked(directory: Path, how: int) -> Iterator[None]:
    """Lock the directory itself. Imports share the lock, and it goes when a process is killed."""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, how)
        yield
    finally:
        os.close(descriptor)


def _check_unused(directory: Path, volume: Path) -> None:
    if volume.exists():
        raise InvalidSetting(f"the volume {volume.name} exists already")
    store = Store(directory)
    try:
        # It may be about to create the volume, with other files.
        if service := store.user_of_volume(volume.name):
            raise InvalidSetting(
                f"the service {service} uses this volume. Set its desired count to 0 until the "
                "volume has been imported"
            )
    finally:
        store.close()


def _check_space(file: IO[bytes], directory: Path, min_free: int) -> None:
    # The copy is only removed once everything in it has been unpacked.
    needed = 2 * os.fstat(file.fileno()).st_size
    if shutil.disk_usage(directory).free - needed < min_free:
        raise InvalidSetting(
            f"there is not enough space: the volume needs {needed} bytes until it is first used, "
            f"and {min_free} must stay free for the server"
        )


def _check_files(file: IO[bytes]) -> None:
    """Refuse what couldn't be unpacked, because that would only show when a task starts."""
    file.seek(0)
    try:
        with tarfile.open(fileobj=file, mode="r:") as tar:
            for member in tar:
                _check_member(member)
            end = tar.offset
    except tarfile.TarError as error:
        raise InvalidSetting(f"this is not a complete, uncompressed tar file: {error}") from error
    # Python takes anything that isn't a header for the end, even that of a file that was cut short.
    file.seek(end)
    if file.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
        raise InvalidSetting("the tar file is damaged, or was cut short")


def _check_member(member: tarfile.TarInfo) -> None:
    paths = [member.name, *([member.linkname] if member.islnk() else [])]
    if any(path.startswith("/") or ".." in PurePosixPath(path).parts for path in paths):
        raise InvalidSetting(f"{member.name} in the tar file would be outside the volume")
    if member.ischr() or member.isblk():
        raise InvalidSetting(f"{member.name} in the tar file is a device")
    if not (0 <= member.uid < _OWNERS and 0 <= member.gid < _OWNERS):
        raise InvalidSetting(
            f"{member.name} in the tar file belongs to the user {member.uid} and the group "
            f"{member.gid}, but containers only have those below {_OWNERS}"
        )


def _flush(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
