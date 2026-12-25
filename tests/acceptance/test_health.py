"""The health check on the management port.

SPEC.md: "It needs no credentials and reveals nothing but whether the server is working."

    GET /health    200 "ok", or 503 "unavailable"
"""

from __future__ import annotations

import socket
import sqlite3
from contextlib import closing
from http.client import HTTPConnection
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from conftest import Installation, Server


def get(url: str, path: str) -> tuple[int, bytes]:
    # Longer than the 5 seconds for which the server waits for a locked database.
    with closing(HTTPConnection(urlsplit(url).netloc, timeout=20)) as connection:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read()


def test_working_server_is_healthy(server: Server) -> None:
    assert get(server.management_url, "/health") == (200, b"ok")


@pytest.mark.parametrize("component", ["storage", "identity"])
def test_server_that_cannot_use_a_database_is_unhealthy(
    installation: Installation, component: str
) -> None:
    """Locking a database makes real requests fail. The answer doesn't say what is wrong."""
    path = installation.data_dir / component / "metadata.sqlite3"
    with (
        installation.run() as server,
        closing(sqlite3.connect(path, isolation_level=None)) as other,
    ):
        assert get(server.management_url, "/health") == (200, b"ok")

        other.execute("BEGIN EXCLUSIVE")
        assert get(server.management_url, "/health") == (503, b"unavailable")

        other.execute("ROLLBACK")
        assert get(server.management_url, "/health") == (200, b"ok")


def test_nothing_else_is_on_the_management_port(server: Server) -> None:
    status, _ = get(server.management_url, "/")
    assert status == 404


def test_management_port_does_not_serve_aws_requests(server: Server) -> None:
    s3 = server.client()
    s3.meta.events.register(
        "before-send.s3",
        lambda request, **_: setattr(
            request, "url", request.url.replace(server.endpoint_url, server.management_url)
        ),
    )

    with pytest.raises(ClientError) as caught:
        s3.list_buckets()

    assert caught.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404


def test_api_port_has_no_health_check(server: Server) -> None:
    """There, /health is a bucket, so it needs a signature like any other."""
    status, _ = get(server.endpoint_url, "/health")
    assert status == 403


def test_management_port_only_listens_on_127_0_0_1(server: Server) -> None:
    """On Linux 127.0.0.2 is also this machine, so it answers if the server listens everywhere."""
    port = urlsplit(server.management_url).port

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.2", port or 0), timeout=5)
