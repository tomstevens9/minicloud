"""The operations guide, `upgrade.sh` and a reboot work on a machine with a service.

SPEC.md, milestone 13: "The service comes back after killing its container, the server, or the
machine, with its volume as it was." The machine is the one in test_database_installation.py, so it
has a database too.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import pytest
import test_database_installation as installed
from service_client import ONE_AT_A_TIME, wait_until
from systemd_machine import wait_for_controllers
from test_database_installation import GIT, GUIDE, guide_commands, run

pytestmark = pytest.mark.timeout(600)

machine = installed.machine

VOLUME = "/var/lib/minicloud/services/volumes/photos/data"
# Each start leaves a line. The first works only if the database has started before.
APP = """
import socket, time
socket.create_connection(("127.0.0.1", 5432), timeout=3).close()
with open("/data/starts", "a") as file: file.write("started\\n")
time.sleep(100000)
"""


def ecs(machine: str, action: str, **parameters: Any) -> dict[str, Any]:
    """Send a request to ECS as the admin."""
    body = json.dumps(parameters)
    assert "'" not in body
    answer = run(
        machine,
        ". /etc/minicloud/minicloud.env\n"
        "curl --silent --show-error --fail-with-body --aws-sigv4 aws:amz:home-1:ecs "
        '--user "$MINICLOUD_ADMIN_ACCESS_KEY_ID:$MINICLOUD_ADMIN_SECRET_ACCESS_KEY" '
        "--header 'Content-Type: application/x-amz-json-1.1' "
        f"--header 'X-Amz-Target: AmazonEC2ContainerServiceV20141113.{action}' "
        f"--data-binary '{body}' http://127.0.0.1:9000/",
    )
    found: dict[str, Any] = json.loads(answer)
    return found


def starts(machine: str) -> int:
    return int(run(machine, f"{{ cat {VOLUME}/starts 2> /dev/null || true; }} | wc -l"))


def wait_for_start(machine: str, after: int) -> None:
    try:
        wait_until(lambda: starts(machine) > after, "the service has started", 120)
    except AssertionError as error:
        log = run(machine, "journalctl --unit minicloud --no-pager --lines 50")
        raise AssertionError(f"{error}\n{log}") from None


@pytest.fixture(scope="module")
def service(machine: str) -> Iterator[str]:
    """The name of the machine, once it runs a service."""
    installed.query(machine, "SELECT 1")
    ecs(machine, "CreateCluster", clusterName="home")
    container = {
        "name": "web",
        # The image for functions, because it is there and has Python.
        "image": "localhost/minicloud-python3.14:1",
        "memory": 64,
        "stopTimeout": 2,
        "entryPoint": ["python3", "-c"],
        "command": [APP],
        "mountPoints": [{"sourceVolume": "photos", "containerPath": "/data"}],
    }
    shared = {"scope": "shared", "autoprovision": True}
    ecs(
        machine,
        "RegisterTaskDefinition",
        family="web",
        networkMode="awsvpc",
        containerDefinitions=[container],
        volumes=[{"name": "photos", "dockerVolumeConfiguration": shared}],
    )
    ecs(
        machine,
        "CreateService",
        cluster="home",
        serviceName="web",
        taskDefinition="web",
        desiredCount=1,
        deploymentConfiguration=ONE_AT_A_TIME,
    )
    wait_for_start(machine, 0)
    yield machine


def test_limits_apply_in_the_service(service: str) -> None:
    limits = run(
        service,
        "for file in /proc/[0-9]*/cmdline; do\n"
        '  command=$(tr "\\0\\n" "  " < "$file" 2> /dev/null)\n'
        '  if [[ "$command" == "python3 -c "*/data/starts* ]]; then\n'
        '    group=$(cut -d : -f 3 "$(dirname "$file")/cgroup")\n'
        '    cat "/sys/fs/cgroup$group/memory.max"; exit\n'
        "  fi\n"
        "done",
    )
    assert int(limits) == 64 * 1024**2


def test_upgrade_and_restore(service: str) -> None:
    before = starts(service)
    run(
        service,
        "git clone --quiet /srv/origin.git /srv/work\n"
        "cd /srv/work\n"
        "echo 'A new sentence.' >> docs/operations.md\n"
        f"{GIT} commit --quiet --all --message change\n"
        "git push --quiet origin main\n",
    )
    run(service, "bash /opt/minicloud/deploy/upgrade.sh")
    wait_for_start(service, before)
    listing = run(service, "tar --list --file /var/backups/minicloud/*.tar")
    assert "services/volumes/photos/backup.tar" in listing

    # The upgrade has made a backup, from before this.
    run(service, f"touch {VOLUME}/later")
    run(service, guide_commands("Restoring"))
    wait_for_start(service, before)
    assert run(service, f"ls {VOLUME}").split() == ["starts"]


def test_reboot(service: str) -> None:
    before = starts(service)
    installed.podman("restart", "--time", "60", service)
    wait_for_controllers(service)
    run(service, "systemctl is-system-running --wait || true")
    wait_for_start(service, before)


def test_import_volume(service: str) -> None:
    """The commands of the guide, for which the file has the owner of a user in Docker."""
    section = GUIDE.read_text().split("\n### Importing a volume\n")[1].split("\n### ")[0]
    [commands] = re.findall(r"^```\n(.*?)^```", section, re.M | re.S)
    commands = commands.replace("photos", "imported")
    run(service, "mkdir /srv/old && echo soup > /srv/old/title && chown -R 1000:1000 /srv/old")
    run(service, "tar --create --numeric-owner --directory=/srv/old --file=/root/imported.tar .")
    run(service, f"set -e\n{commands}")
    volume = "/var/lib/minicloud/services/volumes/imported"
    assert run(service, f"stat --format=%U {volume} {volume}/*").split() == ["minicloud"] * 2
    assert run(service, "ls /var/lib/minicloud/*.tar 2> /dev/null || true") == ""
    run(service, "touch /root/imported.tar")
    assert "exists" in run(service, f"set +e\nexec 2>&1\n{commands}")
    run(service, f"rm -r {volume}")


def test_remove_volume(service: str) -> None:
    [command] = re.findall(r"^runuser .* remove-volume .*$", GUIDE.read_text(), re.M)
    refused = run(service, f"cd /\n{command} 2>&1 || true")
    assert "uses the volume" in refused
    ecs(service, "UpdateService", cluster="home", service="web", desiredCount=0)

    def stopped() -> bool:
        [found] = ecs(service, "DescribeServices", cluster="home", services=["web"])["services"]
        return bool(found["runningCount"] == 0)

    wait_until(stopped, "the task has stopped")
    run(service, f"cd /\n{command}")
    assert run(service, "ls /var/lib/minicloud/services/volumes") == ""
