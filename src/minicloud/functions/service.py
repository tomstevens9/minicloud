"""The functions component as the others see it: the store, and running what is in it."""

import asyncio
import base64
import hashlib
import json
import logging
import platform
import sqlite3
import traceback
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from minicloud import container_image
from minicloud.functions.errors import (
    FunctionsUnavailable,
    RoleNotUsable,
    TooManyInvocations,
    as_unavailable,
)
from minicloud.functions.image import IMAGE
from minicloud.functions.models import Function, Invocation, Outcome, Page, Settings
from minicloud.functions.settings import MAX_EVENT, RUNTIME
from minicloud.functions.store import Store
from minicloud.identity import ACCOUNT, AccessKey, EntityNotFound, Identity
from minicloud.podman import (
    OutputTooLong,
    PodmanUnavailable,
    mount,
    podman,
    program,
    remove,
    run_container,
)

_log = logging.getLogger("minicloud.functions")

_SOURCES = Path(__file__).parent
_SUPERVISOR = (_SOURCES / "supervisor.py").read_text()
_WORKER = (_SOURCES / "worker.py").read_text()

# In the container.
_CODE = "/var/task"
_API_SOCKET = "/run/minicloud-api"
API_PORT = 9000
"""Where functions reach the API, whatever port the server itself has."""
_DATABASE_SOCKETS = "/run/minicloud-databases"
_USER = 1000
# The system's own directories come first, so that nothing in the function's code replaces them.
_SYSTEM_LIBRARIES = (
    f"/usr/local/lib:/lib/{platform.machine()}-linux-gnu:/usr/lib/{platform.machine()}-linux-gnu"
)

_MAX_PROCESSES = 256
_TEMPORARY_FILES = "512m"

# The supervisor stops a function in time. If it can't, the server does after this much longer,
# which allows for starting the container on a busy machine and importing the function's modules.
_EXTRA_SECONDS = 40
_MAX_HEADER = 64 * 1024


class Functions:
    """Methods that are not `async` may block on the disk, and are safe to use from threads."""

    def __init__(
        self,
        directory: Path,
        identity: Identity,
        region: str,
        api_socket: Path,
        database_sockets: Path,
        min_free: int = 0,
        max_running: int = 10,
    ) -> None:
        """Containers use the API through `api_socket`. Something else has to listen on it.

        `database_sockets` is a directory with a socket for each port that they can connect to,
        which are named after the ports.
        """
        self.max_running = max_running
        self._slots = asyncio.Semaphore(max_running)
        self._store = Store(directory, min_free)
        self._identity = identity
        self._region = region
        self._api_socket = api_socket
        self._database_sockets = database_sockets
        # Says which containers are this server's. Others may be running on the same machine.
        self._id = hashlib.sha256(bytes(directory.resolve())).hexdigest()[:32]

        # Without this file, no function has ever run, and there is no need to bother Podman.
        # Whether there are functions says nothing, because one can be deleted while it runs.
        self._used = directory / "used-containers"

    def close(self) -> None:
        self._store.close()

    def check(self) -> None:
        """Raise an exception unless this component can work. It can without running functions."""
        self._store.check()

    def create(self, name: str, settings: Settings, code: bytes) -> Function:
        return self._store.create(name, settings, code)

    def get(self, name: str) -> Function:
        return self._store.get(name)

    def list_functions(self, *, after: str = "", limit: int) -> Page[Function]:
        """List functions whose names sort after `after`."""
        return self._store.list_functions(after=after, limit=limit)

    def update_code(self, name: str, code: bytes) -> Function:
        return self._store.update_code(name, code)

    def update_settings(self, name: str, change: Callable[[Settings], Settings]) -> Function:
        """Replace a function's settings with what `change` makes of them. It must not block.

        Invocations that have started keep the old ones.
        """
        return self._store.update_settings(name, change)

    def delete(self, name: str) -> None:
        self._store.delete(name)

    def recent_invocations(self, name: str) -> list[Invocation]:
        """The latest invocations of a function that have ended, starting with the last."""
        return self._store.recent_invocations(name)

    async def remove_containers(self) -> None:
        """Remove all containers of this server, such as those left when one was killed."""
        if not self._used.exists():
            return
        try:
            program()
        except PodmanUnavailable:
            return
        with as_unavailable():
            listing = await podman(
                "ps", "--all", "--quiet", "--filter", f"label=minicloud.server={self._id}"
            )
            await remove(listing.split())

    def arn(self, name: str) -> str:
        return f"arn:aws:lambda:{self._region}:{ACCOUNT}:function:{name}"

    async def invoke(
        self, name: str, arn: str, event: bytes, request_id: str, *, wait: bool = False
    ) -> Outcome:
        """Run a function in a new container. `event` must be JSON.

        If too many are running already, this either waits or raises TooManyInvocations.
        """
        if not wait and self._slots.locked():
            raise TooManyInvocations("Too many functions are running. Try again later.")
        async with self._slots:
            return await self._invoke(name, arn, event, request_id)

    async def _invoke(self, name: str, arn: str, event: bytes, request_id: str) -> Outcome:
        function, code = await run_in_threadpool(self._store.hold, name)
        try:
            await run_in_threadpool(self._used.touch)
            directory = await run_in_threadpool(self._store.code.unpacked, code)
            try:
                session = await run_in_threadpool(
                    self._identity.start_session, function.settings.role
                )
            except EntityNotFound:
                raise RoleNotUsable(
                    "The function's role no longer exists, or doesn't trust Lambda."
                ) from None
            try:
                outcome = await self._run(function, arn, directory, session, event, request_id)
            finally:
                # The credentials are of no use to anyone from now on.
                self._identity.end_session(session)
            await run_in_threadpool(self._record, name, request_id, outcome)
            return outcome
        finally:
            await asyncio.shield(run_in_threadpool(self._store.code.let_go, code))

    def _record(self, name: str, request_id: str, outcome: Outcome) -> None:
        try:
            self._store.record_invocation(name, request_id, outcome)
        except (OSError, sqlite3.Error):
            # The function has run, so whoever is waiting still has to get the result.
            entry = {"function": name, "exception": traceback.format_exc()}
            _log.warning(json.dumps(entry))

    async def _run(
        self,
        function: Function,
        arn: str,
        code: Path,
        session: AccessKey,
        event: bytes,
        request_id: str,
    ) -> Outcome:
        settings = function.settings
        # Passed as input, because every user of the machine can see a program's arguments.
        task = {
            "memory": settings.memory * 1024 * 1024,
            "timeout": settings.timeout,
            "max_payload": MAX_EVENT,
            "request_id": request_id,
            "api_socket": _API_SOCKET,
            "api_port": API_PORT,
            "database_sockets": _DATABASE_SOCKETS,
            "environment": self._environment(function, session, request_id),
            "worker_source": _WORKER,
            "worker": {
                "handler": settings.handler,
                "timeout": settings.timeout,
                "context": {
                    "function_name": function.name,
                    "function_version": "$LATEST",
                    "invoked_function_arn": arn,
                    "memory_limit_in_mb": str(settings.memory),
                    "aws_request_id": request_id,
                    "log_group_name": _log_group(function),
                    "log_stream_name": request_id,
                    "identity": None,
                    "client_context": None,
                },
            },
        }
        with as_unavailable():
            try:
                return await self._start(
                    function, code, json.dumps(task).encode() + b"\n" + event, request_id
                )
            except (FunctionsUnavailable, PodmanUnavailable):
                # Podman's own message about this isn't much help.
                await container_image.require(IMAGE, "functions")
                raise

    async def _start(self, function: Function, code: Path, task: bytes, request_id: str) -> Outcome:
        try:
            async with asyncio.timeout(function.settings.timeout + _EXTRA_SECONDS):
                finished = await run_container(
                    f"minicloud-{uuid.uuid4().hex}",
                    self._options(function, code),
                    [IMAGE.name, "python", "-I", "-c", _SUPERVISOR],
                    task,
                    MAX_EVENT + _MAX_HEADER,
                )
        except TimeoutError:
            message = f"Task timed out after {function.settings.timeout:.2f} seconds"
            return _failure("Sandbox.Timedout", message, request_id)
        except OutputTooLong:
            # Only a function that interferes with the supervisor can do this.
            return _failure("Runtime.ExitError", "Runtime gave no valid response", request_id)
        header, _, payload = finished.output.partition(b"\n")
        try:
            answer = json.loads(header)
            if not answer["limited"]:
                raise FunctionsUnavailable(
                    "Podman ignores the limits on containers. In a systemd service, it needs "
                    "Delegate=yes and DelegateSubgroup="
                )
            return Outcome(payload, bool(answer["failed"]), base64.b64decode(answer["log"]))
        except (ValueError, KeyError, TypeError):
            # The supervisor was killed, most likely because the container ran out of memory.
            status = "signal: killed" if finished.status == 137 else "no response"
            return _failure("Runtime.ExitError", f"Runtime exited with error: {status}", request_id)

    def _options(self, function: Function, code: Path) -> Sequence[str]:
        memory = f"{function.settings.memory}m"
        return [
            f"--label=minicloud.function={function.name}",
            f"--label=minicloud.server={self._id}",
            "--pull=never",
            # The end of the log comes with the answer. Podman would keep all of it on the disk.
            "--log-driver=none",
            "--http-proxy=false",
            "--network=none",
            f"--user={_USER}:{_USER}",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--read-only",
            "--read-only-tmpfs=false",
            f"--tmpfs=/tmp:rw,nosuid,nodev,mode=1777,size={_TEMPORARY_FILES}",
            f"--memory={memory}",
            # Memory and swap together, so this allows no swap.
            f"--memory-swap={memory}",
            f"--pids-limit={_MAX_PROCESSES}",
            "--cpus=1",
            f"--workdir={_CODE}",
            mount(code, _CODE),
            mount(self._api_socket, _API_SOCKET),
            mount(self._database_sockets, _DATABASE_SOCKETS),
        ]

    def _environment(
        self, function: Function, session: AccessKey, request_id: str
    ) -> dict[str, str]:
        settings = function.settings
        return {
            "PATH": "/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": "C.UTF-8",
            "TZ": ":UTC",
            "LD_LIBRARY_PATH": f"{_SYSTEM_LIBRARIES}:{_CODE}:{_CODE}/lib",
            "AWS_ENDPOINT_URL": f"http://127.0.0.1:{API_PORT}",
            **settings.environment,
            "_HANDLER": settings.handler,
            "AWS_ACCESS_KEY_ID": session.id,
            "AWS_SECRET_ACCESS_KEY": session.secret,
            "AWS_SESSION_TOKEN": session.token or "",
            "AWS_REGION": self._region,
            "AWS_DEFAULT_REGION": self._region,
            "AWS_EXECUTION_ENV": f"AWS_Lambda_{RUNTIME}",
            "AWS_LAMBDA_INITIALIZATION_TYPE": "on-demand",
            "AWS_LAMBDA_LOG_GROUP_NAME": _log_group(function),
            "AWS_LAMBDA_LOG_STREAM_NAME": request_id,
            "AWS_LAMBDA_FUNCTION_NAME": function.name,
            "AWS_LAMBDA_FUNCTION_VERSION": "$LATEST",
            "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": str(settings.memory),
            "LAMBDA_TASK_ROOT": _CODE,
        }


def _log_group(function: Function) -> str:
    return f"/aws/lambda/{function.name}"


def _failure(error_type: str, message: str, request_id: str) -> Outcome:
    message = f"RequestId: {request_id} Error: {message}"
    payload = json.dumps({"errorType": error_type, "errorMessage": message}).encode()
    return Outcome(payload, True, f"{message}\n".encode())
