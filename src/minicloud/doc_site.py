"""Serves the doc site, which `make docs` builds from the Markdown files."""

from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

_PATH = "/docs"
_MISSING = (
    "There is no doc site here. Build it with `make docs`, and start the server with --docs-dir.\n"
)

# The site's own scripts, for searching, are in its pages. Nothing may come from anywhere else.
_HEADERS = {
    "Content-Security-Policy": "default-src 'self' 'unsafe-inline' data:; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
}


class DocSite:
    def __init__(self, directory: Path | None) -> None:
        self._directory = directory
        self._files = StaticFiles(directory=directory, html=True, check_dir=False)

    async def respond(self, request: Request) -> Response:
        """Answer a request for a path that starts with /docs/."""
        if request.method not in ("GET", "HEAD"):
            return PlainTextResponse("method not allowed", 405, {"Allow": "GET, HEAD"})
        if not await run_in_threadpool(self._is_built):
            return PlainTextResponse(_MISSING, 404)
        scope: Scope = {**request.scope, "root_path": _PATH}
        try:
            response = await self._files.get_response(self._files.get_path(scope), scope)
        except HTTPException as error:
            return PlainTextResponse(error.detail, error.status_code)
        response.headers.update(_HEADERS)
        return response

    def _is_built(self) -> bool:
        return self._directory is not None and (self._directory / "index.html").is_file()
