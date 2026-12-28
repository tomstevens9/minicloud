"""An upgrade that goes wrong leaves a working server, as docs/operations.md says.

The machine is the one in test_releases.py, and these tests need the internet too. They publish
releases that are broken on purpose. tests/unit/test_switch_release.py covers more ways to fail, but
with stand-ins for systemd and the server.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
import test_releases as releases
from test_deployment_scripts import (
    GIT,
    GUIDE,
    UPGRADE,
    process_id,
    run,
    s3,
    version,
    wait_until_healthy,
)
from test_releases import NEW_FORMAT, installed, running

pytestmark = pytest.mark.timeout(600)

machine = releases.machine

# Notices if one of these doesn't fit the source any more.
CHANGED = '\ntest -n "$(git diff src)"'
CLONE = "/opt/minicloud.before-releases"
# The server ends as soon as it is started. Other commands, such as the backup, still work.
DOES_NOT_START = (
    "sed -i 's/^def _start(.*/&\\n    sys.exit(\"broken on purpose\")/' src/minicloud/__main__.py"
    + CHANGED
)
# The health check works, but S3 doesn't, because the API's port has the console instead.
NO_API = (
    "sed -i 's/_config(gateway\\[0\\]/_config(management[0]/' src/minicloud/__main__.py" + CHANGED
)


def release_after(machine: str, older: str, version: str, change: str) -> None:
    """Publish a release with the same format of the data as an older one, which main has left."""
    run(
        machine,
        "rm -rf /srv/patch\n"
        f"git clone --quiet --branch v{older} /srv/origin.git /srv/patch 2> /dev/null\n"
        "cd /srv/patch\n"
        f"sed -i 's/^version = .*/version = \"{version}\"/' pyproject.toml\n"
        f'sed -i \'/^name = "minicloud"$/ {{ n; s/.*/version = "{version}"/ }}\' uv.lock\n'
        f"{change}\n"
        f"{GIT} commit --quiet --all --message change\n"
        f"git tag v{version}\n"
        f"git push --quiet origin v{version}\n",
    )


def failed_upgrade(machine: str, version: str) -> str:
    """What an upgrade prints that has to fail."""
    return run(machine, f"if {UPGRADE} {version} 2>&1; then echo 'it did not fail'; exit 1; fi")


def last_deployment(machine: str) -> dict[str, Any]:
    line = run(machine, "tail -n 1 /var/log/minicloud-deployments.jsonl")
    entry: dict[str, Any] = json.loads(line)
    return entry


def is_moved(machine: str) -> bool:
    return run(machine, "if [ -L /opt/minicloud ]; then echo moved; fi") != ""


def guide_block(text: str) -> str:
    """The commands in the guide that have this text in them."""
    blocks: list[str] = re.findall(r"^```\w*\n(.*?)^```", GUIDE.read_text(), re.M | re.S)
    [found] = [block for block in blocks if text in block]
    return found


def test_first_upgrade_moves_the_clone_and_can_be_undone(machine: str) -> None:
    before = version(machine)
    release_after(machine, "90.0.1", "90.0.10", DOES_NOT_START)

    output = failed_upgrade(machine, "90.0.10")

    assert "is back, and nothing that was written is lost" in output
    assert not is_moved(machine)
    assert version(machine) == before
    wait_until_healthy(machine)

    s3(machine, "moved", "--request PUT")
    run(machine, f"{UPGRADE} 90.0.1")

    assert is_moved(machine)
    assert installed(machine) == "minicloud 90.0.1"
    assert running(machine) == "90.0.1"
    entry = last_deployment(machine)
    assert (entry["outcome"], entry["to"]) == ("succeeded", "v90.0.1")
    run(machine, f"test -e {entry['backup']}")

    run(machine, guide_block(f"mv {CLONE} /opt/minicloud"))

    wait_until_healthy(machine)
    assert not is_moved(machine)
    assert version(machine) == before
    s3(machine, "moved/key", "--request PUT", "--data-binary original")

    run(machine, f"{UPGRADE} 90.0.1")

    assert is_moved(machine)
    assert s3(machine, "moved/key") == "original"


@pytest.mark.parametrize(
    ("number", "change", "reason"),
    [("90.0.11", DOES_NOT_START, "health check"), ("90.0.12", NO_API, "smoke test")],
)
def test_release_that_does_not_work_is_replaced_by_the_old_one(
    machine: str, number: str, change: str, reason: str
) -> None:
    run(machine, f"{UPGRADE} 90.0.1")
    bucket = f"before-{number}"
    s3(machine, bucket, "--request PUT")
    s3(machine, f"{bucket}/key", "--request PUT", "--data-binary original")
    release_after(machine, "90.0.1", number, change)

    output = failed_upgrade(machine, number)

    assert "v90.0.1 is back, and nothing that was written is lost" in output
    wait_until_healthy(machine)
    assert installed(machine) == "minicloud 90.0.1"
    assert running(machine) == "90.0.1"
    assert s3(machine, f"{bucket}/key") == "original"
    entry = last_deployment(machine)
    assert (entry["outcome"], entry["to"]) == ("went back", f"v{number}")
    assert reason in entry["reason"]


def test_release_with_a_new_format_needs_a_decision(machine: str) -> None:
    run(machine, f"{UPGRADE} 90.0.1")
    s3(machine, "decided", "--request PUT")
    s3(machine, "decided/key", "--request PUT", "--data-binary original")
    release_after(machine, "90.0.1", "90.2.0", f"{NEW_FORMAT}\n{NO_API}")

    output = failed_upgrade(machine, "90.2.0")

    assert "EVERYTHING WRITTEN SINCE THEN IS LOST" in output
    assert installed(machine) == "minicloud 90.2.0"
    [change] = last_deployment(machine)["format_changes"]
    assert re.fullmatch(r"parameters: \d+ to \d+", change)

    # The commands that it prints work as they are.
    [commands] = re.findall(r"^\(\n.*^\)\n", output, re.M | re.S)
    run(machine, commands)

    wait_until_healthy(machine)
    assert running(machine) == "90.0.1"
    assert s3(machine, "decided/key") == "original"


def test_killed_upgrade_is_dealt_with_by_the_next(machine: str) -> None:
    run(machine, f"{UPGRADE} 90.0.1")
    s3(machine, "killed", "--request PUT")
    s3(machine, "killed/key", "--request PUT", "--data-binary original")
    release_after(machine, "90.0.1", "90.0.13", "true")

    # This file exists from just before the server is stopped until the new version has passed.
    run(
        machine,
        f"setsid {UPGRADE} 90.0.13 > /root/killed.log 2>&1 < /dev/null &\n"
        "for attempt in $(seq 20000); do\n"
        "  if [ -e /opt/minicloud-releases/unfinished ]; then break; fi\n"
        "  sleep 0.01\n"
        "done\n"
        "test -e /opt/minicloud-releases/unfinished || { cat /root/killed.log; exit 1; }\n"
        # It leads a group, which everything that it runs is in.
        "kill -KILL -- -$!\n",
    )
    run(machine, "test -x /opt/minicloud/.venv/bin/python")

    # Which of the two depends on how far it was.
    output = run(machine, f"{UPGRADE} 90.0.13 2>&1 || true")

    assert "was interrupted" in output
    wait_until_healthy(machine)
    assert installed(machine) == f"minicloud {running(machine)}"
    run(machine, f"{UPGRADE} 90.0.13")
    assert running(machine) == "90.0.13"
    assert s3(machine, "killed/key") == "original"


def test_edited_unit_is_refused_and_a_drop_in_is_kept(machine: str) -> None:
    run(machine, f"{UPGRADE} 90.0.1")
    unit = "/etc/systemd/system/minicloud.service"
    release_after(machine, "90.0.1", "90.0.14", "echo '# A new line.' >> deploy/minicloud.service")
    run(
        machine,
        f"cp {unit} /root/unit\nsed -i 's/^RestartSec=.*/RestartSec=5/' {unit}\n",
    )
    process = process_id(machine)

    output = failed_upgrade(machine, "90.0.14")

    assert "+RestartSec=2" in output
    assert "systemctl edit minicloud.service" in output
    assert process_id(machine) == process

    run(
        machine,
        f"cp /root/unit {unit}\n"
        f"mkdir -p {unit}.d\n"
        f"printf '[Service]\\nRestartSec=5\\n' > {unit}.d/override.conf\n",
    )
    run(machine, f"{UPGRADE} 90.0.14")

    assert "# A new line." in run(machine, f"cat {unit}")
    delay = run(machine, "systemctl show --property RestartUSec --value minicloud")
    assert delay.strip() == "5s"
