"""An installation changes to a release and back, as docs/operations.md says under "Upgrading".

The machine is like the one in test_deployment_scripts.py, and these tests need the internet too.
The releases exist only there. Their numbers are higher than any that Mini cloud will have soon.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_deployment_scripts import (
    CONTAINERFILE,
    GIT,
    IMAGE,
    UPGRADE,
    guide_commands,
    podman,
    process_id,
    publish,
    run,
    s3,
    wait_until_healthy,
)

ROOT = Path(__file__).parents[2]
PYTHON = "/opt/minicloud/.venv/bin/python"
NEWEST_BACKUP = "backup=$(ls /var/backups/minicloud/*.tar | tail -n 1)\n"
# A step that changes nothing. Servers without it refuse the data all the same.
NEW_FORMAT = "sed -i '$ s/^]$/    \"\",\\n]/' src/minicloud/parameters/schema.py"

pytestmark = pytest.mark.timeout(600)


def release(machine: str, version: str, change: str = "true") -> None:
    """Publish a version with a tag, as docs/releasing.md says."""
    publish(
        machine,
        f"sed -i 's/^version = .*/version = \"{version}\"/' pyproject.toml\n"
        f'sed -i \'/^name = "minicloud"$/ {{ n; s/.*/version = "{version}"/ }}\' uv.lock\n'
        f"{change}",
    )
    run(machine, f"cd /srv/work; git tag v{version}; git push --quiet origin v{version}")


@pytest.fixture(scope="module")
def machine() -> Iterator[str]:
    """It follows main, which is at 90.1.0. The format of the data is new in that release."""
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
    podman("run", "--detach", "--systemd=always", "--name", name, IMAGE)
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
        release(name, "90.0.0")
        release(name, "90.0.1")
        release(name, "90.1.0", NEW_FORMAT)
        yield name
    finally:
        podman("rm", "--force", "--time", "5", name)


def installed(machine: str) -> str:
    return run(machine, f"{PYTHON} -m minicloud --version").strip()


def running(machine: str) -> str:
    """The version that the server logged when it started."""
    lines = run(machine, "journalctl --unit minicloud --output cat --no-pager").splitlines()
    started = [json.loads(line) for line in lines if '"starting"' in line]
    return str(started[-1]["version"])


def test_changing_between_releases_keeps_the_data(machine: str) -> None:
    s3(machine, "kept", "--request PUT")
    s3(machine, "kept/key", "--request PUT", "--data-binary original")

    for version in ("90.0.1", "90.0.0", "90.0.1"):
        run(machine, f"{UPGRADE} {version}")

        wait_until_healthy(machine)
        assert installed(machine) == f"minicloud {version}"
        assert running(machine) == version
        assert s3(machine, "kept/key") == "original"


def test_going_back_over_a_new_format_needs_the_backup_from_before(machine: str) -> None:
    run(machine, f"{UPGRADE} 90.0.1")
    s3(machine, "bucket", "--request PUT")
    s3(machine, "bucket/key", "--request PUT", "--data-binary original")
    run(machine, f"{UPGRADE} 90.1.0")
    backup = run(machine, "ls /var/backups/minicloud/*.tar | tail -n 1").strip()
    s3(machine, "bucket/key", "--request PUT", "--data-binary changed")
    process = process_id(machine)

    output = run(machine, f"if {UPGRADE} 90.0.1 2>&1; then echo 'it did not fail'; exit 1; fi")

    assert "Going back" in output
    assert installed(machine) == "minicloud 90.1.0"
    assert process_id(machine) == process

    run(machine, f"{UPGRADE} 90.0.1 --before-restoring")

    assert process_id(machine) == process, "the newer version runs until the backup is restored"
    assert s3(machine, "bucket/key") == "changed"

    commands = guide_commands("Restoring")
    assert NEWEST_BACKUP in commands
    run(machine, commands.replace(NEWEST_BACKUP, f"backup={backup}\n"))

    wait_until_healthy(machine)
    assert running(machine) == "90.0.1"
    assert s3(machine, "bucket/key") == "original"
