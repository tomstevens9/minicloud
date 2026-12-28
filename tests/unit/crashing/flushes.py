"""Checks with strace that everything is flushed to the disk before a client is told so.

    PYTHONPATH=tests/unit:tests/acceptance uv run python -m crashing.flushes

Killing a process can't show this, because the kernel keeps what was written, and only a power cut
would lose it. So this follows each file and directory of a server, a backup and a restored backup,
and reports:

- what isn't safely on the disk when a request is answered or a command succeeds: the contents of a
  file, or its name in its directory
- a file whose contents aren't, when the database that mentions it is flushed
- a thread that goes on after a change to a database without flushing it

It believes only what POSIX promises. Many file systems do more.
"""

import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

from crashing.operations import SETUP, Operation
from crashing.server import Clients, Server, free_ports

_CALLS = (
    "openat,mkdir,mkdirat,rename,renameat,renameat2,link,linkat,unlink,unlinkat,rmdir,"
    "write,pwrite64,ftruncate,fsync,fdatasync,sendto,sendmsg,writev"
)
# These are made again whenever the server starts, or have nothing in them.
_UNIMPORTANT = re.compile(
    r"-shm$|/unpacked(/|$)|/uploads(/|$)|lock$|/used-containers$|/backup-socket$|unfinished-restore"
    r"|/\.[^/]*\.backup\."
)
_NAMED = re.compile(r"/(?:objects|code|layers)/([0-9a-f]{32})$")

_OPERATIONS: tuple[Operation, ...] = (
    *SETUP,
    {"do": "put_object", "bucket": "watched", "key": "a", "token": "1", "size": 9, "new": False},
    {"do": "put_object", "bucket": "watched", "key": "a", "token": "2", "size": 9, "new": False},
    {"do": "delete_objects", "bucket": "watched", "keys": ["a"]},
    {"do": "start_upload", "bucket": "plain", "key": "b", "label": "upload"},
    {"do": "upload_part", "label": "upload", "number": 1, "token": "3", "size": 9},
    {"do": "upload_part", "label": "upload", "number": 1, "token": "4", "size": 9},
    {"do": "complete_upload", "label": "upload", "parts": [[1, "4", 9]]},
    {"do": "push_image", "repository": "one", "token": "image-1", "tag": "latest"},
    {"do": "put_parameter", "name": "name", "value": "value", "secret": True},
    {"do": "update_code", "name": "worker", "token": "5"},
    {"do": "create_function", "name": "function-1", "token": "6"},
    {"do": "delete_function", "name": "function-1"},
)


class _Disk:
    """What would be left after a power cut, as far as POSIX promises it."""

    def __init__(self, root: Path) -> None:
        self._root = str(root)
        self._known: set[str] = set()
        self._unflushed: set[str] = set()
        """Files whose contents may be lost."""
        self._unnamed: set[str] = set()
        """Files and directories that may not be in their directory."""
        self._mentioned: dict[str, set[str]] = {}
        """The names in what was written to each database's log, but not flushed."""
        self._committing: dict[str, str] = {}
        """The log of the database that each thread is writing to."""
        self.mistakes: list[str] = []

    def follow(self, thread: str, call: str, arguments: str, result: str) -> None:
        paths = [path for path in _paths(call, arguments) if path.startswith(self._root)]
        self._check_commits(thread, call, paths)
        created = call == "openat" and "O_CREAT" in arguments and result != "-1"
        if paths and (created or (call.startswith("mkdir") and result == "0")):
            self._create(paths[-1])
        elif call.startswith(("rename", "link")) and len(paths) == 2 and result == "0":
            if paths[0] in self._unflushed:
                self._unflushed.add(paths[1])
            self._create(paths[1])
            if call.startswith("rename"):
                self._forget(paths[0])
        elif call.startswith(("unlink", "rmdir")) and paths and result == "0":
            self._forget(paths[-1])
        elif call in ("write", "pwrite64") and paths and paths[0].endswith("-wal"):
            names = re.findall(r"[0-9a-f]{32}", arguments)
            self._mentioned.setdefault(paths[0], set()).update(names)
        elif call in ("write", "pwrite64", "ftruncate") and paths:
            # If a log gets its old length back, only old changes are made again.
            if not paths[0].endswith("-wal"):
                self._unflushed.add(paths[0])
        elif call in ("fsync", "fdatasync") and paths:
            self._flush(paths[0])
        elif re.search(r'"HTTP/1\.1 2', arguments):
            self.check("a request was answered")

    def check(self, moment: str) -> None:
        for path in sorted(self._unflushed):
            self._report(path, f"the contents were not flushed when {moment}")
        for path in sorted(self._unnamed):
            self._report(path, f"its directory was not flushed when {moment}")

    def _create(self, path: str) -> None:
        if path not in self._known:
            self._known.add(path)
            self._unnamed.add(path)

    def _forget(self, path: str) -> None:
        for paths in (self._known, self._unflushed, self._unnamed):
            paths.discard(path)

    def _flush(self, path: str) -> None:
        for file in self._unflushed | self._unnamed:
            named = _NAMED.search(file)
            if named and named[1] in self._mentioned.get(path, ()):
                self._report(file, "the database was flushed before it")
        self._mentioned.pop(path, None)
        self._unflushed.discard(path)
        self._unnamed -= {each for each in self._unnamed if str(Path(each).parent) == path}

    def _check_commits(self, thread: str, call: str, paths: list[str]) -> None:
        """Only one thread at a time writes to a database, until it has flushed the log."""
        log = paths[0] if paths and paths[0].endswith("-wal") else None
        for other, unfinished in list(self._committing.items()):
            if (other == thread) != (log == unfinished):
                self._report(unfinished, "it was not flushed after a change")
                del self._committing[other]
        if log and call == "pwrite64":
            self._committing[thread] = log
        elif log and call in ("fsync", "fdatasync"):
            self._committing.pop(thread, None)

    def _report(self, path: str, mistake: str) -> None:
        if not _UNIMPORTANT.search(path):
            name = re.sub(r"[0-9a-f]{32}", "NAME", path.removeprefix(self._root))
            if (line := f"{name}: {mistake}") not in self.mistakes:
                self.mistakes.append(line)


def _paths(call: str, arguments: str) -> list[str]:
    """The files that a call is about. strace puts the path of an open one in < >."""
    if not call.startswith(("open", "mkdir", "rename", "link", "unlink", "rmdir")):
        return re.findall(r"^\d+<(/[^>]*)>", arguments)
    # Each may follow the directory that it is relative to.
    names = re.findall(r'(?:<([^>]*)>, )?"([^"]*)"', arguments)
    return [str(Path(directory or "/", name)) for directory, name in names]


def _calls(log: Path) -> Iterator[tuple[str, str, str, str]]:
    """The thread, name, arguments and result of each call, in the order in which they ended."""
    begun: dict[str, str] = {}
    for line in log.read_text(errors="replace").splitlines():
        process, _, text = line.partition(" ")
        text = text.strip()
        if text.endswith("<unfinished ...>"):
            begun[process] = text.removesuffix("<unfinished ...>")
            continue
        if resumed := re.match(r"<\.\.\. \w+ resumed>", text):
            text = begun.pop(process, "") + text[resumed.end() :]
        if found := re.match(r"(\w+)\((.*)\)\s+= (\S+)", text):
            yield process, found[1], found[2], found[3]


def _strace(log: Path) -> list[str]:
    # With -D, strace isn't in between, so that signals and the exit status are the program's.
    return ["strace", "-D", "-f", "-y", "-s", "5000", "-e", f"trace={_CALLS}", "-o", str(log)]


def find_mistakes(directory: Path) -> list[str]:
    ports = free_ports()
    roots = [directory / name for name in ("data", "backups", "restored")]
    disks = [_Disk(root) for root in roots]
    for name in ("backups", "logs"):
        (directory / name).mkdir()
    server = Server(directory / "server", roots[0], ports, wrapper=_strace(directory / "logs/0"))
    server.set_podman_mode("works")
    try:
        if not server.wait_until_healthy():
            raise RuntimeError(server.log_end())
        clients = Clients(ports[0])
        for operation in _OPERATIONS:
            clients.perform(operation)
        backup = roots[1] / "file.backup"
        steps: list[list[str]] = [
            ["backup", "--data-dir", str(roots[0]), str(backup)],
            ["restore", "--data-dir", str(roots[2]), str(backup)],
        ]
        for number, arguments in enumerate(steps, 1):
            command = [*_strace(directory / f"logs/{number}"), sys.executable, "-m", "minicloud"]
            subprocess.run([*command, *arguments], check=True)
        server.signal(signal.SIGTERM)
        server.wait()
    finally:
        server.kill()
    for number, disk in enumerate(disks):
        for call in _calls(directory / f"logs/{number}"):
            disk.follow(*call)
        if number:
            disk.check("the command succeeded")
    return [
        f"{root.name}{mistake}"
        for root, disk in zip(roots, disks, strict=True)
        for mistake in disk.mistakes
    ]


if __name__ == "__main__":
    if shutil.which("strace") is None:
        sys.exit("strace is not installed")
    with tempfile.TemporaryDirectory(prefix="minicloud-flushes-") as work:
        mistakes = find_mistakes(Path(work))
    print("\n".join(mistakes) or "everything was flushed in time")
    sys.exit(1 if mistakes else 0)
