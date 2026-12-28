"""Copies a data directory to one file, and back.

The file is a tar archive. Its last member lists the SHA-256 of all the others, so an archive that
was cut short or changed is recognised. Each component says which files it needs to have copied.
"""

import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, suppress
from io import BytesIO
from pathlib import Path
from typing import IO

type Snapshot = Callable[[Path, Path], AbstractContextManager[Mapping[str, tuple[Path, int]]]]
"""Given a component's directory and an empty one to work in, says which files to copy."""

_MANIFEST = "manifest.json"
_FORMAT = 1
_CHUNK = 1024 * 1024

# Everything is put here first. Its presence shows that a restore didn't finish.
_UNFINISHED = "unfinished-restore"


class BackupError(Exception):
    """The message is meant for the person running the command."""


class _HashingReader:
    """Works out the checksum of a file while it is being copied."""

    def __init__(self, file: IO[bytes]) -> None:
        self._file = file
        self._sha256 = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self._file.read(size)
        self._sha256.update(data)
        return data

    def checksum(self) -> str:
        return self._sha256.hexdigest()


def back_up(
    data_dir: Path, target: Path, components: Mapping[str, Snapshot], min_free: int = 0
) -> None:
    """Write a backup. It appears under its name only when it is complete.

    If it is on the same disk as the data, at least `min_free` bytes of that are left free.
    """
    if os.path.lexists(target):
        raise BackupError(f"{target} already exists")
    with tempfile.TemporaryDirectory(prefix=f".{target.name}.", dir=target.parent) as work:
        archive = Path(work) / "archive"
        with archive.open("xb") as file, ExitStack() as snapshots:
            try:
                files: dict[str, tuple[Path, int]] = {}
                for component, snapshot in components.items():
                    scratch = Path(work) / component
                    scratch.mkdir()
                    found = snapshots.enter_context(snapshot(data_dir / component, scratch))
                    files |= {f"{component}/{name}": source for name, source in found.items()}
                if data_dir.stat().st_dev != target.parent.stat().st_dev:
                    min_free = 0
                _write_archive(file, files, min_free)
            except FileNotFoundError as error:
                raise BackupError(
                    f"{error.filename} is missing. Either {data_dir} is not a data "
                    "directory, or this version of the server has not been started on it"
                ) from error
            file.flush()
            os.fsync(file.fileno())
        try:
            # Unlike renaming, this never replaces a file.
            target.hardlink_to(archive)
        except FileExistsError:
            raise BackupError(f"{target} already exists") from None
    _flush_directory(target.parent)


def restore(data_dir: Path, source: Path) -> None:
    """Fill an empty or missing data directory from a backup. If this fails, it stays empty."""
    created = not data_dir.exists()
    if not created and any(data_dir.iterdir()):
        raise BackupError(f"{data_dir} is not empty")
    with source.open("rb") as file:
        unfinished = data_dir / _UNFINISHED
        try:
            unfinished.mkdir(parents=True)
        except FileExistsError:
            raise BackupError(f"something else is restoring to {data_dir}") from None
        # Only what is listed here is removed if this fails. Anything else belongs to a server or
        # person that began to use the directory in the meantime.
        ours = [unfinished]
        try:
            if any(path != unfinished for path in data_dir.iterdir()):
                raise BackupError(f"{data_dir} is not empty")
            try:
                with tarfile.open(fileobj=file, mode="r:") as tar:
                    _extract(tar, unfinished)
            except (tarfile.TarError, EOFError) as error:
                raise _damaged() from error
            # Everything must be on the disk before the directory looks complete.
            for directory, _, _ in os.walk(unfinished):
                _flush_directory(Path(directory))
            for path in list(unfinished.iterdir()):
                ours.append(path.rename(data_dir / path.name))
            _flush_directory(data_dir)
            unfinished.rmdir()
            _flush_directory(data_dir)
        except BaseException:
            # The marker goes last, so that a server can't start on what is left.
            for path in reversed(ours):
                shutil.rmtree(path, ignore_errors=True)
            if created:
                with suppress(OSError):
                    data_dir.rmdir()
            raise


def is_unfinished(data_dir: Path) -> bool:
    """Whether a restore was interrupted, so that some of the data may be missing."""
    return (data_dir / _UNFINISHED).exists()


def _write_archive(
    archive: IO[bytes], files: Mapping[str, tuple[Path, int]], min_free: int
) -> None:
    # Fail before copying anything, if possible.
    _check_space(archive, [size for _, size in files.values()], min_free)
    checksums = {}
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for name, (path, size) in files.items():
            # A running server may have used some of the space since the first check.
            _check_space(archive, [size], min_free)
            with path.open("rb") as file:
                actual = os.fstat(file.fileno()).st_size
                if actual != size:
                    raise BackupError(f"{path} is damaged: it has {actual} bytes instead of {size}")
                member = tarfile.TarInfo(name)
                member.size = size
                reader = _HashingReader(file)
                tar.addfile(member, reader)
                checksums[name] = reader.checksum()
        manifest = json.dumps({"format": _FORMAT, "sha256": checksums}).encode()
        member = tarfile.TarInfo(_MANIFEST)
        member.size = len(manifest)
        tar.addfile(member, BytesIO(manifest))


def _check_space(archive: IO[bytes], sizes: Sequence[int], min_free: int) -> None:
    """Fail before filling a disk that the server may be using too."""
    # Every file has a header and is padded, which takes less than two blocks of 512 bytes. It is
    # also listed in the manifest.
    needed = sum(size + 1024 + 200 for size in sizes)
    if shutil.disk_usage(archive.name).free - needed < min_free:
        raise BackupError(
            f"there is not enough space for the backup: it needs {needed} more bytes"
            + (f", and {min_free} must stay free for the server" if min_free else "")
        )


def _extract(tar: tarfile.TarFile, directory: Path) -> None:
    checksums: dict[str, str] = {}
    for member in tar:
        contents = tar.extractfile(member) if member.isreg() else None
        if contents is None or member.name in checksums:
            raise _damaged()
        if member.name == _MANIFEST:
            _check_manifest(contents.read(), checksums)
            return
        # Only names that this module writes, which include those of volumes. None can be put
        # outside the directory, because no part starts with a dot.
        if not re.fullmatch(r"[a-z]+(/[A-Za-z0-9][A-Za-z0-9_.-]*)+", member.name):
            raise _damaged()
        path = directory / member.name
        path.parent.mkdir(parents=True, exist_ok=True)
        reader = _HashingReader(contents)
        with path.open("xb") as file:
            while chunk := reader.read(_CHUNK):
                file.write(chunk)
            file.flush()
            # Unlike os.sync(), this reports a failure to write.
            os.fsync(file.fileno())
        checksums[member.name] = reader.checksum()
    # It was cut short, because the manifest comes last.
    raise _damaged()


def _check_manifest(document: bytes, checksums: dict[str, str]) -> None:
    try:
        manifest = json.loads(document)
    except ValueError as error:
        raise _damaged() from error
    if not isinstance(manifest, dict):
        raise _damaged()
    if manifest.get("format") != _FORMAT:
        raise BackupError("the backup was made by a different version of minicloud")
    if manifest.get("sha256") != checksums:
        raise _damaged()


def _damaged() -> BackupError:
    return BackupError("the file is damaged, or is not a backup")


def _flush_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
