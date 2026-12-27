"""How the backup command, which is another process, gets a copy of a running instance.

It can't find this server's containers: it runs without the environment variables that Podman needs
for that, and may not enter them from outside the service. So it asks the server, through a Unix
socket in the data directory.

The request is the name of the instance's directory, and a newline. The answer is a series of
blocks, each with its length in front. An empty one means that the copy is complete, and if the
connection ends without it, it is not.
"""

import asyncio
import json
import logging
import os
import socket
from asyncio.subprocess import Process
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path

from minicloud.databases.container import Container, open_directory

_log = logging.getLogger("minicloud.databases")

_SOCKET = "backup-socket"
_LENGTH = 4
_CHUNK = 256 * 1024


class BackupServer:
    def __init__(self, directory: Path, find: Callable[[str], Container | None]) -> None:
        self._directory = directory
        self._find = find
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
            container = self._find(name)
            if container is None:
                return
            process = await container.back_up()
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
        await writer.drain()
    problem = (await errors).decode(errors="replace")
    if await process.wait() == 0:
        writer.write(bytes(_LENGTH))
        await writer.drain()
    else:
        entry = {"database": name, "problem": "it could not be backed up", "exception": problem}
        _log.warning(json.dumps(entry))


def ask_for_copy(directory: Path, name: str, write: Callable[[bytes], object]) -> bool:
    """Copy a running instance as a tar file. Return whether it is complete.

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
