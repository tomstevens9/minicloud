"""The functions component on its own, for what the acceptance tests can't easily cause.

Nothing here needs Podman: a small script takes its place.
"""

import asyncio
import io
import os
import re
import shutil
import stat
import subprocess
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from minicloud.backup_lock import BackupLock
from minicloud.functions import (
    CodeTooLarge,
    Functions,
    FunctionsUnavailable,
    InvalidSetting,
    NoSpaceForCode,
    RoleNotUsable,
    Settings,
)
from minicloud.identity import AccessKey, Identity, Kind

TRUST_POLICY = """{"Version": "2012-10-17", "Statement": {"Effect": "Allow",
    "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}}"""
SETTINGS = Settings("main.handler", "role", timeout=3, memory=128, environment={})
DEPLOY = Path(__file__).parents[2] / "deploy"


def make_zip(*entries: tuple[str | zipfile.ZipInfo, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, contents in entries:
            archive.writestr(name, contents)
    return buffer.getvalue()


def with_mode(name: str, mode: int) -> zipfile.ZipInfo:
    entry = zipfile.ZipInfo(name)
    entry.external_attr = mode << 16
    return entry


@pytest.fixture
def identity(tmp_path: Path) -> Iterator[Identity]:
    identity = Identity(AccessKey("admin", "secret"), tmp_path / "identity")
    identity.create_role("role", TRUST_POLICY)
    yield identity
    identity.close()


@pytest.fixture
def functions(tmp_path: Path, identity: Identity) -> Iterator[Functions]:
    functions = Functions(tmp_path / "functions", identity, "home-1", tmp_path / "api")
    yield functions
    functions.close()


def unpacked(tmp_path: Path) -> Path:
    [directory] = (tmp_path / "functions" / "unpacked").iterdir()
    return directory


# Code


def test_containers_can_read_code_whatever_its_permissions(
    functions: Functions, tmp_path: Path
) -> None:
    """They run as another user. Zip files often say that only the owner may read them."""
    code = make_zip(
        (with_mode("package/", stat.S_IFDIR | 0o700), ""),
        (with_mode("package/module.py", stat.S_IFREG | 0o600), "module"),
        (with_mode("bin/tool", stat.S_IFREG | 0o700), "tool"),
        (with_mode("set-user-id", stat.S_IFREG | 0o4755), "x"),
        ("no-mode", "x"),
    )

    functions.create("name", SETTINGS, code)

    directory = unpacked(tmp_path)
    modes = {
        str(path.relative_to(directory)): stat.S_IMODE(path.stat().st_mode)
        for path in directory.rglob("*")
    }
    assert modes == {
        "package": 0o755,
        "package/module.py": 0o644,
        "bin": 0o755,
        "bin/tool": 0o755,
        "set-user-id": 0o755,
        "no-mode": 0o644,
    }


@pytest.mark.parametrize(
    "entries",
    [
        [("../escaped", "")],
        [("a/../../escaped", "")],
        [("/escaped", "")],
        [("a//b", "")],
        [("./a", "")],
        [(with_mode("link", stat.S_IFLNK | 0o777), "/etc")],
        [(with_mode("pipe", stat.S_IFIFO | 0o644), "")],
        [("a", ""), ("a/b", "")],
        [("a/b", ""), ("a", "")],
        [("x" * 256, "")],
        [("/".join(["x" * 200] * 30), "")],
    ],
    ids=[
        "parent",
        "inner-parent",
        "absolute",
        "empty-part",
        "dot",
        "symlink",
        "pipe",
        "file-then-directory",
        "directory-then-file",
        "long-name",
        "long-path",
    ],
)
def test_unsafe_code_is_refused(
    functions: Functions, tmp_path: Path, entries: list[tuple[str | zipfile.ZipInfo, str]]
) -> None:
    with pytest.raises(InvalidSetting):
        functions.create("name", SETTINGS, make_zip(*entries))

    for directory in ("code", "unpacked"):
        assert list((tmp_path / "functions" / directory).iterdir()) == []


def test_code_with_wrong_contents_is_refused(functions: Functions) -> None:
    """The list of files is at the end, so damage in the middle only shows when unpacking."""
    code = make_zip(("main.py", "original"))

    with pytest.raises(InvalidSetting):
        functions.create("name", SETTINGS, code.replace(b"original", b"modified"))


def test_code_with_too_many_files_is_refused(functions: Functions) -> None:
    code = make_zip(*((str(number), "") for number in range(50_001)))

    with pytest.raises(CodeTooLarge):
        functions.create("name", SETTINGS, code)


def test_code_is_refused_when_the_disk_is_nearly_full(identity: Identity, tmp_path: Path) -> None:
    free = shutil.disk_usage(tmp_path).free
    functions = Functions(
        tmp_path / "full", identity, "home-1", tmp_path / "api", min_free=free * 2
    )

    with pytest.raises(NoSpaceForCode):
        functions.create("name", SETTINGS, make_zip(("main.py", "")))
    functions.close()


def test_code_is_kept_until_a_backup_has_finished(functions: Functions, tmp_path: Path) -> None:
    functions.create("name", SETTINGS, make_zip(("main.py", "")))
    [code] = (tmp_path / "functions" / "code").iterdir()

    with BackupLock(tmp_path / "functions" / "backup-lock").for_backup():
        functions.delete("name")
        assert code.exists()

    deadline = time.monotonic() + 5
    while code.exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_leftover_code_is_removed_at_startup(
    functions: Functions, identity: Identity, tmp_path: Path
) -> None:
    functions.create("name", SETTINGS, make_zip(("main.py", "")))
    functions.close()
    directory = tmp_path / "functions"
    [known] = (directory / "code").iterdir()
    (directory / "code" / "leftover").write_text("")
    (directory / "unpacked" / known.name / "main.py").write_text("damaged by a power cut")

    Functions(directory, identity, "home-1", tmp_path / "api").close()

    assert list((directory / "code").iterdir()) == [known]
    # It is unpacked again when it is needed.
    assert list((directory / "unpacked").iterdir()) == []


# Invocations


def replace_podman(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, script: str) -> None:
    """The script also writes down its environment."""
    directory = tmp_path / "bin"
    directory.mkdir()
    program = directory / "podman"
    program.write_text(f"#!/bin/sh\nenv > {tmp_path}/environment\n{script}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}:{os.environ['PATH']}")


def invoke(functions: Functions) -> None:
    asyncio.run(functions.invoke("name", "arn", b"{}", "id"))


def test_functions_do_not_run_without_limits(
    functions: Functions, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    replace_podman(
        monkeypatch,
        tmp_path,
        """[ "$1" = images ] && echo id || { cat > /dev/null; echo '{"limited": false}'; }""",
    )
    monkeypatch.setenv("MINICLOUD_ADMIN_SECRET_ACCESS_KEY", "recognisable")
    functions.create("name", SETTINGS, make_zip(("main.py", "")))

    with pytest.raises(FunctionsUnavailable, match="Delegate=yes"):
        invoke(functions)

    assert "recognisable" not in (tmp_path / "environment").read_text()


def test_missing_image_is_explained(
    functions: Functions, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    replace_podman(monkeypatch, tmp_path, '[ "$1" = images ] || exit 125')
    functions.create("name", SETTINGS, make_zip(("main.py", "")))

    with pytest.raises(FunctionsUnavailable, match="build-runtime"):
        invoke(functions)


def test_function_without_a_role_does_not_run(functions: Functions, identity: Identity) -> None:
    functions.create("name", SETTINGS, make_zip(("main.py", "")))
    identity.delete_entity(Kind.ROLE, "role")

    with pytest.raises(RoleNotUsable):
        invoke(functions)


def test_code_is_let_go_and_credentials_end_after_a_failure(
    functions: Functions, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, identity: Identity
) -> None:
    replace_podman(monkeypatch, tmp_path, "exit 125")
    sessions: list[AccessKey] = []
    start = identity.start_session

    def start_session(role: str) -> AccessKey:
        sessions.append(start(role))
        return sessions[-1]

    monkeypatch.setattr(identity, "start_session", start_session)
    functions.create("name", SETTINGS, make_zip(("main.py", "")))

    with pytest.raises(FunctionsUnavailable):
        invoke(functions)
    functions.delete("name")

    [session] = sessions
    assert identity.find_access_key(session.id) is None
    assert not identity.is_allowed(session, "s3:GetObject", "arn:aws:s3:::bucket/key")
    assert list((tmp_path / "functions" / "code").iterdir()) == []


# The script that prepares a machine


@pytest.mark.parametrize(
    ("available", "taken", "expected"),
    [
        (4_294_967_295, "", "minicloud:100000:65536"),
        (4_294_967_295, "tom:100000:65536\n", "tom:100000:65536\nminicloud:165536:65536"),
        (4_294_967_295, "minicloud:5:5\n", "minicloud:5:5"),
        (65_537, "", "minicloud:20000:40000"),
        (65_537, "tom:20000:40000\n", None),
    ],
    ids=["first", "after-another", "already-there", "container", "none-left"],
)
def test_user_ids_are_free(
    tmp_path: Path, available: int, taken: str, expected: str | None
) -> None:
    (tmp_path / "uid_map").write_text(f"         0       1001          1\n 1 5 {available - 1}\n")
    (tmp_path / "subuid").write_text(taken)
    script = (DEPLOY / "add-user-ids.sh").read_text()
    script = script.replace("/proc/self", str(tmp_path)).replace("/etc", str(tmp_path))
    assert not re.search(r"(?<!\w)/etc/", script)
    bash = shutil.which("bash")
    assert bash

    result = subprocess.run([bash], input=script, capture_output=True, text=True)

    assert (result.returncode == 0) == (expected is not None), result.stderr
    assert (tmp_path / "subuid").read_text().strip() == (expected or taken.strip())
