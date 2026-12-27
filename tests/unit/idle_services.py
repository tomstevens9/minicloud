"""The services component without a running server, so that it starts no containers."""

from pathlib import Path

from minicloud.identity import Identity
from minicloud.parameters import Parameters
from minicloud.services import Outside, Services


def make_services(directory: Path, identity: Identity, parameters: Parameters) -> Services:
    outside = Outside(
        api_port=9000,
        api_socket=directory / "api",
        databases=directory / "sockets",
        registry="127.0.0.1:9000",
        registry_login=lambda: "",
    )
    return Services(
        directory / "services", directory / "run", "home-1", identity, parameters, outside, 1024
    )
