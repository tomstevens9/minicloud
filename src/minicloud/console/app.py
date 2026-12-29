"""Decides who is asking and which page answers."""

import hmac
import traceback
from collections.abc import Callable, Sequence
from urllib.parse import parse_qsl, unquote, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from minicloud.console import buckets, functions, pages, people, services
from minicloud.console.errors import (
    BadRequest,
    ConsoleError,
    FromAnotherSite,
    MethodNotAllowed,
    NotAllowed,
    PageNotFound,
    TooLarge,
)
from minicloud.console.sessions import COOKIE, Sessions
from minicloud.console.uploads import upload
from minicloud.console.visit import Visit
from minicloud.events import EventNotFound, Events
from minicloud.functions import FunctionNotFound, Functions
from minicloud.identity import AccessKey, EntityNotFound, Identity
from minicloud.services import ClusterNotFound, ServiceNotFound, Services
from minicloud.storage import (
    BucketNotFound,
    InsufficientStorage,
    InvalidKey,
    KeyTooLong,
    ObjectNotFound,
    Storage,
)

_MAX_FORM = 64 * 1024
_WRONG_KEY = "Wrong access key ID or secret."

_REFUSALS: dict[type[Exception], tuple[int, str]] = {
    BucketNotFound: (404, "There is no bucket with that name."),
    ObjectNotFound: (404, "There is no object with that name. It may have been deleted."),
    EntityNotFound: (404, "There is no user or role with that name."),
    FunctionNotFound: (404, "There is no function with that name."),
    EventNotFound: (404, "This event isn't there any more. It may have been retried or deleted."),
    ClusterNotFound: (404, "There is no cluster with that name."),
    ServiceNotFound: (404, "There is no service with that name."),
    InsufficientStorage: (507, "The disk is nearly full, so nothing was stored."),
    InvalidKey: (400, "An object can't have that name."),
    KeyTooLong: (400, "The object's name is too long."),
}

# By method and path. None stands for a name, which the page is about.
_Path = tuple[str | None, ...]
_ROUTES: dict[tuple[str, _Path], Callable[[Visit], Response]] = {
    ("GET", ("buckets",)): buckets.show_buckets,
    ("GET", ("buckets", None)): buckets.show_objects,
    ("GET", ("buckets", None, "download")): buckets.download,
    ("GET", ("buckets", None, "delete")): buckets.ask_to_delete,
    ("POST", ("buckets", None, "delete")): buckets.delete,
    ("GET", ("users",)): people.show_users,
    ("GET", ("users", None)): people.show_user,
    ("GET", ("roles",)): people.show_roles,
    ("GET", ("roles", None)): people.show_role,
    ("GET", ("functions",)): functions.show_functions,
    ("GET", ("functions", None)): functions.show_function,
    ("GET", ("services",)): services.show_services,
    ("GET", ("services", None)): services.show_service,
    ("GET", ("failed-events",)): functions.show_failed_events,
    ("POST", ("failed-events", None, "retry")): functions.retry,
    ("GET", ("failed-events", None, "delete")): functions.ask_to_delete,
    ("POST", ("failed-events", None, "delete")): functions.delete,
}


class Console:
    def __init__(
        self,
        identity: Identity,
        storage: Storage,
        functions: Functions,
        events: Events,
        services: Services,
        region: str,
    ) -> None:
        self._identity = identity
        self._storage = storage
        self._functions = functions
        self._events = events
        self._services = services
        self._region = region
        self._sessions = Sessions()

    async def respond(self, request: Request, entry: dict[str, object]) -> Response:
        """Answer a request for a path that starts with /console/.

        `entry` is what will be logged about it, and must have the request's ID.
        """
        key = None
        try:
            if request.method not in ("GET", "HEAD", "POST"):
                raise MethodNotAllowed(f"The console doesn't support {request.method}.")
            path = _split_path(request.scope["raw_path"])
            if path == ("style.css",):
                return pages.style()
            # Before anything else, because the browser sends the cookie with these too.
            if request.method == "POST" and not _is_from_console(request):
                raise FromAnotherSite
            if path == ("sign-in",) and request.method == "POST":
                return await self._sign_in(request)
            token = request.cookies.get(COOKIE, "")
            key = await self._signed_in(token)
            if key is None:
                return pages.page("sign_in.html", alert=None)
            if path == ("sign-out",) and request.method == "POST":
                self._sessions.end(token)
                response = pages.redirect(pages.ROOT)
                response.delete_cookie(COOKIE, path=pages.ROOT)
                return response
            return await self._show(request, key, path, str(entry["request_id"]))
        except ClientDisconnect:
            raise
        except Exception as error:  # noqa: BLE001
            # Whatever went wrong, the browser gets a page, and the log says what it was.
            status, message = _describe(error)
            if isinstance(error, NotAllowed):
                entry["refused"] = error.action
            if status == 500:
                entry["exception"] = traceback.format_exc()
            return pages.page("error.html", status, alert=message, signed_in=key is not None)

    async def _show(
        self, request: Request, key: AccessKey, path: Sequence[str], request_id: str
    ) -> Response:
        if not path:
            return pages.redirect(pages.address("buckets"))
        method = "GET" if request.method == "HEAD" else request.method
        visit = Visit(
            self._identity,
            self._storage,
            self._functions,
            self._events,
            self._services,
            self._region,
            request,
            request_id,
            key,
            path[1:2],
            request.query_params,
        )
        if method == "POST" and len(path) == 2 and path[0] == "buckets":
            return await upload(visit)
        pattern = tuple(None if number == 1 else part for number, part in enumerate(path))
        show = _ROUTES.get((method, pattern))
        if show is None:
            raise PageNotFound("There is no such page.")
        return await run_in_threadpool(show, visit)

    async def _signed_in(self, token: str) -> AccessKey | None:
        """The access key of the person who is asking, unless it has been deleted."""
        access_key_id = self._sessions.find(token)
        if access_key_id is None:
            return None
        return await run_in_threadpool(self._identity.find_access_key, access_key_id)

    async def _sign_in(self, request: Request) -> Response:
        form = await _read_form(request)
        key = await run_in_threadpool(self._identity.find_access_key, form.get("access-key-id", ""))
        secret = form.get("secret-access-key", "")
        # Temporary keys belong to functions, not to people.
        if (
            key is None
            or key.token is not None
            or not hmac.compare_digest(key.secret.encode(), secret.encode())
        ):
            return pages.page("sign_in.html", 403, alert=_WRONG_KEY)
        response = pages.redirect(pages.address("buckets"))
        response.set_cookie(
            COOKIE,
            self._sessions.start(key.id),
            path=pages.ROOT,
            httponly=True,
            samesite="strict",
        )
        return response


def _is_from_console(request: Request) -> bool:
    """Whether a page of the console sent this, and not another site in the same browser.

    Browsers say where every POST comes from. SameSite cookies aren't enough, because all ports of
    a machine count as the same site.
    """
    origin = request.headers.get("origin", "")
    try:
        return bool(origin) and urlsplit(origin).netloc == request.headers.get("host")
    except ValueError:
        return False


def _split_path(raw_path: bytes) -> tuple[str, ...]:
    """The names in a path, after /console/."""
    path = raw_path.decode("latin-1").removeprefix(pages.ROOT).removesuffix("/")
    if not path:
        return ()
    try:
        return tuple(unquote(part, errors="strict") for part in path.split("/"))
    except UnicodeDecodeError:
        raise PageNotFound("There is no such page.") from None


async def _read_form(request: Request) -> dict[str, str]:
    """The fields of a small form."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_FORM:
            raise TooLarge("The form is too large.")
    try:
        return dict(parse_qsl(body.decode("ascii"), errors="strict"))
    except ValueError:
        raise BadRequest("The form isn't valid.") from None


def _describe(error: Exception) -> tuple[int, str]:
    if isinstance(error, ConsoleError):
        return error.status, str(error)
    return _REFUSALS.get(type(error), (500, "Something went wrong. The server's log says what."))
