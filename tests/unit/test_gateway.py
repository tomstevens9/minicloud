"""The ASGI application on its own, for requests that boto3 never sends."""

import asyncio
from pathlib import Path

from starlette.types import Message

from minicloud.gateway import Gateway
from minicloud.identity import AccessKey, Identity
from minicloud.storage import Storage


def test_refusal_does_not_wait_for_an_endless_body(tmp_path: Path) -> None:
    storage = Storage(tmp_path)
    gateway = Gateway(Identity(AccessKey("admin", "secret")), storage, "home-1")
    scope = {
        "type": "http",
        "method": "PUT",
        "path": "/bucket/key",
        "raw_path": b"/bucket/key",
        "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"transfer-encoding", b"chunked")],
    }
    received = 0
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal received
        received += 1
        assert received < 5000, "the server is still reading"
        return {"type": "http.request", "body": b"x" * 1024, "more_body": True}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(gateway(scope, receive, send))
    storage.close()

    assert sent[0]["status"] == 403
    # Otherwise the rest of the body would be mistaken for the next request.
    assert (b"connection", b"close") in sent[0]["headers"]
