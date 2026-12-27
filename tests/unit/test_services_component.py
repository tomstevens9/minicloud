"""Parts of the services component that need no containers."""

from pathlib import Path
from typing import Any

import pytest

from minicloud.services import (
    ContainerSettings,
    DefinitionSettings,
    InvalidDefinition,
    Mount,
    Volume,
)
from minicloud.services.addresses import _parse_ipv4, _parse_ipv6, own_addresses
from minicloud.services.containers import MAX_LOG, Log, full_name
from minicloud.services.definitions import check, from_json, to_json
from minicloud.services.snapshot import FilesLock

FIB_TRIE = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 192.168.150.0/24 2 0 2
        |-- 192.168.150.0
           /24 link UNICAST
        |-- 192.168.150.10
           /32 host LOCAL
        |-- 192.168.150.255
           /32 link BROADCAST
     +-- 127.0.0.0/8 2 0 2
        |-- 127.0.0.0
           /8 host LOCAL
        |-- 127.0.0.1
           /32 host LOCAL
"""
IF_INET6 = """00000000000000000000000000000001 01 80 10 80       lo
fd7a115ca1e000000000000000000001 04 80 00 80 tailscale0
fe80000000000000021122fffe334455 02 40 20 80     eth0
"""


def test_addresses_of_the_machine() -> None:
    assert _parse_ipv4(FIB_TRIE) == {"192.168.150.10"}
    assert _parse_ipv6(IF_INET6) == {"fd7a:115c:a1e0::1", "fe80::211:22ff:fe33:4455"}
    assert not own_addresses() & {"127.0.0.1", "::1"}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("postgres", "docker.io/library/postgres"),
        ("postgres:18", "docker.io/library/postgres:18"),
        ("tailscale/tailscale:stable", "docker.io/tailscale/tailscale:stable"),
        ("ghcr.io/me/app:1", "ghcr.io/me/app:1"),
        ("127.0.0.1:9000/app", "127.0.0.1:9000/app"),
        ("localhost/app", "localhost/app"),
        ("a" * 64, "a" * 64),
    ],
)
def test_short_names_of_images_are_dockers(name: str, expected: str) -> None:
    assert full_name(name) == expected


def test_log_keeps_the_end() -> None:
    log = Log()
    for number in range(300):
        log.add(f"{number:9}\n".encode() * 1000)
    assert log.end().endswith(b"      299\n")
    assert len(log.end()) == MAX_LOG
    assert log.end(10) == b"      299\n"


def definition(**settings: Any) -> DefinitionSettings:
    container = ContainerSettings(name="web", image="web", memory=64, **settings)
    return DefinitionSettings([container], [Volume("data", shared=True)])


@pytest.mark.parametrize(
    "path",
    ["data", "/", "/../etc", '/a"b', "/a\nb"],
    ids=["relative", "root", "up", "quote", "line"],
)
def test_unusable_path(path: str) -> None:
    with pytest.raises(InvalidDefinition):
        check(definition(mounts=[Mount("data", path)]))


def test_definition_is_not_too_long() -> None:
    """Linux limits how long an argument of a program may be."""
    with pytest.raises(InvalidDefinition, match="65536"):
        check(definition(environment=[("A", "x" * 65536)]))


def test_definition_survives_being_stored() -> None:
    settings = definition(
        environment=[("A", "1")], secrets=[("B", "/b")], mounts=[Mount("data", "/d")], ports=[]
    )
    assert to_json(from_json(to_json(settings))) == to_json(settings)


def test_only_one_process_decides_about_the_files(tmp_path: Path) -> None:
    server, backup = FilesLock(tmp_path), FilesLock(tmp_path)
    assert server.take()
    assert not backup.take()
    server.release()
    assert backup.take()
    backup.release()
