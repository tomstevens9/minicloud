"""The management port, which is separate because any path on the API port could be a bucket."""

import json
import logging
import time
import traceback
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import Receive, Scope, Send

_log = logging.getLogger("minicloud.management")


class Management:
    """The ASGI application. Each check raises an exception if its component can't work."""

    def __init__(self, checks: Sequence[Callable[[], None]]) -> None:
        self._checks = checks

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        started = time.monotonic()
        entry: dict[str, object] = {
            "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "request_id": uuid.uuid4().hex.upper(),
            "method": request.method,
            "path": scope["raw_path"].decode("latin-1"),
        }
        try:
            response = await self._respond(request, entry)
            entry["status"] = response.status_code
            await response(scope, receive, send)
        finally:
            entry["milliseconds"] = round((time.monotonic() - started) * 1000, 1)
            _log.info(json.dumps(entry))

    async def _respond(self, request: Request, entry: dict[str, object]) -> Response:
        if request.url.path != "/health":
            return PlainTextResponse("not found", 404)
        if request.method not in ("GET", "HEAD"):
            return PlainTextResponse("method not allowed", 405, {"Allow": "GET, HEAD"})
        try:
            for check in self._checks:
                await run_in_threadpool(check)
        except Exception:
            # The reason is only for the log, because anyone on this machine can ask.
            entry["exception"] = traceback.format_exc()
            return PlainTextResponse("unavailable", 503)
        return PlainTextResponse("ok")
