"""Passes connections on to an instance, because its container has no network.

Programs connect to a port on 127.0.0.1, and functions to a Unix socket that is named after it.
"""

import asyncio
import os
import socket
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path

from minicloud.databases.container import SOCKET
from minicloud.live_copy import open_directory

HOST = "127.0.0.1"
_CHUNK = 64 * 1024
_BACKLOG = 1024


class Relay:
    def __init__(self, port: int, sockets: Path, is_open: Callable[[], bool]) -> None:
        """`sockets` has PostgreSQL's socket. Connections are closed at once unless `is_open()`."""
        self._port = port
        self._sockets = sockets
        self._is_open = is_open
        self._servers: list[asyncio.Server] = []

    async def start(self, listener: socket.socket, shared: Path) -> None:
        """Listen on a bound socket, and on a Unix socket in the directory `shared`."""
        path = shared / str(self._port)
        path.unlink(missing_ok=True)
        local = socket.socket(socket.AF_UNIX)
        directory = open_directory(shared)
        try:
            local.bind(f"/proc/self/fd/{directory}/{path.name}")
        finally:
            os.close(directory)
        # Functions run as another user.
        path.chmod(0o666)
        self._servers = [
            await asyncio.start_server(self._connect, sock=listener, backlog=_BACKLOG),
            await asyncio.start_unix_server(self._connect, sock=local, backlog=_BACKLOG),
        ]
        self._path = path

    def close(self) -> None:
        for server in self._servers:
            server.close()
        if self._servers:
            self._path.unlink(missing_ok=True)
        self._servers = []

    async def _connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Errors mean that one side has gone, and closing both tells the other.
        with suppress(OSError), closing(writer):
            if not self._is_open():
                return
            client = writer.get_extra_info("socket")
            if client.family == socket.AF_INET:
                # Notices clients that have gone without a word.
                client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            directory = open_directory(self._sockets)
            try:
                path = f"/proc/self/fd/{directory}/{SOCKET}"
                database_reader, database_writer = await asyncio.open_unix_connection(path)
            finally:
                os.close(directory)
            with closing(database_writer):
                await _until_one_ends(
                    _copy(reader, database_writer), _copy(database_reader, writer)
                )


def listen(port: int) -> socket.socket:
    """Take a port. Raises OSError if something else has it."""
    # It accepts connections only once the relay starts, but nothing else can have it from now on.
    return socket.create_server((HOST, port), backlog=_BACKLOG)


async def _until_one_ends(*copies: "asyncio._CoroutineLike[None]") -> None:
    """A client that ends its side wants no more answers, and PostgreSQL never ends only its own."""
    tasks = [asyncio.ensure_future(copy) for copy in copies]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(_CHUNK):
        writer.write(data)
        await writer.drain()
