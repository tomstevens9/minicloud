"""Settings from the command line and environment."""

import argparse
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_REGION = "home-1"
_MAX_RETRY_DELAY = 24 * 60 * 60
_MAX_LAYER_DELAY = 24 * 60 * 60


class SettingsError(Exception):
    """A setting is missing or invalid. The message is meant for the person starting the server."""


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    host: str
    port: int
    management_port: int
    min_free: int
    """How many bytes of the disk uploads must leave free."""
    max_functions: int
    """How many functions may run at once."""
    max_database_memory: int
    """In MiB, for all running databases together."""
    max_service_memory: int
    """In MiB, for the containers of all services together."""
    retry_delay: int
    """In seconds, after the first failed attempt to deliver an event."""
    unused_layer_delay: int
    """In seconds, from the last push to a repository until layers that no image uses go."""
    region: str
    docs_dir: Path | None
    """Where the doc site is, if it has been built."""
    admin_access_key_id: str
    admin_secret_access_key: str = field(repr=False)


@dataclass(frozen=True)
class CopySettings:
    data_dir: Path
    file: Path
    min_free: int
    """How many bytes must stay free on the disk that has the data."""


def load_copy_settings(command: str, arguments: Sequence[str]) -> CopySettings:
    """Settings for the backup and restore commands, which need no credentials."""
    help_texts = {
        "backup": ("Copy the data of a server, which may be running, to a new file.", "new file"),
        "restore": ("Fill an empty data directory from a backup.", "file made by backup"),
    }
    description, file_help = help_texts[command]
    parser = argparse.ArgumentParser(prog=f"minicloud {command}", description=description)
    parser.add_argument("--data-dir", type=Path, required=True, help="the server's data directory")
    parser.add_argument("file", type=Path, help=file_help)
    if command == "backup":
        _add_min_free(
            parser,
            "refuse a backup, on the same disk as the data, that would leave less than this many "
            "MiB free. Use the same number as the server",
        )
    options = parser.parse_args(arguments)
    min_free = _min_free(options) if command == "backup" else 0
    return CopySettings(options.data_dir, options.file, min_free)


def load_verify_settings(arguments: Sequence[str]) -> Path:
    """The restored data directory to check."""
    parser = argparse.ArgumentParser(
        prog="minicloud verify",
        description="Check a backup that was just restored: that every object, function and image "
        "matches its checksum, that the server's own databases are intact, and that the archives "
        "of PostgreSQL databases and volumes can be read. No server may have used the directory.",
    )
    parser.add_argument("--data-dir", type=Path, required=True, help="what `restore` has filled")
    data_dir: Path = parser.parse_args(arguments).data_dir
    return data_dir


def load_build_settings(arguments: Sequence[str]) -> bool:
    """Whether the build-runtime command should replace an image that exists already."""
    parser = argparse.ArgumentParser(
        prog="minicloud build-runtime",
        description="Build the container images that functions and databases run in, unless "
        "they exist. "
        "Run this as the server's user. It needs Podman and the internet.",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="build them again, with the newest versions of Python and PostgreSQL",
    )
    update: bool = parser.parse_args(arguments).update
    return update


def load_failed_events_settings(arguments: Sequence[str]) -> Path:
    """The data directory whose failed events to print."""
    parser = argparse.ArgumentParser(
        prog="minicloud failed-events",
        description="Print the events that functions failed to handle, as one JSON object on each "
        "line. The server may be running. Run this as the server's user.",
    )
    parser.add_argument("--data-dir", type=Path, required=True, help="the server's data directory")
    data_dir: Path = parser.parse_args(arguments).data_dir
    return data_dir


def load_import_settings(arguments: Sequence[str]) -> tuple[str, CopySettings]:
    """The name of the volume to create, and what to create it from."""
    parser = argparse.ArgumentParser(
        prog="minicloud import-volume",
        description="Create a shared volume with the files in a tar file, and their owners. It "
        "must not exist yet. The server may be running. Run this as the server's user.",
    )
    parser.add_argument("--data-dir", type=Path, required=True, help="the server's data directory")
    parser.add_argument("name", help="what task definitions call the volume")
    parser.add_argument("file", type=Path, help="tar file, not compressed")
    _add_min_free(
        parser,
        "refuse files that would leave less than this many MiB of the disk free. Use the same "
        "number as the server",
    )
    options = parser.parse_args(arguments)
    return options.name, CopySettings(options.data_dir, options.file, _min_free(options))


def load_volume_settings(arguments: Sequence[str]) -> tuple[Path, str]:
    """The data directory, and the name of the volume to remove."""
    parser = argparse.ArgumentParser(
        prog="minicloud remove-volume",
        description="Remove a shared volume with everything in it. No service may be using it. The "
        "server may be running. Run this as the server's user.",
    )
    parser.add_argument("--data-dir", type=Path, required=True, help="the server's data directory")
    parser.add_argument("name", help="what task definitions call the volume")
    options = parser.parse_args(arguments)
    return options.data_dir, options.name


def load_settings(arguments: Sequence[str], environment: Mapping[str, str]) -> Settings:
    parser = argparse.ArgumentParser(
        prog="minicloud",
        description="Start the server. To copy its data, see `backup --help` and `restore --help`. "
        "To check a restored copy, see `verify --help`. "
        "To prepare it for containers, see `build-runtime --help`. To see the events "
        "that functions failed to handle, see `failed-events --help`. To create a volume from "
        "files, or remove one, see `import-volume --help` and `remove-volume --help`.",
    )
    parser.add_argument("--data-dir", type=Path, required=True, help="where everything is stored")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=9000, help="port to listen on")
    parser.add_argument(
        "--management-port",
        type=int,
        default=9001,
        help="port for the console, the doc site and the health check",
    )
    parser.add_argument(
        "--docs-dir", type=Path, help="the doc site, which `make docs` builds in the directory site"
    )
    _add_min_free(
        parser, "refuse uploads that would leave less than this many MiB of the disk free"
    )
    parser.add_argument(
        "--max-functions", type=int, default=10, help="how many functions may run at once"
    )
    parser.add_argument(
        "--max-database-memory",
        type=int,
        default=2048,
        help="how many MiB of memory all running databases may have together",
    )
    parser.add_argument(
        "--max-service-memory",
        type=int,
        default=1024,
        help="how many MiB of memory the containers of all services may have together",
    )
    parser.add_argument(
        "--retry-delay",
        type=int,
        default=60,
        help="seconds to wait after a function fails to handle an event. The next wait is twice "
        "as long, and the third failure is the last",
    )
    parser.add_argument(
        "--unused-layer-delay",
        type=int,
        default=3600,
        help="seconds after the last push to a repository until layers that no image uses are "
        "removed. A push that pauses for longer may fail, and must then be repeated",
    )
    options = parser.parse_args(arguments)
    min_free = _min_free(options)
    if options.max_functions < 1:
        raise SettingsError("--max-functions must be at least 1")
    if options.max_database_memory < 0:
        raise SettingsError("--max-database-memory can't be negative")
    if options.max_service_memory < 0:
        raise SettingsError("--max-service-memory can't be negative")
    if not 1 <= options.retry_delay <= _MAX_RETRY_DELAY:
        raise SettingsError(f"--retry-delay must be from 1 to {_MAX_RETRY_DELAY}")
    if not 1 <= options.unused_layer_delay <= _MAX_LAYER_DELAY:
        raise SettingsError(f"--unused-layer-delay must be from 1 to {_MAX_LAYER_DELAY}")

    region = environment.get("MINICLOUD_REGION", DEFAULT_REGION)
    # boto3 accepts only regions that could be part of a host name.
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", region):
        raise SettingsError(
            "MINICLOUD_REGION may only contain lowercase letters, digits and inner hyphens"
        )

    return Settings(
        data_dir=options.data_dir,
        host=options.host,
        port=options.port,
        management_port=options.management_port,
        min_free=min_free,
        max_functions=options.max_functions,
        max_database_memory=options.max_database_memory,
        max_service_memory=options.max_service_memory,
        retry_delay=options.retry_delay,
        unused_layer_delay=options.unused_layer_delay,
        region=region,
        docs_dir=options.docs_dir,
        admin_access_key_id=_required(environment, "MINICLOUD_ADMIN_ACCESS_KEY_ID"),
        admin_secret_access_key=_required(environment, "MINICLOUD_ADMIN_SECRET_ACCESS_KEY"),
    )


def _add_min_free(parser: argparse.ArgumentParser, help_text: str) -> None:
    parser.add_argument("--min-free-mib", type=int, default=1024, help=help_text)


def _min_free(options: argparse.Namespace) -> int:
    mib: int = options.min_free_mib
    if mib < 0:
        raise SettingsError("--min-free-mib can't be negative")
    return mib * 1024 * 1024


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if not value:
        raise SettingsError(f"set the environment variable {name}")
    return value
