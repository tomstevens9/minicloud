"""How the server behaves as a process: memory, files, network and logs.

These come from "Requirements for every milestone" in SPEC.md rather than from AWS.
"""

from __future__ import annotations

import hashlib
import io
import re
import socket
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest
from botocore.awsrequest import AWSPreparedRequest

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer
    from conftest import Installation, Server

MIB = 1024 * 1024
GIB = 1024 * MIB


class GeneratedFile(io.RawIOBase):
    """A large file whose contents are made up as they are read, to avoid using disk space.

    Every block is different and looks random, so missing, repeated or reordered data is detected.
    """

    def __init__(self, size: int) -> None:
        self._size = size
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        start = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self._size}[whence]
        self._position = start + offset
        return self._position

    def readinto(self, buffer: WriteableBuffer, /) -> int:
        view = memoryview(buffer).cast("B")
        block_number, offset = divmod(self._position, MIB)
        block = hashlib.shake_128(block_number.to_bytes(8, "big")).digest(MIB)
        length = max(0, min(len(view), MIB - offset, self._size - self._position))
        view[:length] = block[offset : offset + length]
        self._position += length
        return length


def peak_memory(process_id: int) -> int:
    """The most physical memory the process has ever used, in bytes."""
    status = Path(f"/proc/{process_id}/status").read_text()
    match = re.search(r"^VmHWM:\s+(\d+) kB$", status, re.MULTILINE)
    assert match
    return int(match[1]) * 1024


@pytest.mark.timeout(600)
def test_1_gb_object_uses_under_200_mb_of_memory(installation: Installation) -> None:
    sent, received = hashlib.sha256(), hashlib.sha256()
    original = GeneratedFile(GIB)
    while chunk := original.read(MIB):
        sent.update(chunk)

    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="bucket")
        s3.put_object(Bucket="bucket", Key="key", Body=io.BufferedReader(GeneratedFile(GIB), MIB))
        for chunk in s3.get_object(Bucket="bucket", Key="key")["Body"].iter_chunks(MIB):
            received.update(chunk)
        peak = peak_memory(server.process_id)

    assert received.digest() == sent.digest()
    assert peak < 200 * MIB


def test_names_never_become_file_names(installation: Installation) -> None:
    root = installation.data_dir.parent
    with installation.run() as server:
        s3 = server.client()
        s3.create_bucket(Bucket="recognisable-bucket")
        s3.put_object(Bucket="recognisable-bucket", Key="recognisable-key", Body=b"body")
        s3.put_object(
            Bucket="recognisable-bucket", Key="a/b/../../recognisable-folder/file", Body=b"body"
        )

    assert {path.name for path in root.iterdir()} == {"data", "server.log"}
    paths = [str(path.relative_to(root)) for path in installation.data_dir.rglob("*")]
    assert paths
    assert not [path for path in paths if "recognisable" in path]


def test_server_only_listens_on_127_0_0_1(server: Server) -> None:
    """On Linux 127.0.0.2 is also this machine, so it answers if the server listens everywhere."""
    port = urlsplit(server.endpoint_url).port

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.2", port or 0), timeout=5)


def test_each_request_is_logged_once_without_secrets(installation: Installation) -> None:
    signatures = []

    def record_signature(request: AWSPreparedRequest, **_: Any) -> None:
        signatures.append(str(request.headers["Authorization"]).rpartition("Signature=")[2])

    with installation.run() as server:
        s3 = server.client()
        s3.meta.events.register("before-send.s3", record_signature)
        responses = [
            s3.create_bucket(Bucket="bucket")["ResponseMetadata"],
            s3.put_object(Bucket="bucket", Key="key", Body=b"confidential")["ResponseMetadata"],
            s3.get_object(Bucket="bucket", Key="key")["ResponseMetadata"],
        ]
        secret = server.secret_access_key

    log = installation.log_path.read_text()
    request_ids = [response["RequestId"] for response in responses]
    assert len(set(request_ids)) == 3
    for request_id in request_ids:
        assert len([line for line in log.splitlines() if request_id in line]) == 1
    assert len(signatures) == 3
    for private in (secret, "confidential", *signatures):
        assert private not in log
