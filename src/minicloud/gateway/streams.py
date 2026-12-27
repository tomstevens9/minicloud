"""Bodies that are too large for the memory."""

from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from typing import Protocol

from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

# Moving work to a thread has a cost, so bodies are handled in pieces of about this size.
_CHUNK = 1024 * 1024


class Readable(Protocol):
    def read(self, size: int, /) -> bytes: ...

    def close(self) -> None: ...


async def write_body(
    stream: AsyncIterator[bytes], write: Callable[[bytes | bytearray], None]
) -> None:
    """Pass a request's body on in pieces. `write` may block."""
    waiting = bytearray()
    async for chunk in stream:
        waiting += chunk
        if len(waiting) >= _CHUNK:
            await run_in_threadpool(write, waiting)
            waiting = bytearray()
    await run_in_threadpool(write, waiting)


class FileResponse(StreamingResponse):
    """Sends part of an open file, and always closes it, even if the client goes away."""

    def __init__(
        self, file: Readable, length: int, status: int, headers: Mapping[str, str]
    ) -> None:
        super().__init__(_read(file, length), status, headers)
        self._file = file

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._file.close()


def _read(file: Readable, length: int) -> Iterator[bytes]:
    while length and (chunk := file.read(min(_CHUNK, length))):
        length -= len(chunk)
        yield chunk
