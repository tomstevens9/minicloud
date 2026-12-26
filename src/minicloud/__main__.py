"""Starts the server, or copies its data.

python -m minicloud --data-dir DIR --port PORT
python -m minicloud backup --data-dir DIR FILE
python -m minicloud restore --data-dir DIR FILE
python -m minicloud build-runtime
"""

import asyncio
import json
import logging
import os
import shutil
import signal
import socket
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import FrameType

import uvicorn
from starlette.types import ASGIApp

from minicloud import functions, identity, storage
from minicloud.backup import BackupError, back_up, is_unfinished, restore
from minicloud.database import NewerDataDirectory
from minicloud.functions import Functions, FunctionsUnavailable
from minicloud.gateway import Gateway
from minicloud.identity import AccessKey, Identity
from minicloud.logs import configure_logging
from minicloud.management import Management
from minicloud.settings import (
    SettingsError,
    load_build_settings,
    load_copy_settings,
    load_settings,
)
from minicloud.storage import DataDirectoryInUse, Storage

_log = logging.getLogger("minicloud.server")

_MAX_CLEANING_SECONDS = 15


def main() -> None:
    # Everything that is created is readable only by its own user.
    os.umask(0o077)
    arguments = sys.argv[1:]
    if arguments[:1] in (["backup"], ["restore"]):
        _copy(arguments[0], arguments[1:])
    elif arguments[:1] == ["build-runtime"]:
        _build_runtime(arguments[1:])
    else:
        _start(arguments)


def _copy(command: str, arguments: Sequence[str]) -> None:
    try:
        settings = load_copy_settings(command, arguments)
    except SettingsError as error:
        sys.exit(f"minicloud: {error}")
    try:
        if command == "backup":
            components = {
                "storage": storage.snapshot,
                "identity": identity.snapshot,
                "functions": functions.snapshot,
            }
            back_up(settings.data_dir, settings.file, components, settings.min_free)
        else:
            restore(settings.data_dir, settings.file)
    except NewerDataDirectory:
        sys.exit(f"minicloud: {settings.data_dir} was written by a newer version of minicloud")
    except (BackupError, OSError, sqlite3.Error) as error:
        sys.exit(f"minicloud: {error}")


def _build_runtime(arguments: Sequence[str]) -> None:
    update = load_build_settings(arguments)
    try:
        built = asyncio.run(functions.build_image(update=update))
    except FunctionsUnavailable as error:
        sys.exit(f"minicloud: {error}")
    print("built the image" if built else "there is an image already")


def _start(arguments: Sequence[str]) -> None:
    try:
        settings = load_settings(arguments, os.environ)
    except SettingsError as error:
        sys.exit(f"minicloud: {error}")

    configure_logging()
    if is_unfinished(settings.data_dir):
        sys.exit(
            f"minicloud: restoring to {settings.data_dir} was interrupted. "
            "Remove everything in it, and restore again"
        )
    admin = AccessKey(settings.admin_access_key_id, settings.admin_secret_access_key)
    signal.signal(signal.SIGTERM, _exit)
    runtime_dir = _make_runtime_dir()
    try:
        try:
            # First, because it makes sure that no other server is using the data directory.
            objects = Storage(settings.data_dir / "storage", settings.min_free)
            users = Identity(admin, settings.data_dir / "identity")
            code = Functions(
                settings.data_dir / "functions",
                users,
                settings.region,
                runtime_dir / "api",
                settings.min_free,
            )
        except DataDirectoryInUse:
            sys.exit(f"minicloud: another server is already using {settings.data_dir}")
        except NewerDataDirectory:
            sys.exit(f"minicloud: {settings.data_dir} was written by a newer version of minicloud")

        # Opened here because uvicorn reports a port that is already in use with a long traceback.
        api_sockets = [
            _listen(settings.host, settings.port),
            _listen_for_functions(runtime_dir / "api"),
        ]
        management_socket = _listen(settings.host, settings.management_port)
        gateway = Gateway(users, objects, code, settings.region)
        management = Management([objects.check, users.check, code.check])
        asyncio.run(_serve(code, (gateway, api_sockets), (management, [management_socket])))
    finally:
        shutil.rmtree(runtime_dir, ignore_errors=True)


def _make_runtime_dir() -> Path:
    """A new directory for the socket that functions reach the API through."""
    # Missing or someone else's, if the variable was kept when changing to another user.
    with suppress(OSError):
        return Path(tempfile.mkdtemp(prefix="minicloud-", dir=os.environ.get("XDG_RUNTIME_DIR")))
    try:
        return Path(tempfile.mkdtemp(prefix="minicloud-"))
    except OSError as error:
        sys.exit(f"minicloud: can't make a temporary directory: {error}")


def _exit(_signal: int, _frame: FrameType | None) -> None:
    """Stop normally. Once uvicorn has stopped, it sends the process the signal again, which would
    otherwise end it before it has cleaned up."""
    # Not 143, as shells report this signal, because systemd takes that for a failure.
    sys.exit(0)


def _listen(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        return socket.create_server((host, port), family=family)
    except OSError as error:
        sys.exit(f"minicloud: can't listen on port {port} of {host}: {error.strerror}")


def _listen_for_functions(path: Path) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX)
    # A socket's path may have only about 100 characters. This one is short, wherever it leads.
    directory = os.open(path.parent, os.O_PATH)
    try:
        listener.bind(f"/proc/self/fd/{directory}/{path.name}")
    finally:
        os.close(directory)
    # Containers run as another user. Only this server's user can open the directory it is in.
    path.chmod(0o666)
    return listener


async def _serve(
    functions: Functions,
    gateway: tuple[ASGIApp, list[socket.socket]],
    management: tuple[ASGIApp, list[socket.socket]],
) -> None:
    await _remove_containers(functions)
    try:
        # Shorter in total than most supervisors wait before killing a process. When told to stop,
        # uvicorn stops the last one first, which then passes the signal on to the other.
        await asyncio.gather(
            _server(gateway[0], stop_within=5).serve(gateway[1]),
            _server(management[0], stop_within=1).serve(management[1]),
        )
    finally:
        await _remove_containers(functions)


async def _remove_containers(functions: Functions) -> None:
    try:
        async with asyncio.timeout(_MAX_CLEANING_SECONDS):
            await functions.remove_containers()
    except (FunctionsUnavailable, TimeoutError) as error:
        _log.warning(json.dumps({"warning": "could not remove containers", "error": repr(error)}))


def _server(app: ASGIApp, *, stop_within: int) -> uvicorn.Server:
    return uvicorn.Server(
        uvicorn.Config(
            app,
            lifespan="off",
            ws="none",
            log_config=None,
            log_level="warning",
            access_log=False,
            proxy_headers=False,
            server_header=False,
            timeout_graceful_shutdown=stop_within,
        )
    )


if __name__ == "__main__":
    main()
