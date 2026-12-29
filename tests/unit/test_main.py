"""The server as a process, for what the acceptance tests don't cover."""

import itertools
import json
import os
import resource
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import tomllib
from contextlib import ExitStack, closing
from pathlib import Path

import pytest

PROJECT = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())["project"]


def test_version_is_the_one_in_pyproject() -> None:
    """If this fails after changing the version, run `make setup`."""
    result = subprocess.run(
        [sys.executable, "-m", "minicloud", "--version"], capture_output=True, text=True, check=True
    )

    assert result.stdout == f"minicloud {PROJECT['version']}\n"


def test_files_are_private_and_every_log_line_is_structured(tmp_path: Path) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "minicloud",
            "--data-dir",
            tmp_path / "data",
            "--port",
            str(port),
            "--management-port",
            "0",
        ],
        env=os.environ
        | {
            "MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin",
            "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret",
        },
        umask=0o022,  # what most systems use, which lets other users read new files
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        response = _send(port, b"not HTTP\r\n\r\n")
        paths = [tmp_path / "data", *(tmp_path / "data").rglob("*")]
        modes = {
            str(path.relative_to(tmp_path)): stat.S_IMODE(path.stat().st_mode) for path in paths
        }
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=10)

    assert response.startswith(b"HTTP/1.1 400 ")
    assert {"data/storage/metadata.sqlite3", "data/identity/metadata.sqlite3"} <= modes.keys()
    assert {name: oct(mode) for name, mode in modes.items() if mode & 0o077} == {}
    [first, line] = [json.loads(line) for line in output.splitlines()]
    assert (first["message"], first["version"]) == ("starting", PROJECT["version"])
    assert line["message"] == "Invalid HTTP request received."
    assert line["level"] == "WARNING"


def test_many_connections_do_not_use_up_the_open_files(tmp_path: Path) -> None:
    """Each client of a database needs two. systemd lets a service open 1,024 unless it asks."""
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    options = ["--data-dir", str(tmp_path / "data"), "--port", str(port), "--management-port", "0"]
    before = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, before[1]))
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "minicloud", *options],
            env=os.environ
            | {
                "MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin",
                "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret",
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, before)
    try:
        request = b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        assert _send(port, request).startswith(b"HTTP/1.1 403 ")
        with ExitStack() as clients:
            for _ in range(100):
                clients.enter_context(socket.create_connection(("127.0.0.1", port), timeout=5))
            assert _send(port, request).startswith(b"HTTP/1.1 403 ")
    finally:
        process.terminate()
        process.wait(timeout=10)


def _send(port: int, data: bytes, answer_within: float = 5) -> bytes:
    """Wait for the server to start, send it some bytes, and return the answer."""
    deadline = time.monotonic() + 15
    while True:
        try:
            connection = socket.create_connection(("127.0.0.1", port), timeout=5)
            break
        except ConnectionRefusedError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)
    with connection:
        connection.settimeout(answer_within)
        connection.sendall(data)
        return connection.recv(1000)


def test_server_refuses_data_from_an_interrupted_restore(tmp_path: Path) -> None:
    (tmp_path / "unfinished-restore").mkdir()

    result = subprocess.run(
        [sys.executable, "-m", "minicloud", "--data-dir", tmp_path],
        check=False,
        env=os.environ
        | {
            "MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin",
            "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 1
    assert "interrupted" in result.stderr
    assert [path.name for path in tmp_path.iterdir()] == ["unfinished-restore"]


@pytest.mark.parametrize("option", ["--port", "--management-port"])
def test_port_in_use_is_explained_in_one_line(tmp_path: Path, option: str) -> None:
    ports = {"--port": "0", "--management-port": "0"}
    with socket.create_server(("127.0.0.1", 0)) as other:
        ports[option] = str(other.getsockname()[1])
        result = subprocess.run(
            [
                *(sys.executable, "-m", "minicloud", "--data-dir", tmp_path / "data"),
                *itertools.chain(*ports.items()),
            ],
            check=False,
            env=os.environ
            | {
                "MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin",
                "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )

    assert result.returncode == 1
    [line] = (result.stdout + result.stderr).splitlines()
    assert line.startswith("minicloud: can't listen on port")
    assert "already in use" in line.lower()


def test_nothing_is_left_in_the_runtime_directory_after_stopping(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    log = tmp_path / "log"
    options = ["--data-dir", str(tmp_path / "data"), "--port", "0", "--management-port", "0"]
    environment = {
        "MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin",
        "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret",
        "XDG_RUNTIME_DIR": str(runtime),
    }
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "minicloud", *options],
            env=os.environ | environment,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    deadline = time.monotonic() + 10
    while not list(runtime.glob("*/api")):
        assert time.monotonic() < deadline, log.read_text()
        time.sleep(0.05)
    time.sleep(0.5)  # until it handles signals

    process.terminate()
    status = process.wait(timeout=10)

    assert status == 0
    assert list(runtime.iterdir()) == []
    [line] = log.read_text().splitlines()
    assert json.loads(line)["message"] == "starting"


@pytest.mark.parametrize("variable", ["XDG_RUNTIME_DIR", "TMPDIR"])
def test_server_starts_with_an_unusual_runtime_directory(tmp_path: Path, variable: str) -> None:
    """It may belong to someone else, or have a longer path than a socket may have."""
    directory = tmp_path / ("x" * 120)
    if variable == "TMPDIR":
        directory.mkdir()
    environment = os.environ | {
        "MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin",
        "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret",
        variable: str(directory),
    }
    if variable == "TMPDIR":
        environment.pop("XDG_RUNTIME_DIR", None)
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    options = ["--data-dir", str(tmp_path / "data"), "--port", str(port), "--management-port", "0"]
    process = subprocess.Popen(
        [sys.executable, "-m", "minicloud", *options],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        response = _send(port, b"not HTTP\r\n\r\n")
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=10)

    assert response.startswith(b"HTTP/1.1 400 "), output
    assert process.returncode == 0


def test_server_that_cannot_use_the_queue_of_events_is_unhealthy(tmp_path: Path) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    options = ["--data-dir", str(tmp_path / "data"), "--port", "0", "--management-port", str(port)]
    process = subprocess.Popen(
        [sys.executable, "-m", "minicloud", *options],
        env=os.environ
        | {
            "MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin",
            "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret",
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    request = b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
    try:
        assert _send(port, request).startswith(b"HTTP/1.1 200 ")
        path = tmp_path / "data" / "events" / "metadata.sqlite3"
        with closing(sqlite3.connect(path, isolation_level=None)) as other:
            other.execute("BEGIN EXCLUSIVE")
            # Longer than the server waits for a locked database.
            assert _send(port, request, answer_within=20).startswith(b"HTTP/1.1 503 ")
    finally:
        process.terminate()
        process.wait(timeout=15)
