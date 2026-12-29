"""Parts of the services component that need no containers."""

import asyncio
import shutil
import signal
import subprocess
import sys
import tarfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from idle_services import make_services

from minicloud.backup import back_up, restore
from minicloud.identity import AccessKey, Identity
from minicloud.parameters import Parameters
from minicloud.podman import PodmanUnavailable
from minicloud.services import (
    ContainerSettings,
    DefinitionSettings,
    InvalidDefinition,
    InvalidSetting,
    Mount,
    Outside,
    Service,
    Services,
    Status,
    Volume,
    import_volume,
    remove_volume,
)
from minicloud.services.addresses import _parse_ipv4, _parse_ipv6, own_addresses
from minicloud.services.containers import MAX_LOG, Containers, Ended, LocalImage, Log, full_name
from minicloud.services.definitions import check, from_json, to_json
from minicloud.services.keeper import Keeper, Shared
from minicloud.services.snapshot import FilesLock
from minicloud.services.store import DATABASE, Store
from minicloud.services.volumes import Volumes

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


def interrupt_import(directory: Path, source: Path) -> None:
    """End the command in the middle of copying the file."""
    program = """
import os, pathlib, shutil, signal, sys
from minicloud.services import import_volume

def copy(source, target, size):
    target.write(source.read(size))
    target.flush()
    os.kill(os.getpid(), signal.SIGTERM)

shutil.copyfileobj = copy
import_volume(pathlib.Path(sys.argv[1]), "photos", pathlib.Path(sys.argv[2]), 0)
"""
    ended = subprocess.run([sys.executable, "-c", program, directory, source], check=False)
    assert ended.returncode == -signal.SIGTERM


def test_copy_of_an_interrupted_import_is_removed(services: Services, tmp_path: Path) -> None:
    source, directory = tmp_path / "photos.tar", tmp_path / "services"
    with tarfile.open(source, "w"):
        pass
    interrupt_import(directory, source)
    assert list(directory.glob("import-*"))

    async def start() -> None:
        await services.start(no_databases)
        try:
            await until(lambda: not list(directory.glob("import-*")))
        finally:
            await services.stop()

    asyncio.run(start())


def test_import_goes_on_while_the_server_starts(
    services: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, directory = tmp_path / "photos.tar", tmp_path / "services"
    with tarfile.open(source, "w"):
        pass
    copy = shutil.copyfileobj

    async def start() -> None:
        await services.start(no_databases)
        try:
            await until((directory / "backup-socket").exists)
        finally:
            await services.stop()

    def copy_slowly(*arguments: Any) -> None:
        asyncio.run(start())
        copy(*arguments)

    monkeypatch.setattr(shutil, "copyfileobj", copy_slowly)
    import_volume(directory, "photos", source, 0)
    assert (directory / "volumes" / "photos" / "backup.tar").read_bytes() == source.read_bytes()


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


def test_keeper_ends_when_its_cluster_has_gone_too(tmp_path: Path) -> None:
    class NoContainers:
        async def remove_all(self) -> None:
            pass

    async def keep(store: Store) -> None:
        deleted = asyncio.Event()
        service = store.get_service("home", "web")
        store.finish_deletion(store.delete_service("home", "web", force=True))
        store.delete_cluster("home")
        shared = Shared(store, *cast(Any, [None] * 4))
        Keeper(service, cast(Any, NoContainers()), shared, deleted.set)
        async with asyncio.timeout(5):
            await deleted.wait()

    with closing(Store(tmp_path)) as store:
        make_service(store)
        asyncio.run(keep(store))


class OpenNetwork:
    async def watch(self) -> None:
        await asyncio.sleep(100)

    def close(self) -> None:
        pass


class RunningContainers:
    """They run until they are told to stop."""

    def __init__(self) -> None:
        self.stopped = asyncio.Event()
        self.can_be_created = True
        self.can_be_removed = True
        self.removals = 0

    async def remove_all(self) -> None:
        self.removals += 1
        if not self.can_be_removed:
            raise PodmanUnavailable("it doesn't work")

    async def start_network(self) -> OpenNetwork:
        self.stopped.clear()
        return OpenNetwork()

    async def create(self, *_: object) -> None:
        if not self.can_be_created:
            raise PodmanUnavailable("it doesn't work")

    async def start(self, *_: object) -> "asyncio.Task[bool]":
        return asyncio.create_task(self.stopped.wait())

    async def look_at(self, _: str) -> Ended:
        return Ended(started=True, exit_code=0, out_of_memory=False)

    async def stop(self, _: object) -> None:
        self.stopped.set()


class LocalImages:
    async def find(self, *_: object) -> LocalImage:
        return LocalImage("id", "digest")

    pull = find


def share(store: Store, directory: Path) -> Shared:
    return Shared(
        store,
        cast(Any, LocalImages()),
        Volumes(directory, "test"),
        lambda _: {},
        lambda *_: True,
    )


async def until_running(keeper: Keeper) -> str:
    """Return the ID of the task."""
    await until(lambda: keeper.current is not None and keeper.current.started_at is not None)
    assert keeper.current
    return keeper.current.id


def test_containers_stop_if_the_store_fails_while_they_run(tmp_path: Path) -> None:
    class BreakingStore(Store):
        broken = False

        def get_service(self, cluster: str, name: str) -> Any:
            if self.broken:
                raise OSError("the disk doesn't work")
            return super().get_service(cluster, name)

    async def keep(store: BreakingStore) -> None:
        containers = RunningContainers()
        service = store.get_service("home", "web")
        keeper = Keeper(service, cast(Any, containers), share(store, tmp_path), print)
        await until_running(keeper)
        store.broken = True
        keeper.wake()
        async with asyncio.timeout(5):
            await containers.stopped.wait()
        keeper.close()
        await keeper.wait_closed()

    with closing(BreakingStore(tmp_path)) as store:
        make_service(store)
        asyncio.run(keep(store))


def test_keeper_waits_if_podman_fails_after_a_task_was_stopped(tmp_path: Path) -> None:
    async def keep(store: Store) -> None:
        containers = RunningContainers()
        service = store.get_service("home", "web")
        keeper = Keeper(service, cast(Any, containers), share(store, tmp_path), print)
        first = await until_running(keeper)
        containers.can_be_removed = False
        before = containers.removals
        keeper.stop_task(first, "Someone asked for it")
        await until(lambda: containers.removals > before)
        await asyncio.sleep(0.3)
        # The next attempt is after a second.
        assert containers.removals == before + 1
        assert keeper.stopped[0].stopped_reason == "Someone asked for it"

        containers.can_be_removed = True
        assert await until_running(keeper) != first
        keeper.close()
        await keeper.wait_closed()

    with closing(Store(tmp_path)) as store:
        make_service(store)
        asyncio.run(keep(store))


def test_task_that_ends_by_an_error_without_a_message_has_a_reason(tmp_path: Path) -> None:
    class FailingContainers(RunningContainers):
        async def create(self, *_: object) -> None:
            raise OSError

    async def keep(store: Store) -> None:
        service = store.get_service("home", "web")
        keeper = Keeper(service, cast(Any, FailingContainers()), share(store, tmp_path), print)
        await until(lambda: bool(keeper.stopped))
        assert keeper.stopped[0].stopped_reason == "OSError"
        keeper.close()
        await keeper.wait_closed()

    with closing(Store(tmp_path)) as store:
        make_service(store)
        asyncio.run(keep(store))


class ImpatientKeeper(Keeper):
    """Only notes how long it should wait, and for which deployment."""

    def __init__(self, *arguments: Any) -> None:
        self.delays: list[tuple[str, float]] = []
        super().__init__(*arguments)

    async def _pause(self, seconds: float, service: Service | None) -> None:
        assert service
        self.delays.append((service.deployment, seconds))


def test_new_deployment_does_not_wait_for_failures_of_the_old_one(tmp_path: Path) -> None:
    async def keep(store: Store) -> None:
        containers = RunningContainers()
        containers.can_be_created = False
        service = store.get_service("home", "web")
        keeper = ImpatientKeeper(service, containers, share(store, tmp_path), print)
        await until(lambda: len(keeper.delays) >= 4)
        assert [seconds for _, seconds in keeper.delays[:4]] == [1, 2, 4, 8]

        new = store.update_service("home", "web", deploy=True).deployment
        await until(lambda: any(deployment == new for deployment, _ in keeper.delays))
        assert next(seconds for deployment, seconds in keeper.delays if deployment == new) == 1
        keeper.close()
        await keeper.wait_closed()

    with closing(Store(tmp_path)) as store:
        make_service(store)
        asyncio.run(keep(store))


def test_task_that_worked_until_someone_stopped_it_ends_the_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.modules[Keeper.__module__], "_WORKING_AFTER", 0)

    async def keep(store: Store) -> None:
        containers = RunningContainers()
        containers.can_be_created = False
        service = store.get_service("home", "web")
        keeper = ImpatientKeeper(service, containers, share(store, tmp_path), print)
        await until(lambda: len(keeper.delays) >= 4)
        containers.can_be_created = True
        task = await until_running(keeper)
        keeper.delays.clear()

        containers.can_be_created = False
        keeper.stop_task(task, "Someone asked for it")
        await until(lambda: bool(keeper.delays))
        assert keeper.delays[0][1] == 1
        keeper.close()
        await keeper.wait_closed()

    with closing(Store(tmp_path)) as store:
        make_service(store)
        asyncio.run(keep(store))


def test_start_of_a_container_can_always_be_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also while it cleans up, because the container has ended at once."""
    cleaning = asyncio.Event()

    async def podman(*_: str) -> str:
        try:
            await asyncio.sleep(100)
        finally:
            cleaning.set()
            await asyncio.sleep(0.05)
        return ""

    class Process:
        stdout = stderr = None

        async def wait(self) -> int:
            return 0

    async def start(_: object) -> Process:
        return Process()

    async def cancel() -> None:
        containers = Containers("server", "home/web", cast(Outside, None))
        starting = asyncio.create_task(containers.start("web", Log()))
        await cleaning.wait()
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting

    module = sys.modules[Containers.__module__]
    monkeypatch.setattr(module, "podman", podman)
    monkeypatch.setattr(module, "start", start)
    asyncio.run(cancel())


def test_backup_with_any_name_of_a_volume_can_be_restored(tmp_path: Path) -> None:
    data, backup, copy = tmp_path / "data", tmp_path / "backup.tar", tmp_path / "copy"
    data.mkdir()
    name = "My-photos_2.old"
    with closing(Store(data / "services")) as store:
        make_service(store, Volume(name, shared=True))
        volume = data / "services" / "volumes" / name
        volume.mkdir(parents=True)
        # As after restoring, so that this needs no Podman.
        (volume / "backup.tar").write_bytes(b"files")

        @contextmanager
        def of_services(directory: Path, _: Path) -> Iterator[dict[str, tuple[Path, int]]]:
            yield {
                DATABASE: (directory / DATABASE, (directory / DATABASE).stat().st_size),
                f"volumes/{name}/backup.tar": (volume / "backup.tar", 5),
            }

        back_up(data, backup, {"services": of_services})
    restore(copy, backup)
    assert (copy / "services" / "volumes" / name / "backup.tar").read_bytes() == b"files"
