"""The optional parts of the operations guide work: upgrading, off-site backups and the firewall.

As in test_installation.py, the machine is a Podman container that runs Debian and systemd, and the
tests run the guide's own `bash` blocks as root. /opt/minicloud is a git clone there, as it is on a
machine that is upgraded with deploy/upgrade.sh. These tests need the internet.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
GUIDE = ROOT / "docs" / "operations.md"
IMAGE = "localhost/minicloud-test-deployment"
CONTAINERFILE = """
FROM docker.io/library/debian:13
RUN apt-get update && apt-get install -y --no-install-recommends \
    systemd systemd-sysv ca-certificates curl git
CMD ["/sbin/init"]
"""
GIT = "git -c user.name=Test -c user.email=test@example.com"
UPGRADE = "bash /opt/minicloud/deploy/upgrade.sh"

pytestmark = pytest.mark.timeout(400)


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


def s3(machine: str, path: str, *options: str) -> str:
    """Send a request to S3 as the admin."""
    return run(
        machine,
        ". /etc/minicloud/minicloud.env\n"
        "curl --silent --show-error --fail --aws-sigv4 aws:amz:home-1:s3 "
        '--user "$MINICLOUD_ADMIN_ACCESS_KEY_ID:$MINICLOUD_ADMIN_SECRET_ACCESS_KEY" '
        f"{' '.join(options)} http://127.0.0.1:9000/{path}",
    )


def process_id(machine: str) -> str:
    return run(machine, "systemctl show --property MainPID --value minicloud").strip()


def version(machine: str) -> str:
    return run(machine, "git -C /opt/minicloud rev-parse HEAD").strip()


def publish(machine: str, change: str) -> None:
    """Run a command that changes the files, and push the result to where the machine gets them."""
    run(
        machine,
        "rm -rf /srv/work\n"
        "git clone --quiet /srv/origin.git /srv/work\n"
        "cd /srv/work\n"
        f"{change}\n"
        f"{GIT} commit --quiet --all --message change\n"
        "git push --quiet\n",
    )


@pytest.fixture(scope="module")
def machine() -> Iterator[str]:
    git, tar = shutil.which("git"), shutil.which("tar")
    assert git and tar
    # What git would copy, including changes that have not been committed yet.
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
    podman("build", "--tag", IMAGE, "-", input=CONTAINERFILE.encode())
    name = f"minicloud-test-{uuid.uuid4().hex}"
    options = ["--detach", "--systemd=always", "--cap-add=NET_ADMIN"]
    podman("run", *options, "--name", name, IMAGE)
    try:
        run(name, "systemctl is-system-running --wait || true; mkdir /srv/first")
        podman("cp", "-", f"{name}:/srv/first", input=archive)
        run(
            name,
            "cd /srv/first\n"
            "git init --quiet --initial-branch main\n"
            "git add --all\n"
            f"{GIT} commit --quiet --message first\n"
            "git clone --quiet --bare /srv/first /srv/origin.git\n"
            "git clone --quiet /srv/origin.git /opt/minicloud\n",
        )
        run(name, guide_commands("Installing"))
        wait_until_healthy(name)
        yield name
    finally:
        podman("rm", "--force", "--time", "5", name)


def test_upgrade_installs_the_newest_version(machine: str) -> None:
    before, process = version(machine), process_id(machine)
    publish(machine, "echo 'A new sentence.' >> docs/operations.md")

    run(machine, UPGRADE)

    assert version(machine) != before
    assert process_id(machine) != process
    wait_until_healthy(machine)
    page = run(machine, "curl --silent --fail http://127.0.0.1:9001/docs/docs/operations/")
    assert "A new sentence." in page
    assert run(machine, "ls /var/backups/minicloud").strip().endswith(".tar")


def test_failed_upgrade_leaves_the_old_version_running(machine: str) -> None:
    before, process = version(machine), process_id(machine)
    publish(machine, "echo 'not a lock file' > uv.lock")

    try:
        output = run(machine, f"if {UPGRADE} 2>&1; then echo 'it did not fail'; exit 1; fi")
    finally:
        run(machine, f"git -C /srv/origin.git update-ref refs/heads/main {before}")

    assert "The upgrade failed" in output
    assert version(machine) == before
    assert process_id(machine) == process
    wait_until_healthy(machine)


def test_upgrade_refuses_to_overwrite_changes(machine: str) -> None:
    before = version(machine)
    run(machine, "echo changed >> /opt/minicloud/README.md")

    try:
        output = run(machine, f"if {UPGRADE} 2>&1; then echo 'it did not fail'; exit 1; fi")
    finally:
        run(machine, "git -C /opt/minicloud checkout --quiet README.md")

    assert "changes of its own" in output
    assert version(machine) == before


def test_guide_backs_up_off_site_and_restores(machine: str) -> None:
    s3(machine, "bucket", "--request PUT")
    s3(machine, "bucket/key", "--request PUT", "--data-binary original")
    # The guide asks for this file between two blocks. A directory stands in for the other place.
    run(
        machine,
        "install -d -m 700 /etc/minicloud-offsite\n"
        "cat > /etc/minicloud-offsite/env <<END\n"
        "RESTIC_REPOSITORY=/srv/restic\n"
        "RESTIC_PASSWORD_FILE=/etc/minicloud-offsite/password\n"
        "END\n",
    )

    run(machine, guide_commands("Backing up off-site"))

    assert run(machine, "ls -A /var/backups/minicloud-offsite") == "", "the local copy is removed"
    run(machine, "systemctl is-active minicloud-offsite-backup.timer")
    settings = "etc/minicloud/minicloud.env"
    run(machine, f"cmp /{settings} /root/minicloud-offsite/{settings}")
    s3(machine, "bucket/key", "--request PUT", "--data-binary changed")

    run(machine, guide_commands("Restoring"))

    wait_until_healthy(machine)
    assert s3(machine, "bucket/key") == "original"


def test_firewall_lets_the_machine_itself_in(machine: str) -> None:
    run(machine, guide_commands("Using it through Tailscale"))

    assert "drop" in run(machine, "nft list table inet minicloud")
    run(machine, "systemctl restart minicloud-firewall")
    assert run(machine, "nft list table inet minicloud").count("drop") == 1
    wait_until_healthy(machine)
