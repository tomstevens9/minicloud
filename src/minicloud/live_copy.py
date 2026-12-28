"""How the backup command, which is another process, gets a copy of files that are in use.

For any component whose containers use files: databases and services.

It can't find this server's containers: it runs without the environment variables that Podman needs
for that, and may not enter them from outside the service. So it asks the server, through a Unix
socket in the data directory.

The request is a name, such as that of an instance's directory, and a newline. The answer is a
series of blocks, each with its length in front. An empty one means that the copy is complete, and
if the connection ends without it, it is not.
"""

import asyncio
import io
import json
import logging
import os
import shutil
import socket
from asyncio.subprocess import Process
from collections.abc import Buffer, Callable
from contextlib import AbstractAsyncContextManager, closing, suppress
from pathlib import Path
from typing import IO

_log = logging.getLogger("minicloud.backup")

_SOCKET = "backup-socket"
_LENGTH = 4
_CHUNK = 256 * 1024
# Whoever is asked for a copy may have to keep something waiting until it is complete.
_MAX_STALL = 60


class CopyServer:
    def __init__(
        self, directory: Path, copy: Callable[[str], AbstractAsyncContextManager[Process | None]]
    ) -> None:
        """`copy` starts a process that writes a copy, unless that isn't possible now."""
        self._directory = directory
        self._copy = copy
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        path = self._directory / _SOCKET
        path.unlink(missing_ok=True)
        listener = socket.socket(socket.AF_UNIX)
        directory = open_directory(self._directory)
        try:
            listener.bind(f"/proc/self/fd/{directory}/{_SOCKET}")
        finally:
            os.close(directory)
        self._server = await asyncio.start_unix_server(self._connect, sock=listener)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            (self._directory / _SOCKET).unlink(missing_ok=True)
        for connection in list(self._connections):
            connection.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)

    async def _connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task:
            self._connections.add(task)
            task.add_done_callback(self._connections.discard)
        with suppress(OSError, ValueError), closing(writer):
            name = (await reader.readline()).decode("ascii").strip()
            async with self._copy(name) as process:
                if process is None:
                    return
                try:
                    await send_copy(name, process, writer)
                finally:
                    if process.returncode is None:
                        process.kill()


async def send_copy(name: str, process: Process, writer: asyncio.StreamWriter) -> None:
    """Pass on what a process writes, and then whether it succeeded."""
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("the process was started without pipes")
    errors = asyncio.create_task(process.stderr.read())
    while data := await process.stdout.read(_CHUNK):
        writer.write(len(data).to_bytes(_LENGTH, "big") + data)
        async with asyncio.timeout(_MAX_STALL):
            await writer.drain()
    problem = (await errors).decode(errors="replace")
    if await process.wait() == 0:
        writer.write(bytes(_LENGTH))
        await writer.drain()
    else:
        entry = {"name": name, "problem": "it could not be backed up", "exception": problem}
        _log.warning(json.dumps(entry))


def ask_for_copy(directory: Path, name: str, write: Callable[[bytes], object]) -> bool:
    """Copy what has this name as a tar file. Return whether it is complete.

    Raises ConnectionError or FileNotFoundError if there is no server.
    """
    with socket.socket(socket.AF_UNIX) as connection:
        descriptor = open_directory(directory)
        try:
            connection.connect(f"/proc/self/fd/{descriptor}/{_SOCKET}")
        finally:
            os.close(descriptor)
        connection.sendall(f"{name}\n".encode())
        with connection.makefile("rb") as answer:
            while len(length := answer.read(_LENGTH)) == _LENGTH:
                size = int.from_bytes(length, "big")
                if size == 0:
                    return True
                data = answer.read(size)
                if len(data) != size:
                    break
                write(data)
    return False


class Output(io.RawIOBase):
    """A file that stops growing before the disk is full."""

    def __init__(self, file: IO[bytes], path: Path, min_free: int) -> None:
        self._file = file
        self._path = path
        self._min_free = min_free

    def write(self, data: Buffer) -> int:
        size = memoryview(data).nbytes
        if shutil.disk_usage(self._path).free - size < self._min_free:
            raise OSError(
                "there is not enough space for the backup"
                + (f". {self._min_free} bytes must stay free for the server" * bool(self._min_free))
            )
        return self._file.write(data)


def open_directory(path: Path) -> int:
    """For a path like /proc/self/fd/N/name, because a socket's may have only 107 characters."""
    return os.open(path, os.O_PATH)
