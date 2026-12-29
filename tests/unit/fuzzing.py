"""What the property-based tests share: how many examples, strategies, and a whole gateway.

They must import `given` from here. As part of the other tests they always try the same few
examples, so that they can't fail at random. `make fuzz` tries many more, which differ each time.
"""

import asyncio
import functools
import json
import os
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from botocore.auth import S3SigV4Auth, SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from starlette.types import Message
from test_gateway import make_gateway

from minicloud.gateway import Gateway
from minicloud.gateway.xml import Element, parse
from minicloud.identity import AccessKey, Identity
from minicloud.storage import Storage

__all__ = [
    "ADMIN",
    "Answer",
    "Client",
    "any_text",
    "given",
    "json_values",
    "make_client",
    "matches",
    "texts",
    "usually",
]

FUZZ_EXAMPLES = os.environ.get("FUZZ_EXAMPLES")
# Time limits would fail at random on a busy machine. pytest's own limit stops a test that hangs.
no_time_limits = settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])
if FUZZ_EXAMPLES:
    settings.register_profile("fuzz", no_time_limits, max_examples=int(FUZZ_EXAMPLES))
    settings.load_profile("fuzz")
else:
    settings.register_profile(
        "repeatable", no_time_limits, max_examples=40, derandomize=True, database=None
    )
    settings.load_profile("repeatable")

ADMIN = AccessKey("admin", "secret")
REGION = "home-1"

# Everything that JSON can hold, halves of characters included.
any_text = st.text(st.characters(exclude_categories=[]))
finite = st.floats(allow_nan=False, allow_infinity=False)
json_values: st.SearchStrategy[Any] = st.recursive(
    st.none() | st.booleans() | st.integers() | finite | any_text,
    lambda values: st.lists(values, max_size=4) | st.dictionaries(any_text, values, max_size=4),
    max_leaves=8,
)


def usually[T](likely: st.SearchStrategy[T], other: st.SearchStrategy[T]) -> st.SearchStrategy[T]:
    """For one of several parts, so that all of them are often right at the same time."""
    return st.integers(0, 9).flatmap(lambda number: likely if number else other)


@dataclass(frozen=True)
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)

    def xml(self, root: str) -> Element:
        return parse(self.body, root)

    def check(self) -> None:
        """An error must be the client's fault, or name something that isn't implemented."""
        assert self.status < 500 or self.status == 501, self


class Client:
    """Sends signed requests that boto3 would refuse to send."""

    def __init__(self, gateway: Gateway, storage: Storage, identity: Identity) -> None:
        self._gateway = gateway
        self.storage = storage
        self.identity = identity

    def send(
        self,
        method: str,
        path: str = "/",
        query: str = "",
        body: bytes = b"",
        *,
        service: str = "s3",
        headers: dict[str, str] | None = None,
    ) -> Answer:
        """The path and query must be encoded as in the signature."""
        request = AWSRequest(method, f"http://localhost{path}?{query}", data=body)
        request.headers["Host"] = "localhost"
        request.headers["Content-Length"] = str(len(body))
        for name, value in (headers or {}).items():
            request.headers[name] = value
        request.context["payload_signing_enabled"] = True
        signer = S3SigV4Auth if service == "s3" else SigV4Auth
        signer(Credentials(ADMIN.id, ADMIN.secret), service, REGION).add_auth(request)
        return self.send_unsigned(method, path, query, body, headers=dict(request.headers.items()))

    def send_unsigned(
        self, method: str, path: str, query: str, body: bytes, *, headers: dict[str, str]
    ) -> Answer:
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode("latin-1"),
            "query_string": query.encode("latin-1"),
            "headers": [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in headers.items()
            ],
        }
        waiting = [body]
        sent: list[Message] = []

        async def receive() -> Message:
            if not waiting:
                # Like a real connection, stay silent until the client goes away.
                await asyncio.Event().wait()
            return {"type": "http.request", "body": waiting.pop(), "more_body": False}

        async def send(message: Message) -> None:
            sent.append(message)

        asyncio.run(self._gateway(scope, receive, send))
        return Answer(
            sent[0]["status"],
            {name.decode(): value.decode("latin-1") for name, value in sent[0]["headers"]},
            b"".join(message.get("body", b"") for message in sent[1:]),
        )

    def call(self, service: str, target: str, parameters: object) -> Answer:
        """Call an operation of a service whose requests are JSON."""
        body = json.dumps(parameters).encode()
        return self.send("POST", body=body, service=service, headers={"X-Amz-Target": target})


def texts(element: Element, name: str) -> list[str]:
    """Of all elements with a name, at any depth."""
    found = [element.text] if element.name == name else []
    return found + [text for child in element.children for text in texts(child, name)]


@contextmanager
def make_client() -> Iterator[Client]:
    """One for many examples, because starting a gateway takes long."""
    with (
        TemporaryDirectory() as directory,
        closing(Storage(Path(directory, "storage"))) as storage,
        closing(Identity(ADMIN, Path(directory, "identity"))) as identity,
        make_gateway(identity, storage) as gateway,
    ):
        storage.create_bucket("bucket")
        yield Client(gateway, storage, identity)


def matches(pattern: str, text: str) -> bool:
    """A simple model of patterns with * and ?, which would be too slow for the server."""

    @functools.cache
    def rest_matches(p: int, t: int) -> bool:
        if p == len(pattern):
            return t == len(text)
        if pattern[p] == "*":
            return rest_matches(p + 1, t) or (t < len(text) and rest_matches(p, t + 1))
        return t < len(text) and pattern[p] in ("?", text[t]) and rest_matches(p + 1, t + 1)

    return rest_matches(0, 0)
