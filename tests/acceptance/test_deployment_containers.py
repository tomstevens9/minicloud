"""An upgrade tries functions, databases and services too, and brings them back if it fails.

docs/operations.md, "What the script does". The machine is the one in test_service_installation.py,
with a running database and a running service.
"""

from __future__ import annotations

import json

import pytest
import test_service_installation as installed
from test_database_installation import GIT, query, run
from test_service_installation import ecs, starts, wait_for_start

pytestmark = pytest.mark.timeout(900)

machine = installed.machine
service = installed.service

UPGRADE = "bash /opt/minicloud/deploy/upgrade.sh"


def publish(machine: str, change: str) -> None:
    run(
        machine,
        "rm -rf /srv/work\n"
        "git clone --quiet /srv/origin.git /srv/work\n"
        "cd /srv/work\n"
        f"{change}\n"
        'test -n "$(git diff)"\n'
        f"{GIT} commit --quiet --all --message change\n"
        "git push --quiet origin main\n",
    )


def test_functions_databases_and_services_have_to_work_afterwards(service: str) -> None:
    before = starts(service)
    publish(service, "echo 'A new sentence.' >> docs/operations.md")

    run(service, UPGRADE)

    # What the smoke test found before the upgrade, and then waited for.
    works = json.loads(run(service, "cat /opt/minicloud-releases/checks/input"))
    [arn] = ecs(service, "ListServices", cluster="home")["serviceArns"]
    assert works == {
        "objects": True,
        "functions": True,
        "databases": ["recipes"],
        "services": [arn],
    }
    assert starts(service) > before
    assert query(service, "SELECT value FROM kept") == "original"


def test_version_that_cannot_run_functions_is_replaced(service: str) -> None:
    before, version = starts(service), run(service, "git -C /opt/minicloud rev-parse HEAD")
    publish(
        service,
        """sed -i 's/^_SUPERVISOR = .*/_SUPERVISOR = "raise SystemExit(1)"/' """
        "src/minicloud/functions/service.py",
    )

    output = run(service, f"if {UPGRADE} 2>&1; then echo 'it did not fail'; exit 1; fi")

    assert "running a function doesn't work" in output
    assert "is back, and nothing that was written is lost" in output
    assert run(service, "git -C /opt/minicloud rev-parse HEAD") == version
    # Once for the new version, and once for the old one.
    wait_for_start(service, before + 1)
    assert query(service, "SELECT value FROM kept") == "original"
