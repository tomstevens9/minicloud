"""Moving the files of a volume in from elsewhere, such as from Docker.

SPEC.md, milestone 14: "`python -m minicloud import-volume NAME FILE` creates a shared volume from a
tar file, and keeps the owners of its files. It refuses to replace one that exists."
"""

from __future__ import annotations

import gzip
import hashlib
import io
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from service_client import Service, container, push_image, wait_until

if TYPE_CHECKING:
    from conftest import Installation

pytestmark = [pytest.mark.timeout(240), pytest.mark.usefixtures("function_runtime")]

NAME = "My-photos_1.x"
VOLUME = {
    "name": NAME,
    "dockerVolumeConfiguration": {"scope": "shared", "autoprovision": True, "driver": "local"},
}
MOUNT = {"sourceVolume": NAME, "containerPath": "/data"}
CONTENT = b"a photo" * 100_000
# Everything about the files that a program could depend on
LIST = """
import hashlib, json, os
found = {}
for directory, _, names in os.walk("/data"):
    for path in [directory, *(os.path.join(directory, name) for name in names)]:
        status = os.lstat(path)
        found[path] = [status.st_uid, status.st_gid, oct(status.st_mode), int(status.st_mtime)]
        if os.path.islink(path):
            found[path].append(os.readlink(path))
        elif os.path.isfile(path):
            content = open(path, "rb").read()
            found[path] += [status.st_nlink, hashlib.sha256(content).hexdigest()]
print(json.dumps(found))
"""


def write_tar(path: Path, *extra: tarfile.TarInfo) -> None:
    """What `tar --create --numeric-owner --directory=VOLUME .` writes."""

    def add(name: str, kind: bytes, mode: int, owner: int, **more: Any) -> None:
        member = tarfile.TarInfo(name)
        member.type, member.mode, member.mtime = kind, mode, 1_700_000_000
        member.uid, member.gid = owner, owner + 1
        for key, value in more.items():
            setattr(member, key, value)
        tar.addfile(member, io.BytesIO(CONTENT) if kind == tarfile.REGTYPE else None)

    with tarfile.open(path, "w") as tar:
        add("./", tarfile.DIRTYPE, 0o750, 1000)
        add("./photo.jpg", tarfile.REGTYPE, 0o640, 1000, size=len(CONTENT))
        add("./same.jpg", tarfile.LNKTYPE, 0o640, 1000, linkname="./photo.jpg")
        add("./latest", tarfile.SYMTYPE, 0o777, 1000, linkname="photo.jpg")
        add("./old", tarfile.DIRTYPE, 0o1777, 0)
        add("./old/tool \N{SNOWMAN}", tarfile.REGTYPE, 0o4755, 70, size=len(CONTENT))
        for member in extra:
            tar.addfile(member)


def run_import(data_dir: Path, file: Path, name: str = NAME) -> subprocess.CompletedProcess[str]:
    """Run the command as the guide does: without what Podman needs."""
    return subprocess.run(
        [sys.executable, "-m", "minicloud", "import-volume", "--data-dir", data_dir, name, file],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        cwd="/",
    )


def left_over(data_dir: Path) -> list[Path]:
    return [
        path
        for path in (data_dir / "services").rglob("*")
        if NAME in path.name or path.name.startswith("import")
    ]


@pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
def test_import_volume(
    installation: Installation,
    podman: Callable[..., str],
    runtime_image: str,
    tmp_path: Path,
    running: bool,
) -> None:
    file, backup, copy = tmp_path / "photos.tar", tmp_path / "backup.tar", tmp_path / "copy"
    write_tar(file)

    def import_it() -> None:
        result = run_import(installation.data_dir, file)
        assert result.returncode == 0, result.stderr
        assert file.exists()

    with installation.run():
        if running:
            import_it()
    if not running:
        import_it()
    # Also before anything has used it
    command = [sys.executable, "-m", "minicloud"]
    subprocess.run([*command, "backup", "--data-dir", installation.data_dir, backup], check=True)
    subprocess.run([*command, "restore", "--data-dir", copy, backup], check=True)

    expected = {
        "/data": [1000, 1001, "0o40750", 1_700_000_000],
        "/data/photo.jpg": [1000, 1001, "0o100640", 1_700_000_000, 2],
        "/data/same.jpg": [1000, 1001, "0o100640", 1_700_000_000, 2],
        "/data/latest": [1000, 1001, "0o120777", 1_700_000_000, "photo.jpg"],
        "/data/old": [0, 1, "0o41777", 1_700_000_000],
        "/data/old/tool \N{SNOWMAN}": [70, 71, "0o104755", 1_700_000_000, 1],
    }

    def check(data: Installation) -> None:
        with data.run() as server:
            image = push_image(server, podman, runtime_image)
            main = container(image, mountPoints=[MOUNT])
            service = Service.create(server, podman, main, volumes=[VOLUME])
            found = service.run(LIST)
            hashes = {found[path].pop() for path in found if len(found[path]) == 6}
            assert found == expected
            assert hashes == {hashlib.sha256(CONTENT).hexdigest()}
            # It isn't replaced, whether or not it is in use.
            assert "exists" in run_import(data.data_dir, file).stderr
            service.run("open('/data/marker', 'w'); print('null')")
            service.update(desiredCount=0)
            wait_until(lambda: not service.containers(), "no container is left")
            assert run_import(data.data_dir, file).returncode == 1
            service.update(desiredCount=1)
            service.wait_for_task()
            assert "/data/marker" in service.run(LIST)
        podman("rmi", "--force", "--ignore", image)

    check(installation)
    try:
        check(type(installation)(copy, tmp_path / "copy.log"))
    finally:
        podman("unshare", "rm", "-rf", str(copy))


def test_import_while_a_service_waits_for_the_volume(
    installation: Installation, tmp_path: Path
) -> None:
    """It would start with an empty one, so which of the two came first would matter."""
    file = tmp_path / "photos.tar"
    write_tar(file)
    with installation.run() as server:
        ecs = server.ecs()
        ecs.create_cluster(clusterName="home")
        definition: Any = {
            "family": "web",
            "networkMode": "awsvpc",
            "containerDefinitions": [container("127.0.0.1:1/missing", mountPoints=[MOUNT])],
            "volumes": [VOLUME],
        }
        ecs.register_task_definition(**definition)
        service: Any = {
            "cluster": "home",
            "serviceName": "web",
            "taskDefinition": "web",
            "desiredCount": 1,
            "deploymentConfiguration": {"minimumHealthyPercent": 0, "maximumPercent": 100},
        }
        ecs.create_service(**service)
        refused = run_import(installation.data_dir, file)
        assert refused.returncode == 1
        assert "service web" in refused.stderr
        assert left_over(installation.data_dir) == []
        ecs.update_service(cluster="home", service="web", desiredCount=0)
        assert run_import(installation.data_dir, file).returncode == 0


def member(name: str, kind: bytes = tarfile.REGTYPE, **settings: Any) -> tarfile.TarInfo:
    made = tarfile.TarInfo(name)
    made.type = kind
    for key, value in settings.items():
        setattr(made, key, value)
    return made


@pytest.mark.parametrize(
    "bad",
    [
        member("../outside"),
        member("a/../../outside"),
        member("/etc/passwd"),
        member("link", tarfile.LNKTYPE, linkname="../../metadata.sqlite3"),
        member("disk", tarfile.BLKTYPE),
        member("null", tarfile.CHRTYPE),
        member("owner", uid=70_000),
        member("group", gid=70_000),
    ],
    ids=lambda bad: bad.name,
)
def test_file_that_containers_can_not_have(
    installation: Installation, tmp_path: Path, bad: tarfile.TarInfo
) -> None:
    """These could be unpacked wrongly or not at all, which the first task would only find later."""
    file = tmp_path / "photos.tar"
    write_tar(file, bad)
    with installation.run():
        result = run_import(installation.data_dir, file)
    assert result.returncode == 1
    assert bad.name in result.stderr
    assert "Traceback" not in result.stderr
    assert left_over(installation.data_dir) == []


def test_nothing_is_left_of_a_failed_import(installation: Installation, tmp_path: Path) -> None:
    good, bad = tmp_path / "good.tar", tmp_path / "bad.tar"
    write_tar(good)
    content = good.read_bytes()
    with tarfile.open(good) as tar:
        last = tar.getmembers()[-1]

    def assert_refused(file: Path, name: str = NAME, data_dir: Path = installation.data_dir) -> str:
        result = run_import(data_dir, file, name)
        assert result.returncode == 1, result.stderr
        assert "Traceback" not in result.stderr
        assert left_over(installation.data_dir) == []
        return result.stderr

    with installation.run():
        for cut in (
            b"",
            b"not a tar file" * 1000,
            content[: last.offset_data + 1000],
            # Between two files, where tar itself wouldn't notice
            content[: last.offset],
            # Compressed
            gzip.compress(content),
        ):
            bad.write_bytes(cut)
            assert "tar" in assert_refused(bad)
        assert_refused(tmp_path / "missing.tar")
        assert_refused(tmp_path)
        for name in ("../photos", "", ".hidden", "a/b", "x" * 256):
            assert "name" in assert_refused(good, name)
        nowhere = tmp_path / "nowhere"
        assert "data directory" in assert_refused(good, data_dir=nowhere)
        assert not nowhere.exists()


def test_import_without_enough_space(installation: Installation, tmp_path: Path) -> None:
    file = tmp_path / "large.tar"
    with file.open("wb") as sparse:
        sparse.truncate(8 << 40)
    with installation.run():
        result = run_import(installation.data_dir, file)
    assert result.returncode == 1
    assert "space" in result.stderr
    assert left_over(installation.data_dir) == []
