"""Parts of the services component that need no containers."""

import asyncio
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from idle_services import make_services

from minicloud.identity import AccessKey, Identity
from minicloud.parameters import Parameters
from minicloud.services import (
    ContainerSettings,
    DefinitionSettings,
    InvalidDefinition,
    InvalidSetting,
    Mount,
    Outside,
    Services,
    Status,
    Volume,
    remove_volume,
)
from minicloud.services.addresses import _parse_ipv4, _parse_ipv6, own_addresses
from minicloud.services.containers import MAX_LOG, Containers, Log, full_name
from minicloud.services.definitions import check, from_json, to_json
from minicloud.services.keeper import Keeper, Shared
from minicloud.services.snapshot import FilesLock
from minicloud.services.store import Store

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


def test_no_container_has_the_name_of_the_network() -> None:
    containers = Containers("server", "home/web", cast(Outside, None))
    assert containers.name("network") != containers.network


def make_service(store: Store, *volumes: Volume) -> None:
    settings = replace(definition(), volumes=volumes)
    store.create_cluster("home")
    store.register("web", settings)
    store.create_service("home", "web", ("web", 1), 1, None)


def test_keeper_survives_errors_of_the_disk(tmp_path: Path) -> None:
    """Also those that go on while it waits because of the first one."""
    with closing(Store(tmp_path)) as store:
        make_service(store)
        failing = 3

        class BrokenStore:
            def get_service(self, cluster: str, name: str) -> object:
                nonlocal failing
                if 0 < failing < 3:
                    failing -= 1
                    raise OSError("the disk doesn't work")
                return store.get_service(cluster, name)

            def get_definition(self, *_: object) -> object:
                nonlocal failing
                failing -= 1
                raise OSError("the disk doesn't work")

            finish_deletion = store.finish_deletion

        class NoContainers:
            async def remove_all(self) -> None:
                pass

        async def keep() -> None:
            deleted = asyncio.Event()
            shared = Shared(cast(Any, BrokenStore()), *cast(Any, [None] * 4))
            keeper = Keeper(
                store.get_service("home", "web"), cast(Any, NoContainers()), shared, deleted.set
            )
            async with asyncio.timeout(10):
                while failing:
                    await asyncio.sleep(0.01)
                store.delete_service("home", "web", force=True)
                keeper.wake()
                await deleted.wait()

        asyncio.run(keep())
        assert store.get_service("home", "web").status is Status.INACTIVE


@pytest.fixture
def services(tmp_path: Path) -> Iterator[Services]:
    with (
        closing(Identity(AccessKey("admin", "secret"), tmp_path / "identity")) as identity,
        closing(Parameters(tmp_path / "parameters", "home-1")) as parameters,
        closing(make_services(tmp_path, identity, parameters)) as made,
    ):
        yield made


async def no_databases() -> None:
    pass


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def test_starting_is_tried_again(
    services: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    monkeypatch.setattr("minicloud.services.service._TRY_AGAIN_AFTER", 0.01)
    in_the_way = tmp_path / "services" / "volumes"
    in_the_way.touch()

    async def start() -> None:
        await services.start(no_databases)
        try:
            await until(lambda: "volumes" in caplog.text)
            in_the_way.unlink()
            await until((tmp_path / "services" / "backup-socket").exists)
        finally:
            await services.stop()

    asyncio.run(start())


def test_no_backup_before_the_server_has_cleaned_up(services: Services, tmp_path: Path) -> None:
    """Containers of a server that was killed may still be writing."""
    assert not FilesLock(tmp_path / "services").take()


def test_only_shared_volumes_are_in_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def act_as_container(*_: object) -> int:
        return 0

    monkeypatch.setattr(sys.modules[FilesLock.__module__], "act_as_container", act_as_container)
    volume = tmp_path / "volumes" / "data"
    with closing(Store(tmp_path)) as store:
        make_service(store, Volume("data", shared=False))
        volume.mkdir(parents=True)
        remove_volume(tmp_path, "data")
        assert not volume.exists()

        volume.mkdir()
        store.register("web", definition())
        store.update_service("home", "web", definition=("web", None))
        with pytest.raises(InvalidSetting):
            remove_volume(tmp_path, "data")
