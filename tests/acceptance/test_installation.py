"""Following the operations guide on a clean machine gives a working service.

The machine is a Podman container that runs Debian and systemd. It has curl and nothing else that
the guide might need, and restarting it is a reboot. This repository is copied to /opt/minicloud,
and then the tests run the guide's own commands: each `bash` block in a section, in order, as root.

So docs/operations.md must have the sections in SECTIONS, and the commands in "Installing",
"Backing up" and "Restoring" must work exactly as they are written. These tests need the internet.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
GUIDE = ROOT / "docs" / "operations.md"
SECTIONS = [
    "Installing",
    "Configuring",
    "Upgrading",
    "Backing up",
    "Restoring",
    "Finding problems",
]
IMAGE = "localhost/minicloud-test-machine"
CONTAINERFILE = """
FROM docker.io/library/debian:13
RUN apt-get update && apt-get install -y --no-install-recommends \
    systemd systemd-sysv ca-certificates curl
CMD ["/sbin/init"]
"""

# boto3 and everything it needs. All of it is pure Python, so it also works in the machine.
CLIENT_PACKAGES = ["boto3", "botocore", "dateutil", "jmespath", "s3transfer", "urllib3"]
CLIENT = """
import json, sys
import boto3

endpoint, key, secret, calls = json.load(sys.stdin)
s3 = boto3.client(
    "s3",
    endpoint_url=endpoint,
    region_name="home-1",
    aws_access_key_id=key,
    aws_secret_access_key=secret,
)
for operation, parameters in calls:
    response = getattr(s3, operation)(**parameters)
print(response["Body"].read().decode() if "Body" in response else "")
"""

pytestmark = pytest.mark.timeout(300)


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


@dataclass(frozen=True)
class Machine:
    name: str

    def run(self, script: str) -> str:
        """Run a script as root. It stops at the first command that fails."""
        return podman(
            "exec", "--interactive", self.name, "bash", "-euo", "pipefail", input=script.encode()
        )

    def process_id(self) -> int:
        return int(self.run("systemctl show --property MainPID --value minicloud"))

    def wait_until_healthy(self) -> None:
        self.run(
            "for attempt in $(seq 60); do\n"
            '  [ "$(curl -s http://127.0.0.1:9001/health)" = ok ] && exit 0\n'
            "  sleep 0.5\n"
            "done\n"
            "journalctl --no-pager --unit minicloud | tail -n 30\n"
            "exit 1"
        )

    def s3(self, *calls: tuple[str, dict[str, str]]) -> str:
        """Call S3 with boto3, inside the machine. Return the body of the last response."""
        process = f"/proc/{self.process_id()}"
        environment = dict(
            line.split("=", 1) for line in self.run(f"cat {process}/environ").split("\0") if line
        )
        request = [
            "http://127.0.0.1:9000",
            environment["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
            environment["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
            calls,
        ]
        python = self.run(f"readlink {process}/exe").strip()
        return podman(
            *("exec", "--interactive", "--env", "PYTHONPATH=/opt/client", self.name),
            *(python, "-c", CLIENT),
            input=json.dumps(request).encode(),
        ).removesuffix("\n")


def copy_repository(machine: Machine) -> None:
    """Copy what git would, including changes that have not been committed yet."""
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
    machine.run("mkdir /opt/minicloud /opt/client")
    podman("cp", "-", f"{machine.name}:/opt/minicloud", input=archive)


def copy_client(machine: Machine) -> None:
    for package in CLIENT_PACKAGES:
        spec = importlib.util.find_spec(package)
        assert spec and spec.origin
        path = Path(spec.origin)
        source = path.parent if path.name == "__init__.py" else path
        podman("cp", str(source), f"{machine.name}:/opt/client/{source.name}")


@pytest.fixture(scope="module")
def machine() -> Iterator[Machine]:
    """A machine on which someone has followed the guide's "Installing" section."""
    commands = guide_commands("Installing")
    podman("build", "--tag", IMAGE, "-", input=CONTAINERFILE.encode())
    machine = Machine(f"minicloud-test-{uuid.uuid4().hex}")
    # Root on a real machine can read the environment of any process.
    options = ["--detach", "--systemd=always", "--cap-add=SYS_PTRACE"]
    podman("run", *options, "--name", machine.name, IMAGE)
    try:
        machine.run("systemctl is-system-running --wait || true")
        copy_repository(machine)
        copy_client(machine)
        machine.run(commands)
        machine.wait_until_healthy()
        machine.s3(("create_bucket", {"Bucket": "bucket"}))
        yield machine
    finally:
        podman("rm", "--force", "--time", "5", machine.name)


def test_guide_covers_everything() -> None:
    headings = re.findall(r"^## (.*)$", GUIDE.read_text(), re.M)
    assert [heading for heading in headings if heading in SECTIONS] == SECTIONS


def test_service_runs_as_its_own_user(machine: Machine) -> None:
    status = machine.run(f"cat /proc/{machine.process_id()}/status")
    [user_ids] = re.findall(r"^Uid:\s+(.*)$", status, re.M)
    names = {
        machine.run(f"id --name --user {user_id}").strip() for user_id in set(user_ids.split())
    }
    assert names == {"minicloud"}


def test_other_users_cannot_read_secrets(machine: Machine) -> None:
    """Neither the admin's secret nor the data, which has the secrets of all other users."""
    machine.run("useradd someone-else 2>/dev/null || true")
    unit = machine.run("systemctl show minicloud --property EnvironmentFiles --value").split()
    files = [word for word in unit if word.startswith("/")]
    assert files
    for path in [*files, "/var/lib/minicloud"]:
        machine.run(f"test -e {path}")
        machine.run(f"! runuser -u someone-else -- test -r {path}")


def test_service_restarts_after_being_killed(machine: Machine) -> None:
    machine.s3(("put_object", {"Bucket": "bucket", "Key": "killed", "Body": "kept"}))
    before = machine.process_id()

    machine.run(f"kill -KILL {before}")
    machine.wait_until_healthy()

    assert machine.process_id() != before
    assert machine.s3(("get_object", {"Bucket": "bucket", "Key": "killed"})) == "kept"


def test_service_starts_after_a_reboot(machine: Machine) -> None:
    machine.s3(("put_object", {"Bucket": "bucket", "Key": "rebooted", "Body": "kept"}))

    podman("restart", "--time", "20", machine.name)
    machine.run("systemctl is-system-running --wait || true")
    machine.wait_until_healthy()

    assert machine.s3(("get_object", {"Bucket": "bucket", "Key": "rebooted"})) == "kept"


def test_guide_backs_up_and_restores(machine: Machine) -> None:
    machine.s3(("put_object", {"Bucket": "bucket", "Key": "backed-up", "Body": "original"}))
    before = machine.process_id()

    machine.run(guide_commands("Backing up"))

    assert machine.process_id() == before, "the server must keep running during a backup"
    machine.s3(
        ("put_object", {"Bucket": "bucket", "Key": "backed-up", "Body": "changed since"}),
        ("put_object", {"Bucket": "bucket", "Key": "new", "Body": "added since"}),
    )

    machine.run(guide_commands("Restoring"))
    machine.wait_until_healthy()

    assert machine.s3(("get_object", {"Bucket": "bucket", "Key": "backed-up"})) == "original"
    listing = machine.run("systemctl show minicloud --property User --value")
    assert listing.strip() == "minicloud"


def test_console_and_doc_site_are_installed(machine: Machine) -> None:
    """The service serves both, with the site built from the documents on the machine."""
    console = machine.run("curl --silent --show-error --fail http://127.0.0.1:9001/console/")
    assert "Secret access key" in console
    site = machine.run("curl --silent --show-error --fail http://127.0.0.1:9001/docs/")
    assert "Mini cloud" in site
