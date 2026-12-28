"""The program that holds the network of a task. It has no access to the rest of this package.

It is given to Python as text, so that the image has nothing that depends on the server's version.
The other containers of the task join its network. It makes sure that they can't connect to the
addresses of the machine, and passes connections to the API and databases on to the server's
sockets. Only this container may change the network.

The first line of the standard input is JSON with the settings. Each of the others is a list of
more addresses to block. It writes a line once the network is ready, and ends with its input.
"""

import asyncio
import errno
import json
import os
import socket
import struct
import sys
from collections.abc import Iterable
from contextlib import closing, suppress
from typing import Any

_CHUNK = 65536
# How often to look for databases that were created after the task started, in seconds.
_LOOK_EVERY = 1
_LIMITS_IGNORED = 78

# From linux/netlink.h and linux/rtnetlink.h
_NLM_F_REQUEST_ACK_CREATE = 0x405
_RTM_NEWROUTE = 24
_RTA_DST = 1
_RT_TABLE_MAIN = 254
_RTPROT_STATIC = 4
_RTN_UNREACHABLE = 7


async def main() -> None:
    lines = asyncio.StreamReader(limit=1024 * 1024)
    loop = asyncio.get_running_loop()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(lines), sys.stdin)
    settings: dict[str, Any] = json.loads(await lines.readline())
    if not _limit_applies(settings["memory"]):
        sys.exit(_LIMITS_IGNORED)
    _block_all(settings["blocked"])
    servers = {settings["api_port"]: await _listen(settings["api_port"], settings["api_socket"])}
    await _find_databases(servers, settings["databases"])
    print("ready", flush=True)
    looking = asyncio.create_task(_keep_finding_databases(servers, settings["databases"]))
    while line := await lines.readline():
        _block_all(json.loads(line))
    looking.cancel()


def _limit_applies(memory: int) -> bool:
    """Podman ignores limits, without an error, if it isn't allowed to set them."""
    with open("/sys/fs/cgroup/memory.max") as file:
        return file.read().strip() == str(memory)


def _block_all(addresses: Iterable[str]) -> None:
    for address in addresses:
        problem = _block(address)
        # The container may have no IPv6, and then can't connect to such an address anyway.
        if problem not in (0, errno.EEXIST) and not (":" in address and not _has_ipv6()):
            raise OSError(problem, f"{address} can't be blocked: {os.strerror(problem)}")


def _block(address: str) -> int:
    """Add a route that leads nowhere. Return the number of an error, or 0."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    destination = socket.inet_pton(family, address)
    route = struct.pack(
        "BBBBBBBBI",
        *(family, len(destination) * 8, 0, 0),
        *(_RT_TABLE_MAIN, _RTPROT_STATIC, 0, _RTN_UNREACHABLE, 0),
    )
    route += struct.pack("HH", 4 + len(destination), _RTA_DST) + destination
    header = struct.pack("IHHII", 16 + len(route), _RTM_NEWROUTE, _NLM_F_REQUEST_ACK_CREATE, 1, 0)
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as kernel:
        kernel.send(header + route)
        [status] = struct.unpack("i", kernel.recv(4096)[16:20])
    return -int(status)


def _has_ipv6() -> bool:
    try:
        with open("/proc/net/if_inet6") as file:
            return any(line.split()[-1] != "lo" for line in file)
    except FileNotFoundError:
        return False


async def _keep_finding_databases(servers: dict[int, asyncio.Server], directory: str) -> None:
    while True:
        await asyncio.sleep(_LOOK_EVERY)
        await _find_databases(servers, directory)


async def _find_databases(servers: dict[int, asyncio.Server], directory: str) -> None:
    """Each database has a socket whose name is its port."""
    for name in os.listdir(directory):
        if int(name) not in servers:
            # A program of the task may have the port already.
            with suppress(OSError):
                servers[int(name)] = await _listen(int(name), f"{directory}/{name}")


async def _listen(port: int, path: str) -> asyncio.Server:
    async def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Errors mean that one side has gone, and closing both tells the other.
        with suppress(OSError), closing(writer):
            server_reader, server_writer = await asyncio.open_unix_connection(path)
            with closing(server_writer):
                await asyncio.gather(_copy(reader, server_writer), _copy(server_reader, writer))

    return await asyncio.start_server(connect, "127.0.0.1", port, backlog=1024)


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(_CHUNK):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


if __name__ == "__main__":
    asyncio.run(main())
