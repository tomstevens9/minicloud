"""The first process in a function's container. It has no access to the rest of this package.

It is given to Python as text, so that the image has nothing that depends on the server's version.
It starts worker.py, which runs the handler, in a process of its own. That may do anything, so this
one watches it: it stops the handler after the timeout, keeps the end of its log, and connects the
container to the server's API and databases.

The first line of the standard input is JSON, and the rest is the event. The first line of the
standard output is JSON too, and the rest is what the handler returned or the error it ended with.
"""

import asyncio
import base64
import fcntl
import json
import os
import selectors
import signal
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing, suppress
from typing import Any

# As in AWS, for everything outside the handler. It doesn't count towards the timeout.
_START_TIMEOUT = 10
_MAX_LOG = 4096
_CHUNK = 65536
_LIMITS = "/sys/fs/cgroup"

# What the worker writes: this, then how it ended, the length of the payload, and the payload.
_STARTED = b"R"
_LENGTH_BYTES = 8
_HEADER = len(_STARTED) + 1 + _LENGTH_BYTES


def main() -> None:
    settings = json.loads(sys.stdin.buffer.readline())
    event = sys.stdin.buffer.read()
    if not _limits_apply(settings["memory"]):
        _answer({"limited": False})
        return
    _connect(settings["api_socket"], settings["api_port"], settings["database_sockets"])
    failed, payload, log = _Run(settings, event).finish()
    answer = {"limited": True, "failed": failed, "log": base64.b64encode(log).decode()}
    _answer(answer, payload)


def _answer(header: dict[str, Any], payload: bytes = b"") -> None:
    sys.stdout.buffer.write(json.dumps(header).encode() + b"\n" + payload)
    sys.stdout.buffer.flush()


def _limits_apply(memory: int) -> bool:
    """Podman ignores limits, without an error, if it isn't allowed to set them."""
    limits = {name: _limit(f"{name}.max") for name in ("memory", "pids", "cpu")}
    # Some machines have no swap to limit.
    swap = _limit("memory.swap.max") if os.path.exists(f"{_LIMITS}/memory.swap.max") else 0
    return None not in (swap, *limits.values()) and limits["memory"] == memory


def _limit(name: str) -> int | None:
    try:
        with open(f"{_LIMITS}/{name}") as file:
            value = file.read().split()[0]
    except FileNotFoundError:
        return None
    return None if value == "max" else int(value)


class _Run:
    """One run of the worker."""

    def __init__(self, settings: dict[str, Any], event: bytes) -> None:
        self._settings = settings
        self._log = bytearray()
        self._output = bytearray()
        self._log_pipe, log = os.pipe()
        self._output_pipe, output = os.pipe()
        for pipe in (self._log_pipe, self._output_pipe):
            os.set_blocking(pipe, False)
        # A file in memory, because a pipe would need another thread to fill it.
        task = os.memfd_create("task")
        with open(task, "wb", closefd=False) as file:
            file.write(json.dumps(settings["worker"]).encode() + b"\n" + event)
        os.lseek(task, 0, os.SEEK_SET)
        self._process = _start_worker(settings, task, log, output)
        for descriptor in (task, log, output):
            os.close(descriptor)
        self._process_file = os.pidfd_open(self._process)

    def finish(self) -> tuple[bool, bytes, bytes]:
        """Wait for the end. Return whether it failed, the payload and the end of the log."""
        failure = self._wait()
        # What was written just before the end. The limit is for anything that is still writing.
        for _ in range(100):
            if not _read_into(self._log_pipe, self._add_to_log):
                break
        if failure is None:
            failed = self._output[1:2] != b"S"
            return failed, bytes(self._output[_HEADER:]), bytes(self._log)
        error_type, message = failure
        message = f"RequestId: {self._settings['request_id']} Error: {message}"
        self._add_to_log(f"{message}\n{error_type}\n".encode())
        error = {"errorType": error_type, "errorMessage": message}
        return True, json.dumps(error).encode(), bytes(self._log)

    def _wait(self) -> tuple[str, str] | None:
        """Return the type and message of an error, unless the worker has given its answer."""
        started = False
        limit = _START_TIMEOUT
        deadline = time.monotonic() + limit
        with selectors.DefaultSelector() as selector:
            for descriptor in (self._log_pipe, self._output_pipe, self._process_file):
                selector.register(descriptor, selectors.EVENT_READ)
            while (left := deadline - time.monotonic()) > 0:
                ready = {key.fd for key, _ in selector.select(left)}
                if self._log_pipe in ready and _read_into(self._log_pipe, self._add_to_log) == b"":
                    selector.unregister(self._log_pipe)
                # Before the process, because it may have given its answer and then ended.
                if (
                    self._output_pipe in ready
                    and _read_into(self._output_pipe, self._output.extend) == b""
                ):
                    selector.unregister(self._output_pipe)
                length = self._answer_length()
                if length > self._settings["max_payload"]:
                    return (
                        "Function.ResponseSizeTooLarge",
                        (
                            f"Response payload size exceeded maximum allowed payload size "
                            f"({self._settings['max_payload']} bytes)."
                        ),
                    )
                if length >= 0 and len(self._output) >= _HEADER + length:
                    return None
                if self._output and not started:
                    started = True
                    limit = self._settings["timeout"]
                    deadline = time.monotonic() + limit
                if self._process_file in ready and self._output_pipe not in ready:
                    return "Runtime.ExitError", f"Runtime exited with error: {self._status()}"
        return "Sandbox.Timedout", f"Task timed out after {limit:.2f} seconds"

    def _answer_length(self) -> int:
        """How long the payload will be, or -1 if that hasn't arrived."""
        if len(self._output) < _HEADER:
            return -1
        return int.from_bytes(self._output[_HEADER - _LENGTH_BYTES : _HEADER], "big")

    def _add_to_log(self, data: bytes) -> None:
        self._log += data
        del self._log[:-_MAX_LOG]

    def _status(self) -> str:
        _, status = os.waitpid(self._process, 0)
        code = os.waitstatus_to_exitcode(status)
        if code == -signal.SIGKILL:
            # The kernel does this when the container has run out of memory.
            return "signal: killed"
        return f"exit status {code}" if code >= 0 else f"signal: {-code}"


def _read_into(pipe: int, add: Callable[[bytes], None]) -> bytes | None:
    """Return what was added: nothing at the end, or None if there is nothing to read yet."""
    try:
        data = os.read(pipe, _CHUNK)
    except BlockingIOError:
        return None
    add(data)
    return data


def _start_worker(settings: dict[str, Any], task: int, log: int, output: int) -> int:
    nothing = os.open(os.devnull, os.O_RDONLY)
    # The numbers that the worker expects. Everything else is closed when it starts.
    targets = {0: nothing, 1: log, 2: log, 3: task, 4: output}
    # First out of the way, so that none is replaced before it has been copied.
    copies = {target: _copy_high(descriptor) for target, descriptor in targets.items()}
    process = os.posix_spawn(
        sys.executable,
        # -P stops the function's own files from replacing the modules that the worker needs.
        [sys.executable, "-P", "-c", settings["worker_source"]],
        settings["environment"],
        file_actions=[(os.POSIX_SPAWN_DUP2, copy, target) for target, copy in copies.items()],
    )
    for descriptor in (nothing, *copies.values()):
        os.close(descriptor)
    return process


def _copy_high(descriptor: int) -> int:
    return fcntl.fcntl(descriptor, fcntl.F_DUPFD_CLOEXEC, 100)


# The container has no network, but its own programs can connect to each other. boto3 and most
# database clients can't use the server's Unix sockets, so this listens on ports and passes
# everything on. It has one thread for all connections, because threads count towards the function's
# limit on processes.

# How often to look for databases that were created after the function started, in seconds.
_LOOK_EVERY = 1


def _connect(api_socket: str, api_port: int, databases: str) -> None:
    """Listen on every port before the handler starts."""
    ready = threading.Event()
    relay = _relay(api_socket, api_port, databases, ready)
    threading.Thread(target=lambda: asyncio.run(relay), daemon=True).start()
    ready.wait()


async def _relay(api_socket: str, api_port: int, databases: str, ready: threading.Event) -> None:
    servers = {api_port: await _listen(api_port, api_socket)}
    while True:
        # Each database has a socket whose name is its port.
        for name in os.listdir(databases):
            if int(name) not in servers:
                # The function itself may have the port already.
                with suppress(OSError):
                    servers[int(name)] = await _listen(int(name), f"{databases}/{name}")
        ready.set()
        await asyncio.sleep(_LOOK_EVERY)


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
    main()
