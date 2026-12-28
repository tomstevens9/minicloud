"""Runs containers with rootless Podman, for any component. See "Decisions made" in SPEC.md.

Podman is a program rather than a server, so each container is a child process of this one.
"""

import asyncio
import os
import shutil
from asyncio.subprocess import DEVNULL, PIPE, Process
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

# The container didn't start. The problem is Podman's own, or comes from the program that it uses to
# start containers. The supervisor never ends with these.
_NOT_STARTED = (125, 126, 127)
_MAX_ERROR = 64 * 1024
_CHUNK = 64 * 1024


@dataclass(frozen=True)
class Finished:
    status: int
    output: bytes
    error: str


class PodmanUnavailable(Exception):
    """This machine can't run containers. The message is for the person who looks after it."""


class OutputTooLong(Exception):
    """A container wrote more than it may."""


def program() -> str:
    path = shutil.which("podman")
    if path is None:
        raise PodmanUnavailable("Podman is not installed")
    return path


async def podman(*arguments: str, data: bytes | None = None) -> str:
    """Run a command that should succeed, and return what it prints. `data` is its input."""
    process = await start(arguments, stdin=DEVNULL if data is None else PIPE)
    try:
        output, error = await process.communicate(data)
    except BaseException:
        if process.returncode is None:
            process.kill()
        raise
    if process.returncode:
        raise PodmanUnavailable(f"podman {arguments[0]} failed: {error.decode(errors='replace')}")
    return output.decode()


async def run_container(
    name: str, options: Sequence[str], command: Sequence[str], data: bytes, max_output: int
) -> Finished:
    """Run a container until it ends, giving it `data` as its input.

    However this is left, the container is removed.
    """
    arguments = ["run", "--rm", "--interactive", f"--name={name}", *options, *command]
    process = await start(arguments, stdin=PIPE)
    try:
        _, output, error = await asyncio.gather(
            _write(_opened(process.stdin), data),
            _read(_opened(process.stdout), max_output),
            _read_start(_opened(process.stderr)),
        )
        status = await process.wait()
    except BaseException:
        if process.returncode is None:
            process.kill()
        # Another task, so that it still happens if this one is cancelled again.
        await asyncio.shield(remove([name]))
        raise
    message = error.decode(errors="replace").strip()
    if status in _NOT_STARTED:
        raise PodmanUnavailable(f"podman run failed: {message}")
    return Finished(status, output, message)


async def remove(names: Sequence[str], *, within: int = 0) -> None:
    """Remove containers, whether or not they are running or have gone already.

    They get `within` seconds to stop by themselves.
    """
    if names:
        await podman("rm", "--force", "--ignore", f"--time={within}", *names)


async def start(arguments: Sequence[str], *, stdin: int = DEVNULL) -> Process:
    """Start a command whose output the caller reads."""
    path = program()
    try:
        return await asyncio.create_subprocess_exec(
            path,
            *arguments,
            stdin=stdin,
            stdout=PIPE,
            stderr=PIPE,
            env=_environment(os.environ),
            # Podman refuses to start in a directory that it can't read.
            cwd="/",
            # Ctrl+C is for the server, which then stops the containers itself.
            start_new_session=True,
        )
    except OSError as error:
        # Such as when there is too little memory, or too many files are open.
        raise PodmanUnavailable(f"Podman could not be started: {error}") from error


def absolute(path: Path) -> str:
    """For Podman, which runs in another directory. This doesn't look at the disk."""
    return str(path.absolute())


async def act_as_container(
    arguments: Sequence[str], storage: Path, write: Callable[[bytes], object] | None = None
) -> int:
    """Run a command that may use the files of containers, wherever this process was started.

    `write` gets its output. Returns its exit status.

    It is for commands other than the server, which may not have the environment that Podman needs
    to find its own containers. This has nothing to do with them, and `storage` can be any new
    directory. `unshare` can't do the same, because Ubuntu lets only certain programs.
    """
    own = [f"--root={absolute(storage / 'root')}", f"--runroot={absolute(storage / 'run')}"]
    process = await asyncio.create_subprocess_exec(
        program(),
        *(*own, "unshare", *arguments),
        stdin=DEVNULL,
        stdout=PIPE,
        env={"PATH": os.environ["PATH"]},
        cwd="/",
    )
    try:
        output = _opened(process.stdout)
        while data := await output.read(_CHUNK):
            if write:
                write(data)
        return await process.wait()
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise


def mount(source: Path, target: str, *, writable: bool = False) -> str:
    """An option that shows a file or directory to a container.

    Podman reads the value as a line of CSV, so any path is safe in quotation marks.
    """
    paths = [f"source={source.absolute()}", f"target={target}"]
    quoted = ",".join('"' + path.replace('"', '""') + '"' for path in paths)
    return f"--mount=type=bind,{quoted}" + ("" if writable else ",readonly")


def _environment(own: Mapping[str, str]) -> dict[str, str]:
    """Podman has no use for the server's settings, which include the admin's secret."""
    return {name: value for name, value in own.items() if not name.startswith("MINICLOUD_")}


def _opened[T](pipe: T | None) -> T:
    if pipe is None:
        raise RuntimeError("the process was started without this pipe")
    return pipe


async def _write(stream: asyncio.StreamWriter, data: bytes) -> None:
    # If the container ends early, how it ended says more than this error.
    with suppress(BrokenPipeError, ConnectionResetError):
        stream.write(data)
        await stream.drain()
    stream.close()


async def _read(stream: asyncio.StreamReader, limit: int) -> bytes:
    data = bytearray()
    while chunk := await stream.read(_CHUNK):
        data += chunk
        if len(data) > limit:
            raise OutputTooLong
    return bytes(data)


async def _read_start(stream: asyncio.StreamReader) -> bytes:
    data = bytearray()
    while chunk := await stream.read(_CHUNK):
        data += chunk[: _MAX_ERROR - len(data)]
    return bytes(data)
