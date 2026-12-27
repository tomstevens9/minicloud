"""What a function can't do: reach the host, the internet or secrets, or use up the machine.

SPEC.md: "Limits on time, memory, CPU and process count. Not root, and no access to the host
filesystem", and "Containers can reach the API port, but not the management port or the internet."
Tests of the time and memory limits are in test_function_invocations.py, with the errors they give.

A function's code is trusted no more than any other input, so these functions misbehave on purpose.
"""

from __future__ import annotations

import os
import re
import signal
import socket
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest

if TYPE_CHECKING:
    from conftest import Installation, Server

MIB = 1024 * 1024

pytestmark = [pytest.mark.usefixtures("function_runtime"), pytest.mark.timeout(300)]


# The host


def test_function_is_not_root(server: Server) -> None:
    source = """
import os

def handler(event, context):
    status = dict(line.split(":\\t", 1) for line in open("/proc/self/status") if ":\\t" in line)
    return {
        "user": os.getuid(),
        "group": os.getgid(),
        "capabilities": [int(status[name], 16) for name in ("CapPrm", "CapEff", "CapBnd")],
        "no_new_privileges": status["NoNewPrivs"].strip(),
    }
"""
    result = server.deploy(source).result()

    assert result["user"] != 0
    assert result["group"] != 0
    assert result["capabilities"] == [0, 0, 0]
    assert result["no_new_privileges"] == "1"


def test_host_files_cannot_be_seen(server: Server, tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("secret")
    source = """
import os

def handler(event, context):
    return {"tmp": os.path.exists("/tmp"), "found": [p for p in event if os.path.exists(p)]}
"""
    # The home directory itself may exist in the container too, as /root does, so look for a file.
    with NamedTemporaryFile(dir=Path.home(), prefix=".minicloud-test-") as in_home:
        paths = [secret, server.data_dir, server.log_path, Path(__file__), Path(in_home.name)]
        assert all(path.exists() for path in paths)

        # /tmp exists in the container too, so it shows that the function can find anything at all.
        assert server.deploy(source).result([str(path) for path in paths]) == {
            "tmp": True,
            "found": [],
        }


def test_only_tmp_can_be_written_to(server: Server) -> None:
    source = """
import os

def handler(event, context):
    writable = {}
    code = os.path.dirname(__file__)
    for directory in ["", "etc", "usr", "var", code, "tmp"]:
        path = os.path.join("/", directory, "new-file")
        try:
            with open(path, "w") as file:
                file.write("x")
            writable[directory] = True
        except OSError:
            pass
    return writable
"""
    assert server.deploy(source).result() == {"tmp": True}


def test_other_processes_cannot_be_seen(server: Server) -> None:
    source = """
import os

def handler(event, context):
    commands = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                commands.append(open(f"/proc/{name}/cmdline").read())
            except OSError:
                pass
    return commands
"""
    commands = server.deploy(source).result()

    assert commands
    assert not [command for command in commands if "--data-dir" in command]


# The network


def test_only_the_api_can_be_reached(server: Server) -> None:
    source = """
import socket
import boto3
from botocore.exceptions import ClientError

def reachable(host, port):
    try:
        socket.create_connection((host, port), timeout=1).close()
        return True
    except OSError:
        return False

def handler(event, context):
    try:
        boto3.client("s3").list_buckets()
    except ClientError as error:
        api = error.response["Error"]["Code"]  # it has no permissions, but it got an answer
    return {"api": api, "reached": [t for t in event if reachable(*t)]}
"""
    management_port = urlsplit(server.management_url).port
    with socket.create_server(("127.0.0.1", 0)) as other_service:
        other_port = other_service.getsockname()[1]
        # The first is the container itself. Podman uses the rest for the host.
        hosts = ["127.0.0.1", "host.containers.internal", "169.254.1.2", "10.0.2.2", _address()]
        targets = [[host, port] for host in hosts for port in (management_port, other_port)]
        targets += [["1.1.1.1", 443], ["8.8.8.8", 53], ["example.com", 80]]

        result = server.deploy(source, Timeout=30).result(targets)

        # They do accept connections, only not from the function.
        for port in (management_port, other_port):
            socket.create_connection(("127.0.0.1", port), timeout=5).close()

    assert result == {"api": "AccessDenied", "reached": []}


def _address() -> str:
    """This machine's address on its network. Nothing is sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            return "127.0.0.1"
        address: str = probe.getsockname()[0]
        return address


# Using up the machine


def test_number_of_processes_is_limited(server: Server) -> None:
    source = """
import os, signal, time

def handler(event, context):
    children = []
    try:
        while len(children) < 3000:
            child = os.fork()
            if not child:
                time.sleep(60)
                os._exit(0)
            children.append(child)
    except OSError:
        pass
    for child in children:
        os.kill(child, signal.SIGKILL)
    return len(children)
"""
    function = server.deploy(source, Timeout=30, MemorySize=1024)

    # AWS allows 1,024. A function needs some to do anything useful.
    assert 50 <= function.result() <= 1024
    function.assert_no_containers()


def test_function_uses_at_most_one_cpu(server: Server) -> None:
    source = """
import os, resource, time

def handler(event, context):
    started = time.monotonic()
    for _ in range(4):
        if not os.fork():
            while time.monotonic() < started + 3:
                pass
            os._exit(0)
    for _ in range(4):
        os.wait()
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (usage.ru_utime + usage.ru_stime) / (time.monotonic() - started)
"""
    assert server.deploy(source, Timeout=20).result() < 1.2


def test_function_cannot_fill_the_disk(server: Server) -> None:
    """A function may write 512 MB to /tmp, as in AWS.

    It is given enough memory in case the files count as that.
    """
    source = """
def handler(event, context):
    written = 0
    try:
        with open("/tmp/file", "wb", buffering=0) as file:
            while written < 600:
                written += file.write(bytes(2**20)) / 2**20
    except OSError:
        pass
    return written
"""
    assert 500 <= server.deploy(source, Timeout=40, MemorySize=1024).result() <= 512


def test_endless_output_does_not_fill_the_server(installation: Installation) -> None:
    source = """
def handler(event, context):
    for _ in range(300):
        print("x" * 2**20)
    print("the end")
"""
    with installation.run() as server:
        outcome = server.deploy(source, Timeout=40).invoke()
        status = Path(f"/proc/{server.process_id}/status").read_text()
        on_disk = sum(p.stat().st_size for p in installation.data_dir.rglob("*") if p.is_file())

    assert not outcome.failed, outcome.payload
    assert "the end" in outcome.log
    peak = re.search(r"^VmHWM:\s+(\d+) kB$", status, re.MULTILINE)
    assert peak
    assert int(peak[1]) * 1024 < 200 * MIB
    assert on_disk + installation.log_path.stat().st_size < 20 * MIB


# Secrets


def test_secrets_are_not_shown_to_the_rest_of_the_machine(
    installation: Installation,
) -> None:
    """Any user of the machine can read the command line of every process."""
    source = """
import os, waiting

def handler(event, context):
    waiting.wait(event, [os.environ["AWS_SECRET_ACCESS_KEY"], os.environ["AWS_SESSION_TOKEN"]])
"""
    own_secret = "recognisable-secret"
    with installation.run() as server:
        server.client().create_bucket(Bucket="bucket")
        function = server.deploy_waiting(
            "bucket", source, Environment={"Variables": {"PASSWORD": own_secret}}
        )
        with function.start("bucket") as invocation:
            commands = _command_lines()
            invocation.finish()

    log = installation.log_path.read_text()
    assert function.name in log
    assert any(str(installation.data_dir) in command for command in commands)
    for secret in (own_secret, *invocation.message):
        assert secret not in log
        assert not [command for command in commands if secret in command]


def test_events_and_results_are_not_logged_by_the_server(installation: Installation) -> None:
    with installation.run() as server:
        function = server.deploy("def handler(event, context): return event[::-1]")
        assert function.result("confidential") == "laitnedifnoc"

    log = installation.log_path.read_text()
    assert "confidential" not in log
    assert "laitnedifnoc" not in log


def _command_lines() -> list[str]:
    commands = []
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            commands.append(path.read_bytes().decode(errors="replace"))
        except OSError:
            continue  # it has just ended
    return commands


# Containers


def test_containers_are_removed_when_the_server_stops(installation: Installation) -> None:
    with installation.run() as server:
        server.client().create_bucket(Bucket="bucket")
        function = server.deploy_waiting("bucket")
        with function.start("bucket"):
            assert len(function.containers()) == 1
            os.kill(server.process_id, signal.SIGTERM)

    function.assert_no_containers()


def test_containers_are_removed_after_the_server_was_killed(installation: Installation) -> None:
    with installation.run() as server:
        server.client().create_bucket(Bucket="bucket")
        function = server.deploy_waiting("bucket")
        with function.start("bucket"):
            assert len(function.containers()) == 1
            server.kill()

    with installation.run():
        function.assert_no_containers(within_seconds=10)


def test_server_leaves_the_containers_of_others_alone(
    server: Server, bucket: str, installation: Installation
) -> None:
    function = server.deploy_waiting(bucket)

    with function.start(bucket) as invocation:
        with installation.run():
            pass
        assert len(function.containers()) == 1
        assert invocation.finish().payload == "finished"

    function.assert_no_containers()
