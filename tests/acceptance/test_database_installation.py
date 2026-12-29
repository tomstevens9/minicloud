"""The operations guide, `upgrade.sh` and `offsite-backup.sh` work on a machine with databases.

SPEC.md, milestone 10. The machine is like the one in test_function_installation.py, but its
/opt/minicloud is a git clone, as in test_deployment_scripts.py. These tests run the guide's own
`bash` blocks as root, and need the internet.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from systemd_machine import wait_for_controllers

ROOT = Path(__file__).parents[2]
GUIDE = ROOT / "docs" / "operations.md"
# The same machine as in test_deployment_scripts.py.
IMAGE = "localhost/minicloud-test-deployment"
CONTAINERFILE = """
FROM docker.io/library/debian:13
RUN apt-get update && apt-get install -y --no-install-recommends \
    systemd systemd-sysv ca-certificates curl git
CMD ["/sbin/init"]
"""
GIT = "git -c user.name=Test -c user.email=test@example.com"
PASSWORD = "database-password"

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


def rds(machine: str, action: str, **parameters: str) -> str:
    """Send a request to RDS as the admin."""
    form = {"Action": action, "Version": "2014-10-31", **parameters}
    fields = " ".join(f"--data-urlencode '{name}={value}'" for name, value in form.items())
    return run(
        machine,
        ". /etc/minicloud/minicloud.env\n"
        "curl --silent --show-error --fail-with-body --aws-sigv4 aws:amz:home-1:rds "
        '--user "$MINICLOUD_ADMIN_ACCESS_KEY_ID:$MINICLOUD_ADMIN_SECRET_ACCESS_KEY" '
        f"{fields} http://127.0.0.1:9000/",
    )


def query(machine: str, statement: str) -> str:
    """What a statement prints, once the database is there to ask. If it never is, say why."""
    return run(
        machine,
        f"export PGPASSWORD={PASSWORD}\n"
        "for attempt in $(seq 120); do\n"
        "  psql --host 127.0.0.1 --username master postgres --command 'SELECT 1'"
        " > /dev/null 2>&1 && break\n"
        "  sleep 0.5\n"
        "done\n"
        "psql --host 127.0.0.1 --username master --no-align --tuples-only postgres <<'END'"
        " || { journalctl --unit minicloud --no-pager --lines 50; exit 1; }\n"
        f"{statement}\n"
        "END\n",
    ).strip()


@pytest.fixture(scope="module")
def machine() -> Iterator[str]:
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
    podman("build", "--tag", IMAGE, "-", input=CONTAINERFILE.encode())
    name = f"minicloud-test-{uuid.uuid4().hex}"
    options = ["--detach", "--systemd=always", "--privileged", "--volume=/var/lib"]
    podman("run", *options, "--name", name, IMAGE)
    try:
        wait_for_controllers(name)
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
        run(name, guide_commands("Installing") + guide_commands("Running functions"))
        run(name, "apt-get install -y --no-install-recommends postgresql-client")
        rds(
            name,
            "CreateDBInstance",
            DBInstanceIdentifier="recipes",
            DBInstanceClass="db.t4g.micro",
            Engine="postgres",
            AllocatedStorage="20",
            MasterUsername="master",
            MasterUserPassword=PASSWORD,
        )
        assert query(name, "CREATE TABLE kept AS SELECT 'original' AS value") == "SELECT 1"
        yield name
    finally:
        podman("rm", "--force", "--volumes", "--time", "5", name)


def test_upgrade_with_a_running_database(machine: str) -> None:
    before = run(machine, "git -C /opt/minicloud rev-parse HEAD")
    run(
        machine,
        "git clone --quiet /srv/origin.git /srv/work\n"
        "cd /srv/work\n"
        "echo 'A new sentence.' >> docs/operations.md\n"
        f"{GIT} commit --quiet --all --message change\n"
        "git push --quiet origin main\n",
    )

    run(machine, "bash /opt/minicloud/deploy/upgrade.sh")

    assert run(machine, "git -C /opt/minicloud rev-parse HEAD") != before
    assert query(machine, "SELECT value FROM kept") == "original"
    listing = run(machine, "tar --list --file /var/backups/minicloud/*.tar")
    assert "databases/" in listing


def test_limits_apply_in_the_service(machine: str) -> None:
    limits = run(
        machine,
        "for file in /proc/[0-9]*/comm; do\n"
        '  if [ "$(cat "$file" 2> /dev/null)" = postgres ]; then\n'
        '    group=$(cut -d : -f 3 "$(dirname "$file")/cgroup")\n'
        '    cat "/sys/fs/cgroup$group/memory.max"; exit\n'
        "  fi\n"
        "done",
    )

    assert int(limits) == 1024**3


def test_off_site_backup_with_a_running_database(machine: str) -> None:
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
    assert query(machine, "UPDATE kept SET value = 'changed'") == "UPDATE 1"

    run(machine, guide_commands("Restoring"))

    assert query(machine, "SELECT value FROM kept") == "original"


def test_database_comes_back_after_a_reboot(machine: str) -> None:
    value = query(machine, "SELECT value FROM kept")

    podman("restart", "--time", "60", machine)
    wait_for_controllers(machine)
    run(machine, "systemctl is-system-running --wait || true")

    assert query(machine, "SELECT value FROM kept") == value
