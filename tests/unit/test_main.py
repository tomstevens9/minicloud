"""The server as a process, for what the acceptance tests don't cover."""

import json
import os
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path


def test_files_are_private_and_every_log_line_is_structured(tmp_path: Path) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "minicloud", "--data-dir", tmp_path / "data", "--port", str(port)],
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
    [line] = [json.loads(line) for line in output.splitlines()]
    assert line["message"] == "Invalid HTTP request received."
    assert line["level"] == "WARNING"


def _send(port: int, data: bytes) -> bytes:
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
        connection.sendall(data)
        return connection.recv(1000)
