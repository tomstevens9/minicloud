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
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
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


def back_up(data_dir: Path, target: Path, components: Mapping[str, Snapshot]) -> None:
    """Write a backup. It appears under its name only when it is complete."""
    if os.path.lexists(target):
        raise BackupError(f"{target} already exists")
    with tempfile.TemporaryDirectory(prefix=f".{target.name}.", dir=target.parent) as work:
        archive = Path(work) / "archive"
        with archive.open("xb") as file:
            with tarfile.open(fileobj=file, mode="w") as tar:
                checksums: dict[str, str] = {}
                for name, snapshot in components.items():
                    scratch = Path(work) / name
                    scratch.mkdir()
                    try:
                        with snapshot(data_dir / name, scratch) as files:
                            _check_space(target.parent, files)
                            checksums |= _add_files(tar, name, files)
                    except FileNotFoundError as error:
                        raise BackupError(
                            f"{error.filename} is missing. Either {data_dir} is not a data "
                            "directory, or this version of the server has not been started on it"
                        ) from error
                manifest = json.dumps({"format": _FORMAT, "sha256": checksums}).encode()
                member = tarfile.TarInfo(_MANIFEST)
                member.size = len(manifest)
                tar.addfile(member, BytesIO(manifest))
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
    with source.open("rb") as file, _removed_on_failure(data_dir, created):
        unfinished = data_dir / _UNFINISHED
        unfinished.mkdir(parents=True)
        try:
            with tarfile.open(fileobj=file, mode="r:") as tar:
                _extract(tar, unfinished)
        except (tarfile.TarError, EOFError) as error:
            raise _damaged() from error
        # Everything must be on the disk before the directory looks complete.
        os.sync()
        for path in unfinished.iterdir():
            path.rename(data_dir / path.name)
        _flush_directory(data_dir)
        unfinished.rmdir()
        _flush_directory(data_dir)


def is_unfinished(data_dir: Path) -> bool:
    """Whether a restore was interrupted, so that some of the data may be missing."""
    return (data_dir / _UNFINISHED).exists()


def _add_files(
    tar: tarfile.TarFile, component: str, files: Mapping[str, tuple[Path, int]]
) -> dict[str, str]:
    checksums = {}
    for name, (path, size) in files.items():
        with path.open("rb") as file:
            actual = os.fstat(file.fileno()).st_size
            if actual != size:
                raise BackupError(f"{path} is damaged: it has {actual} bytes instead of {size}")
            member = tarfile.TarInfo(f"{component}/{name}")
            member.size = size
            reader = _HashingReader(file)
            tar.addfile(member, reader)
            checksums[member.name] = reader.checksum()
    return checksums


def _check_space(directory: Path, files: Mapping[str, tuple[Path, int]]) -> None:
    """Fail before filling a disk that the server may be using too."""
    # Every file has a header and is padded, which takes less than two blocks of 512 bytes.
    needed = sum(size + 1024 for _, size in files.values())
    if shutil.disk_usage(directory).free < needed:
        raise BackupError(f"there is not enough space in {directory}: it needs {needed} bytes")


def _extract(tar: tarfile.TarFile, directory: Path) -> None:
    checksums: dict[str, str] = {}
    for member in tar:
        contents = tar.extractfile(member) if member.isreg() else None
        if contents is None or member.name in checksums:
            raise _damaged()
        if member.name == _MANIFEST:
            _check_manifest(contents.read(), checksums)
            return
        # Only names that this module writes, so nothing can be put outside the directory.
        if not re.fullmatch(r"[a-z]+(/[a-z0-9][a-z0-9.]*)+", member.name):
            raise _damaged()
        path = directory / member.name
        path.parent.mkdir(parents=True, exist_ok=True)
        reader = _HashingReader(contents)
        with path.open("xb") as file:
            while chunk := reader.read(_CHUNK):
                file.write(chunk)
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


@contextmanager
def _removed_on_failure(directory: Path, created: bool) -> Iterator[None]:
    try:
        yield
    except BaseException:
        if created:
            shutil.rmtree(directory, ignore_errors=True)
        else:
            # It was empty, but must stay, because it may belong to systemd.
            for path in directory.iterdir():
                shutil.rmtree(path, ignore_errors=True)
        raise


def _flush_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
