"""The functions component on its own, for what the acceptance tests can't easily cause.

Nothing here needs Podman: a small script takes its place.
"""

import asyncio
import base64
import io
import json
import os
import re
import shutil
import stat
import subprocess
import time
import tracemalloc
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
    Outcome,
    RoleNotUsable,
    Settings,
    build_image,
)
from minicloud.identity import AccessKey, Identity, Kind
from minicloud.podman import PodmanUnavailable, podman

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
    functions = Functions(
        tmp_path / "functions", identity, "home-1", tmp_path / "api", tmp_path / "databases"
    )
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


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_code_cannot_use_up_the_memory(functions: Functions, method: int) -> None:
    """Python limits how much it decompresses at once only for the usual method, and these zip
    files say that they contain less than they do."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as archive:
        archive.writestr("main.py", bytes(64 * 1024 * 1024))
    code = bytearray(buffer.getvalue())
    for signature, size in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        position = code.rindex(signature) + size
        code[position : position + 4] = (1000).to_bytes(4, "little")

    tracemalloc.start()
    try:
        with pytest.raises(InvalidSetting):
            functions.create("name", SETTINGS, bytes(code))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 16 * 1024 * 1024


def test_code_with_too_many_files_is_refused(functions: Functions) -> None:
    code = make_zip(*((str(number), "") for number in range(50_001)))

    with pytest.raises(CodeTooLarge):
        functions.create("name", SETTINGS, code)


def test_code_is_refused_when_the_disk_is_nearly_full(identity: Identity, tmp_path: Path) -> None:
    free = shutil.disk_usage(tmp_path).free
    functions = Functions(
        tmp_path / "full",
        identity,
        "home-1",
        tmp_path / "api",
        tmp_path / "databases",
        min_free=free * 2,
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

    Functions(directory, identity, "home-1", tmp_path / "api", tmp_path / "databases").close()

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


@pytest.mark.parametrize("status", [125, 126, 127])
def test_container_that_cannot_start_is_not_the_function_s_fault(
    functions: Functions, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    """Podman passes on some errors from the program that starts containers as 126 and 127."""
    replace_podman(
        monkeypatch,
        tmp_path,
        f"""[ "$1" = images ] && echo id || {{ echo 'no cpu controller' >&2; exit {status}; }}""",
    )
    functions.create("name", SETTINGS, make_zip(("main.py", "")))

    with pytest.raises(FunctionsUnavailable, match="no cpu controller"):
        invoke(functions)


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


# Logs


def answer(log: bytes) -> str:
    """A stand-in for Podman whose functions succeed and write this."""
    header = json.dumps({"limited": True, "failed": False, "log": base64.b64encode(log).decode()})
    return f"""[ "$1" = images ] && echo id || {{ cat > /dev/null; echo '{header}'; echo null; }}"""


def test_only_the_latest_invocations_are_kept(
    functions: Functions, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    replace_podman(monkeypatch, tmp_path, answer(b"\xff\0"))
    for name in ("name", "other"):
        functions.create(name, SETTINGS, make_zip(("main.py", "")))
    asyncio.run(functions.invoke("other", "arn", b"{}", "of the other"))
    for number in range(53):
        asyncio.run(functions.invoke("name", "arn", b"{}", str(number)))

    kept = functions.recent_invocations("name")

    assert [invocation.request_id for invocation in kept] == [str(n) for n in range(52, 2, -1)]
    assert {invocation.log for invocation in kept} == {b"\xff\0"}
    assert [entry.request_id for entry in functions.recent_invocations("other")] == ["of the other"]


def test_logs_are_deleted_with_the_function(
    functions: Functions, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Even if it is deleted while it runs. A new one with its name must not have them."""
    replace_podman(monkeypatch, tmp_path, answer(b"private"))
    functions.create("name", SETTINGS, make_zip(("main.py", "")))
    invoke(functions)
    assert len(functions.recent_invocations("name")) == 1

    record = functions._store.record_invocation

    def delete_first(name: str, request_id: str, outcome: Outcome) -> None:
        functions.delete("name")
        record(name, request_id, outcome)

    monkeypatch.setattr(functions._store, "record_invocation", delete_first)
    invoke(functions)
    functions.create("name", SETTINGS, make_zip(("main.py", "")))
    assert functions.recent_invocations("name") == []


def test_result_is_returned_even_if_the_log_cannot_be_kept(
    functions: Functions, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    replace_podman(monkeypatch, tmp_path, answer(b""))
    functions.create("name", SETTINGS, make_zip(("main.py", "")))

    def fail(*_: object) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr(functions._store, "record_invocation", fail)
    outcome = asyncio.run(functions.invoke("name", "arn", b"{}", "id"))
    assert outcome.payload == b"null\n"


# The image


def test_updating_the_image_removes_the_old_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Podman only takes away its name. One that is still used can go the next time."""
    replace_podman(
        monkeypatch,
        tmp_path,
        f"""
echo "$@" >> {tmp_path}/commands
case "$*" in
  *dangling*label*) echo unused; echo used;;
  *dangling*) echo unused; echo used; echo old-python; echo someone-else-s;;
  *docker.io*) echo old-python;;
  images*) [ -e {tmp_path}/committed ] && echo new || echo old;;
  commit*) touch {tmp_path}/committed;;
  rmi*used) [ "$2" = unused ] || exit 2;;
esac""",
    )

    assert asyncio.run(build_image(update=True))

    commands = (tmp_path / "commands").read_text().splitlines()
    removed = {command.split()[-1] for command in commands if command.startswith("rmi ")}
    assert removed == {"old", "unused", "used", "old-python"}


# The script that prepares a machine


@pytest.mark.parametrize(
    ("available", "taken", "expected"),
    [
        (4_294_967_295, "", "minicloud:100000:65536"),
        (4_294_967_295, "tom:100000:65536\n", "tom:100000:65536\nminicloud:165536:65536"),
        (4_294_967_295, "tom:100000:65536", "tom:100000:65536\nminicloud:165536:65536"),
        (4_294_967_295, "minicloud:5:5\n", "minicloud:5:5"),
        (65_537, "", "minicloud:20000:40000"),
        (65_537, "tom:20000:40000\n", None),
    ],
    ids=[
        "first",
        "after-another",
        "after-an-unfinished-line",
        "already-there",
        "container",
        "none-left",
    ],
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

    result = subprocess.run([bash], check=False, input=script, capture_output=True, text=True)

    assert (result.returncode == 0) == (expected is not None), result.stderr
    assert (tmp_path / "subuid").read_text().strip() == (expected or taken.strip())


def test_podman_that_cannot_be_started_is_a_problem_with_the_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when there is too little memory to start a program. It is not the function's fault."""
    program = tmp_path / "podman"
    program.write_text("#!/nonexistent/interpreter\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(PodmanUnavailable, match="could not be started"):
        asyncio.run(podman("version"))
