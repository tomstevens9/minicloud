"""The management port, which is separate because any path on the API port could be a bucket.

It has the health check, the console and the doc site.
"""

import json
import logging
import time
import traceback
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.types import Receive, Scope, Send

from minicloud.console import Console
from minicloud.doc_site import DocSite
from minicloud.request_body import TrackedReceive, finish_body

_log = logging.getLogger("minicloud.management")


class Management:
    """The ASGI application. Each check raises an exception if its component can't work."""

    def __init__(
        self, checks: Sequence[Callable[[], None]], console: Console, doc_site: DocSite
    ) -> None:
        self._checks = checks
        self._console = console
        self._doc_site = doc_site

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        body = TrackedReceive(receive)
        request = Request(scope, body)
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
            if not body.finished:
                await finish_body(request, response)
            await response(scope, receive, send)
        except ClientDisconnect:
            entry["disconnected"] = True
        finally:
            entry["milliseconds"] = round((time.monotonic() - started) * 1000, 1)
            _log.info(json.dumps(entry))

    async def _respond(self, request: Request, entry: dict[str, object]) -> Response:
        path = request.scope["raw_path"]
        if path in (b"/console", b"/docs"):
            return RedirectResponse(f"{path.decode()}/")
        if path.startswith(b"/console/"):
            return await self._console.respond(request, entry)
        if path.startswith(b"/docs/"):
            return await self._doc_site.respond(request)
        if path != b"/health":
            return PlainTextResponse("not found", 404)
        if request.method not in ("GET", "HEAD"):
            return PlainTextResponse("method not allowed", 405, {"Allow": "GET, HEAD"})
        try:
            for check in self._checks:
                await run_in_threadpool(check)
        except Exception:  # noqa: BLE001
            # Whatever stops a check from working, the server isn't healthy. The reason is only
            # for the log, because anyone on this machine can ask.
            entry["exception"] = traceback.format_exc()
            return PlainTextResponse("unavailable", 503)
        return PlainTextResponse("ok")
