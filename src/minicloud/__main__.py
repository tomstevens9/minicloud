"""Starts the server, or copies its data.

python -m minicloud --data-dir DIR --port PORT
python -m minicloud backup --data-dir DIR FILE
python -m minicloud restore --data-dir DIR FILE
"""

import asyncio
import os
import socket
import sqlite3
import sys
from collections.abc import Sequence

import uvicorn
from starlette.types import ASGIApp

from minicloud import identity, storage
from minicloud.backup import BackupError, back_up, is_unfinished, restore
from minicloud.database import NewerDataDirectory
from minicloud.gateway import Gateway
from minicloud.identity import AccessKey, Identity
from minicloud.logs import configure_logging
from minicloud.management import Management
from minicloud.settings import SettingsError, load_copy_settings, load_settings
from minicloud.storage import DataDirectoryInUse, Storage


def main() -> None:
    # Everything that is created is readable only by its own user.
    os.umask(0o077)
    arguments = sys.argv[1:]
    if arguments[:1] in (["backup"], ["restore"]):
        _copy(arguments[0], arguments[1:])
    else:
        _start(arguments)


def _copy(command: str, arguments: Sequence[str]) -> None:
    try:
        settings = load_copy_settings(command, arguments)
    except SettingsError as error:
        sys.exit(f"minicloud: {error}")
    try:
        if command == "backup":
            components = {"storage": storage.snapshot, "identity": identity.snapshot}
            back_up(settings.data_dir, settings.file, components, settings.min_free)
        else:
            restore(settings.data_dir, settings.file)
    except NewerDataDirectory:
        sys.exit(f"minicloud: {settings.data_dir} was written by a newer version of minicloud")
    except (BackupError, OSError, sqlite3.Error) as error:
        sys.exit(f"minicloud: {error}")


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
    try:
        # First, because it makes sure that no other server is using the data directory.
        objects = Storage(settings.data_dir / "storage", settings.min_free)
        users = Identity(admin, settings.data_dir / "identity")
    except DataDirectoryInUse:
        sys.exit(f"minicloud: another server is already using {settings.data_dir}")
    except NewerDataDirectory:
        sys.exit(f"minicloud: {settings.data_dir} was written by a newer version of minicloud")

    # Opened here because uvicorn reports a port that is already in use with a long traceback.
    api_socket = _listen(settings.host, settings.port)
    management_socket = _listen(settings.host, settings.management_port)
    gateway = Gateway(users, objects, settings.region)
    management = Management([objects.check, users.check])
    asyncio.run(_serve((gateway, api_socket), (management, management_socket)))


def _listen(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        return socket.create_server((host, port), family=family)
    except OSError as error:
        sys.exit(f"minicloud: can't listen on port {port} of {host}: {error.strerror}")


async def _serve(
    gateway: tuple[ASGIApp, socket.socket], management: tuple[ASGIApp, socket.socket]
) -> None:
    # Shorter in total than most supervisors wait before killing a process. When told to stop,
    # uvicorn stops the last one first, which then passes the signal on to the other.
    await asyncio.gather(
        _server(gateway[0], stop_within=5).serve([gateway[1]]),
        _server(management[0], stop_within=1).serve([management[1]]),
    )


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
