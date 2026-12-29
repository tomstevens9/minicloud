"""Following the operations guide on a clean machine lets the service run functions.

They are optional, so the guide has a section of its own for them, "Running functions". It comes
after "Installing", and these tests run the `bash` blocks of both, in order, as root.

This is like test_installation.py, but the machine there may not run containers of its own. This
one may, and its /var/lib is a real disk, as Podman needs. Neither gives the machine more access
to this one: it still runs as the user who runs the tests. These tests need the internet.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import re
import shutil
import subprocess
import uuid
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from systemd_machine import wait_for_controllers

ROOT = Path(__file__).parents[2]
GUIDE = ROOT / "docs" / "operations.md"
# The same machine as in test_installation.py.
IMAGE = "localhost/minicloud-test-machine"
CONTAINERFILE = """
FROM docker.io/library/debian:13
RUN apt-get update && apt-get install -y --no-install-recommends \
    systemd systemd-sysv ca-certificates curl
CMD ["/sbin/init"]
"""

CLIENT_PACKAGES = ["boto3", "botocore", "dateutil", "jmespath", "s3transfer", "urllib3"]
# Deploys a function, invokes it, and prints the response's payload.
CLIENT = """
import base64, json, sys
import boto3

key, secret, name, code = json.load(sys.stdin)
settings = {
    "endpoint_url": "http://127.0.0.1:9000",
    "region_name": "home-1",
    "aws_access_key_id": key,
    "aws_secret_access_key": secret,
}
iam, functions = boto3.client("iam", **settings), boto3.client("lambda", **settings)
service = {"Service": "lambda.amazonaws.com"}
trust = {"Effect": "Allow", "Principal": service, "Action": "sts:AssumeRole"}
document = json.dumps({"Version": "2012-10-17", "Statement": [trust]})
role = iam.create_role(RoleName=name, AssumeRolePolicyDocument=document)["Role"]["Arn"]
functions.create_function(
    FunctionName=name,
    Runtime="python3.14",
    Role=role,
    Handler="main.handler",
    Timeout=20,
    Code={"ZipFile": base64.b64decode(code)},
)
print(functions.invoke(FunctionName=name)["Payload"].read().decode())
"""

pytestmark = pytest.mark.timeout(600)


def podman(*arguments: str, input: bytes | None = None) -> str:
    program = shutil.which("podman")
    assert program, "these tests need Podman: https://podman.io/docs/installation"
    result = subprocess.run([program, *arguments], check=False, input=input, capture_output=True)
    assert result.returncode == 0, (result.stdout + result.stderr).decode()
    return result.stdout.decode()


def guide_commands(section: str) -> str:
    """Everything in the section's `bash` blocks."""
    found = re.search(rf"^## {section}\n(.*?)(?=^## |\Z)", GUIDE.read_text(), re.M | re.S)
    assert found, f"the guide has no section called {section}"
    blocks: list[str] = re.findall(r"^```bash\n(.*?)^```", found[1], re.M | re.S)
    assert blocks, f"{section} has no commands"
    return "".join(blocks)


def run(machine: str, script: str) -> str:
    """Run a script as root. It stops at the first command that fails."""
    return podman(
        "exec", "--interactive", machine, "bash", "-euo", "pipefail", input=script.encode()
    )


def wait_until_healthy(machine: str) -> None:
    run(
        machine,
        "for attempt in $(seq 60); do\n"
        '  [ "$(curl -s http://127.0.0.1:9001/health)" = ok ] && exit 0\n'
        "  sleep 0.5\n"
        "done\n"
        "journalctl --no-pager --unit minicloud | tail -n 30\n"
        "exit 1",
    )


def invoke(machine: str, source: str) -> Any:
    """Deploy a function with boto3, inside the machine, and return what it returns."""
    process = "/proc/" + run(machine, "systemctl show -p MainPID --value minicloud").strip()
    lines = run(machine, f"cat {process}/environ").split("\0")
    environment = dict(line.split("=", 1) for line in lines if line)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("main.py", source)
    request = [
        environment["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
        environment["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
        f"function-{uuid.uuid4().hex}",
        base64.b64encode(buffer.getvalue()).decode(),
    ]
    python = run(machine, f"readlink {process}/exe").strip()
    return json.loads(
        podman(
            *("exec", "--interactive", "--env", "PYTHONPATH=/opt/client", machine),
            *(python, "-c", CLIENT),
            input=json.dumps(request).encode(),
        )
    )


def copy_files(machine: str) -> None:
    """Copy this repository, with changes that aren't committed yet, and boto3."""
    git, tar = shutil.which("git"), shutil.which("tar")
    assert git and tar
    files = subprocess.run(
        [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    archive = subprocess.run(
        # `podman cp` fails if there are more zeros at the end than tar needs.
        [
            *(tar, "--create", "--null", "--files-from=-", "--owner=0", "--group=0"),
            "--blocking-factor=1",
        ],
        cwd=ROOT,
        input=files,
        capture_output=True,
        check=True,
    ).stdout
    run(machine, "mkdir /opt/minicloud /opt/client")
    podman("cp", "-", f"{machine}:/opt/minicloud", input=archive)
    for package in CLIENT_PACKAGES:
        spec = importlib.util.find_spec(package)
        assert spec and spec.origin
        path = Path(spec.origin)
        source = path.parent if path.name == "__init__.py" else path
        podman("cp", str(source), f"{machine}:/opt/client/{source.name}")


@pytest.fixture(scope="module")
def machine() -> Iterator[str]:
    commands = guide_commands("Installing") + guide_commands("Running functions")
    podman("build", "--tag", IMAGE, "-", input=CONTAINERFILE.encode())
    name = f"minicloud-test-{uuid.uuid4().hex}"
    options = ["--detach", "--systemd=always", "--privileged", "--volume=/var/lib"]
    podman("run", *options, "--name", name, IMAGE)
    try:
        wait_for_controllers(name)
        run(name, "systemctl is-system-running --wait || true")
        copy_files(name)
        run(name, commands)
        wait_until_healthy(name)
        yield name
    finally:
        podman("rm", "--force", "--volumes", "--time", "5", name)


def test_guide_has_functions_after_installing() -> None:
    headings = re.findall(r"^## (.*)$", GUIDE.read_text(), re.M)
    assert headings.index("Running functions") == headings.index("Installing") + 1


def test_service_runs_functions(machine: str) -> None:
    assert invoke(machine, "def handler(event, context): return 'it works'") == "it works"


def test_limits_apply_in_the_service(machine: str) -> None:
    """Podman ignores them without an error if the service isn't set up for it."""
    memory = invoke(machine, "def handler(event, context): return len(bytearray(300 * 2**20))")
    assert memory["errorType"] == "Runtime.ExitError"

    limits = invoke(
        machine,
        "def handler(event, context):\n"
        "  names = ['memory.max', 'pids.max', 'cpu.max']\n"
        "  return [open(f'/sys/fs/cgroup/{name}').read().split()[0] for name in names]",
    )
    assert "max" not in limits
    assert int(limits[0]) == 128 * 2**20


def test_running_function_may_finish_when_the_service_stops(machine: str) -> None:
    """The server gives requests 5 seconds. systemd must not stop the function itself."""
    source = "import time\ndef handler(event, context):\n  time.sleep(3)\n  return 'finished'"
    with ThreadPoolExecutor(1) as executor:
        invocation = executor.submit(invoke, machine, source)
        run(
            machine,
            "for attempt in $(seq 200); do\n"
            "  for file in /proc/[0-9]*/cmdline; do\n"
            # The program that runs the handler
            "    if { tr '\\0' ' ' < \"$file\"; } 2>/dev/null | grep -q '^/usr.*python.* -P -c'\n"
            "    then sleep 0.5; systemctl restart minicloud; exit 0; fi\n"
            "  done\n"
            "  sleep 0.1\n"
            "done\n"
            "echo 'the function did not start'; exit 1",
        )

        assert invocation.result() == "finished"

    wait_until_healthy(machine)


def test_functions_still_run_after_a_reboot(machine: str) -> None:
    podman("restart", "--time", "20", machine)
    wait_for_controllers(machine)
    run(machine, "systemctl is-system-running --wait || true")
    wait_until_healthy(machine)

    assert invoke(machine, "def handler(event, context): return 'it works'") == "it works"
    left = run(machine, "cd / && runuser -u minicloud -- podman ps --all --quiet || true")
    assert left.strip() == ""
