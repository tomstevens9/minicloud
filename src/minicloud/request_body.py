"""Request bodies that nothing has read, on either port."""

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Message, Receive

# Unread bodies up to this size are read and thrown away so that the connection can be reused.
_MAX_DISCARDED_BODY = 1024 * 1024


class TrackedReceive:
    """Passes on the request body, and notes when the end of it has arrived."""

    def __init__(self, receive: Receive) -> None:
        self._receive = receive
        self.finished = False

    async def __call__(self) -> Message:
        message = await self._receive()
        if message["type"] == "http.request" and not message.get("more_body", False):
            self.finished = True
        return message


async def finish_body(request: Request, response: Response) -> None:
    """Deal with a body that was not read, which would be mistaken for the next request."""
    # A chunked body doesn't say how long it is, so it could go on for ever.
    chunked = "transfer-encoding" in request.headers
    length = int(request.headers.get("content-length", "0"))
    if length == 0 and not chunked:
        return
    # A client that sent Expect is waiting for permission to send its body, so there is nothing
    # to read. It gets the refusal instead.
    if "expect" not in request.headers and not chunked and length <= _MAX_DISCARDED_BODY:
        async for _ in request.stream():
            pass
    else:
        response.headers["connection"] = "close"
