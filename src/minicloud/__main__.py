"""Starts the server, or copies its data.

python -m minicloud --data-dir DIR --port PORT
python -m minicloud backup --data-dir DIR FILE
python -m minicloud restore --data-dir DIR FILE
python -m minicloud verify --data-dir DIR
python -m minicloud build-runtime
python -m minicloud failed-events --data-dir DIR
python -m minicloud import-volume --data-dir DIR NAME FILE
python -m minicloud remove-volume --data-dir DIR NAME
"""

import asyncio
import json
import logging
import os
import resource
import shutil
import signal
import socket
import sqlite3
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from ipaddress import ip_address
from pathlib import Path
from types import FrameType

import uvicorn
from starlette.types import ASGIApp

from minicloud import (
    databases,
    events,
    functions,
    identity,
    parameters,
    registry,
    services,
    storage,
)
from minicloud.backup import BackupError, Snapshot, back_up, is_unfinished, restore
from minicloud.console import Console
from minicloud.database import NewerDataDirectory
from minicloud.databases import Databases, DatabasesUnavailable
from minicloud.doc_site import DocSite
from minicloud.events import Events
from minicloud.functions import API_PORT, Functions, FunctionsUnavailable
from minicloud.gateway import Gateway, registry_login
from minicloud.identity import AccessKey, Identity
from minicloud.logs import configure_logging
from minicloud.management import Management
from minicloud.parameters import Parameters
from minicloud.podman import PodmanUnavailable
from minicloud.registry import Registry
from minicloud.services import Outside, Services, ServicesError, ServicesUnavailable
from minicloud.settings import (
    CopySettings,
    SettingsError,
    load_build_settings,
    load_copy_settings,
    load_failed_events_settings,
    load_import_settings,
    load_settings,
    load_verify_settings,
    load_volume_settings,
)
from minicloud.storage import DataDirectoryInUse, Storage
from minicloud.verification import Check, verify

_log = logging.getLogger("minicloud.server")

_MAX_CLEANING_SECONDS = 15
_MAX_PROBLEMS = 20


def main() -> None:
    # Everything that is created is readable only by its own user.
    os.umask(0o077)
    arguments = sys.argv[1:]
    if arguments[:1] in (["backup"], ["restore"]):
        _copy(arguments[0], arguments[1:])
    elif arguments[:1] == ["verify"]:
        _verify(arguments[1:])
    elif arguments[:1] == ["build-runtime"]:
        _build_runtime(arguments[1:])
    elif arguments[:1] == ["failed-events"]:
        _print_failed_events(arguments[1:])
    elif arguments[:1] == ["import-volume"]:
        _import_volume(arguments[1:])
    elif arguments[:1] == ["remove-volume"]:
        _remove_volume(arguments[1:])
    else:
        _start(arguments)


def _copy(command: str, arguments: Sequence[str]) -> None:
    try:
        settings = load_copy_settings(command, arguments)
    except SettingsError as error:
        sys.exit(f"minicloud: {error}")
    try:
        if command == "backup":
            back_up(settings.data_dir, settings.file, _snapshots(settings), settings.min_free)
        else:
            restore(settings.data_dir, settings.file)
    except NewerDataDirectory:
        sys.exit(f"minicloud: {settings.data_dir} was written by a newer version of minicloud")
    except (BackupError, PodmanUnavailable, OSError, sqlite3.Error) as error:
        sys.exit(f"minicloud: {error}")


def _snapshots(settings: CopySettings) -> dict[str, Snapshot]:
    """How to copy each component, in this order."""
    newest_event = 0

    @contextmanager
    def of_storage(directory: Path, scratch: Path) -> Iterator[Mapping[str, tuple[Path, int]]]:
        nonlocal newest_event
        with storage.snapshot(directory, scratch) as files:
            newest_event = storage.newest_event(files)
            yield files

    @contextmanager
    def of_events(directory: Path, scratch: Path) -> Iterator[Mapping[str, tuple[Path, int]]]:
        with events.snapshot(directory, scratch, newest_event) as files:
            yield files

    @contextmanager
    def of_databases(directory: Path, scratch: Path) -> Iterator[Mapping[str, tuple[Path, int]]]:
        with databases.snapshot(directory, scratch, to_leave(directory, scratch)) as files:
            yield files

    @contextmanager
    def of_services(directory: Path, scratch: Path) -> Iterator[Mapping[str, tuple[Path, int]]]:
        with services.snapshot(directory, scratch, to_leave(directory, scratch)) as files:
            yield files

    def to_leave(directory: Path, scratch: Path) -> int:
        same_disk = directory.stat().st_dev == scratch.stat().st_dev
        return settings.min_free if same_disk else 0

    return {
        # First, because it takes the longest. Whatever else is stored in the meantime is in the
        # backup too, but a function's changes to a database and a bucket may not both be.
        "databases": of_databases,
        "services": of_services,
        "storage": of_storage,
        "identity": identity.snapshot,
        "functions": functions.snapshot,
        "parameters": parameters.snapshot,
        "registry": registry.snapshot,
        # After storage. See the documentation of events.snapshot.
        "events": of_events,
    }


def _verify(arguments: Sequence[str]) -> None:
    data_dir = load_verify_settings(arguments)
    # A server creates this, and a backup doesn't have it.
    if (data_dir / "storage" / "lock").exists():
        sys.exit(
            f"minicloud: a server has used {data_dir}. Only a backup that was just restored can "
            "be checked"
        )
    if is_unfinished(data_dir):
        sys.exit(f"minicloud: restoring to {data_dir} was interrupted")
    checks: dict[str, Check] = {
        "storage": storage.verify,
        "identity": identity.verify,
        "functions": functions.verify,
        "parameters": parameters.verify,
        "registry": registry.verify,
        "events": events.verify,
        "databases": databases.verify,
        "services": services.verify,
    }
    try:
        findings = verify(data_dir, checks)
    except NewerDataDirectory:
        sys.exit(f"minicloud: {data_dir} was written by a newer version of minicloud")
    checked = ", ".join(f"{count} {kind}" for kind, count in sorted(findings.checked.items()))
    print(f"checked {checked or 'nothing'}", flush=True)
    for problem in findings.problems[:_MAX_PROBLEMS]:
        print(f"minicloud: {problem}", file=sys.stderr)
    if findings.problems:
        sys.exit(f"minicloud: the backup is damaged. Problems found: {len(findings.problems)}")


def _import_volume(arguments: Sequence[str]) -> None:
    try:
        name, settings = load_import_settings(arguments)
        services.import_volume(
            settings.data_dir / "services", name, settings.file, settings.min_free
        )
    except NewerDataDirectory:
        sys.exit("minicloud: the data directory was written by a newer version of minicloud")
    except (SettingsError, ServicesError, OSError, sqlite3.Error) as error:
        sys.exit(f"minicloud: {error}")


def _remove_volume(arguments: Sequence[str]) -> None:
    data_dir, name = load_volume_settings(arguments)
    try:
        services.remove_volume(data_dir / "services", name)
    except NewerDataDirectory:
        sys.exit(f"minicloud: {data_dir} was written by a newer version of minicloud")
    except (ServicesError, PodmanUnavailable, OSError, sqlite3.Error) as error:
        sys.exit(f"minicloud: {error}")


def _build_runtime(arguments: Sequence[str]) -> None:
    update = load_build_settings(arguments)
    try:
        for purpose, build in {
            "functions": functions.build_image,
            "databases": databases.build_image,
            "services": services.build_image,
        }.items():
            built = asyncio.run(build(update=update))
            print(f"{'built the' if built else 'there already is an'} image for {purpose}")
    except (FunctionsUnavailable, DatabasesUnavailable, ServicesUnavailable) as error:
        sys.exit(f"minicloud: {error}")


def _print_failed_events(arguments: Sequence[str]) -> None:
    data_dir = load_failed_events_settings(arguments)
    try:
        failed = events.failed_events(data_dir / "events")
    except NewerDataDirectory:
        sys.exit(f"minicloud: {data_dir} was written by a newer version of minicloud")
    except FileNotFoundError as error:
        sys.exit(
            f"minicloud: {error.filename} is missing. Either {data_dir} is not a data directory, "
            "or this version of the server has not been started on it"
        )
    except (OSError, sqlite3.Error) as error:
        sys.exit(f"minicloud: {error}")
    for event in failed:
        print(
            json.dumps(
                {
                    "id": event.id,
                    "function": event.function,
                    "schedule": event.schedule,
                    "attempts": event.attempts,
                    "queued_at": event.queued_at.isoformat(timespec="milliseconds"),
                    "failed_at": event.failed_at.isoformat(timespec="milliseconds"),
                    "error": event.error,
                    "log": event.log,
                    "event": json.loads(event.payload),
                }
            )
        )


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
    _allow_many_open_files()
    runtime_dir = _make_runtime_dir()
    try:
        try:
            # First, because it makes sure that no other server is using the data directory.
            objects = Storage(settings.data_dir / "storage", settings.min_free)
            users = Identity(admin, settings.data_dir / "identity")
            values = Parameters(settings.data_dir / "parameters", settings.region)
            images = Registry(
                settings.data_dir / "registry",
                settings.region,
                _registry_address(settings.host, settings.port),
                settings.min_free,
                settings.unused_layer_delay,
            )
            instances = Databases(
                settings.data_dir / "databases",
                runtime_dir / "databases",
                settings.region,
                min_free=settings.min_free,
                max_memory=settings.max_database_memory,
                reserved_ports={settings.port, settings.management_port, API_PORT},
            )
            running = Services(
                settings.data_dir / "services",
                runtime_dir / "services",
                settings.region,
                users,
                values,
                Outside(
                    api_port=settings.port,
                    api_socket=runtime_dir / "api",
                    databases=instances.sockets,
                    registry=_registry_address(settings.host, settings.port),
                    registry_login=lambda: registry_login(admin),
                ),
                settings.max_service_memory,
            )
            code = Functions(
                settings.data_dir / "functions",
                users,
                settings.region,
                runtime_dir / "api",
                instances.sockets,
                settings.min_free,
                settings.max_functions,
            )
            queue = Events(
                settings.data_dir / "events",
                users,
                objects,
                code,
                settings.region,
                settings.retry_delay,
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
        gateway = Gateway(
            users,
            objects,
            code,
            queue.schedules,
            instances,
            values,
            images,
            running,
            settings.region,
        )
        management = Management(
            [
                objects.check,
                users.check,
                code.check,
                queue.check,
                instances.check,
                values.check,
                images.check,
                running.check,
            ],
            Console(users, objects, code, queue, running, settings.region),
            DocSite(settings.docs_dir),
        )
        asyncio.run(
            _serve(
                code,
                queue,
                instances,
                running,
                (gateway, api_sockets),
                (management, [management_socket]),
            )
        )
    finally:
        shutil.rmtree(runtime_dir, ignore_errors=True)


def _registry_address(host: str, port: int) -> str:
    """What the names of images start with, which must be somewhere that clients can connect to."""
    with suppress(ValueError):
        address = ip_address(host)
        if address.is_unspecified:
            # The server listens on every address, so on this one too.
            host = "127.0.0.1" if address.version == 4 else "::1"
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _allow_many_open_files() -> None:
    """Every client of a database needs two, and systems often allow only 1,024 at first.

    That is for programs that use select(), which this one doesn't.
    """
    _, most = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (most, most))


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


class _ApiServer(uvicorn.Server):
    """Delivers events for as long as it can answer the functions that they start."""

    def __init__(self, config: uvicorn.Config, events: Events, services: Services) -> None:
        super().__init__(config)
        self._events = events
        self._services = services

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        self._events.start()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        # First, because functions fail without the API, and that would count as an attempt.
        await self._events.stop()
        # The same goes for what services do before they end.
        await self._services.stop()
        await super().shutdown(sockets)


async def _serve(
    functions: Functions,
    events: Events,
    databases: Databases,
    services: Services,
    gateway: tuple[ASGIApp, list[socket.socket]],
    management: tuple[ASGIApp, list[socket.socket]],
) -> None:
    await _remove_containers(functions)
    # They take a while, and nothing else has to wait for them.
    await databases.start()
    await services.start(databases.wait_until_started)
    try:
        # Shorter in total than most supervisors wait before killing a process. When told to stop,
        # uvicorn stops the last one first, which then passes the signal on to the other.
        await asyncio.gather(
            _ApiServer(_config(gateway[0], stop_within=5), events, services).serve(gateway[1]),
            uvicorn.Server(_config(management[0], stop_within=1)).serve(management[1]),
        )
    finally:
        # Again, in case the API could not start.
        await services.stop()
        # Afterwards, because functions that may still finish can be using them.
        await asyncio.gather(_remove_containers(functions), databases.stop())


async def _remove_containers(functions: Functions) -> None:
    try:
        async with asyncio.timeout(_MAX_CLEANING_SECONDS):
            await functions.remove_containers()
    except (FunctionsUnavailable, TimeoutError) as error:
        _log.warning(json.dumps({"warning": "could not remove containers", "error": repr(error)}))


def _config(app: ASGIApp, *, stop_within: int) -> uvicorn.Config:
    return uvicorn.Config(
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


if __name__ == "__main__":
    main()
