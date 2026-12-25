"""Settings from the command line and environment."""

import argparse
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_REGION = "home-1"


class SettingsError(Exception):
    """A setting is missing or invalid. The message is meant for the person starting the server."""


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    host: str
    port: int
    region: str
    admin_access_key_id: str
    admin_secret_access_key: str = field(repr=False)


def load_settings(arguments: Sequence[str], environment: Mapping[str, str]) -> Settings:
    parser = argparse.ArgumentParser(prog="minicloud", description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True, help="where everything is stored")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=9000, help="port to listen on")
    options = parser.parse_args(arguments)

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
        region=region,
        admin_access_key_id=_required(environment, "MINICLOUD_ADMIN_ACCESS_KEY_ID"),
        admin_secret_access_key=_required(environment, "MINICLOUD_ADMIN_SECRET_ACCESS_KEY"),
    )


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if not value:
        raise SettingsError(f"set the environment variable {name}")
    return value
