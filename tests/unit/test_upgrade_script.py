"""Which version deploy/upgrade.sh installs, and when it refuses.

The acceptance tests run it on a real machine. test_switch_release.py is about what happens then.
"""

import fcntl
import re
from pathlib import Path

import pytest
from upgrade_machine import Machine, make_machine

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "deploy" / "upgrade.sh"


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return make_machine(tmp_path)


def test_no_version_means_the_newest_of_the_branch(machine: Machine) -> None:
    machine.publish("v0.3.0")
    machine.publish(lock="3")

    result = machine.upgrade()

    assert result.returncode == 0, result.stderr
    assert machine.branch() == "main"
    newest = machine.git("rev-parse", "main", repository="origin")
    assert machine.git("rev-parse", "HEAD") == newest
    assert machine.running() == machine.installed()


def test_branch_goes_on_being_followed(machine: Machine) -> None:
    for number in ("3", "4"):
        machine.publish(lock=number)

        assert machine.upgrade().returncode == 0

        assert (machine.current / "uv.lock").read_text().strip() == number


@pytest.mark.parametrize("host", ["::1", "127.0.0.1"])
def test_server_is_reached_at_the_address_in_the_settings(machine: Machine, host: str) -> None:
    options = f"MINICLOUD_OPTIONS=--host {host} --port 9200 --management-port 9100"
    machine.write_file("etc/minicloud/minicloud.env", options)

    result = machine.upgrade("0.2.0")

    assert result.returncode == 0, result.stderr
    address = f"[{host}]" if ":" in host else host
    assert f"http://{address}:9100/health" in machine.calls()
    assert f"check_server.py check http://{address}:9200" in machine.calls()


def test_backup_leaves_as_much_space_as_the_server_does(machine: Machine) -> None:
    machine.write_file("etc/minicloud/minicloud.env", "MINICLOUD_OPTIONS='--min-free-mib=7'")

    machine.upgrade("0.2.0")

    assert re.search(r"minicloud backup .*--min-free-mib 7 ", machine.calls())


def test_nothing_happens_during_a_backup_or_another_upgrade(
    tmp_path: Path, machine: Machine
) -> None:
    with (tmp_path / "run" / "minicloud-offsite.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        result = machine.upgrade()

    assert result.returncode == 1
    assert "is running" in result.stderr
    assert not machine.releases.exists()


@pytest.mark.parametrize("version", ["0.2.0", "v0.2.0"])
def test_release_replaces_a_branch(machine: Machine, version: str) -> None:
    result = machine.upgrade(version)

    assert result.returncode == 0, result.stderr
    assert (machine.installed(), machine.branch()) == ("v0.2.0", "")
    assert machine.running() == "v0.2.0"


def test_release_is_found_after_the_clone_was_made(machine: Machine) -> None:
    assert machine.upgrade("0.2.0").returncode == 0
    machine.publish("v0.3.0", schema="3")

    assert machine.upgrade("0.3.0").returncode == 0

    assert machine.installed() == "v0.3.0"


def test_branch_replaces_a_release(machine: Machine) -> None:
    # As someone has it who cloned a release, and so never had the branch.
    machine.clone("--branch=v0.1.0")

    result = machine.upgrade("main")

    assert result.returncode == 0, result.stderr
    assert machine.branch() == "main"
    newest = machine.git("rev-parse", "main", repository="origin")
    assert machine.git("rev-parse", "HEAD") == newest


def test_after_a_release_the_version_must_be_given(machine: Machine) -> None:
    """It could mean the newest release, or the branch. Someone should read the changelog first."""
    assert machine.upgrade("0.1.1", "--before-restoring").returncode == 0

    result = machine.upgrade()

    assert result.returncode == 1
    assert "v0.1.1 is installed" in result.stderr
    assert "The newest is v0.2.0" in result.stderr
    assert machine.installed() == "v0.1.1"


def test_going_back_keeps_the_data_if_the_format_is_the_same(machine: Machine) -> None:
    machine.clone("--branch=v0.1.1")

    for version in ("0.1.0", "0.1.1", "0.1.0"):
        result = machine.upgrade(version)

        assert result.returncode == 0, result.stderr
        assert machine.installed() == machine.running() == f"v{version}"


@pytest.mark.parametrize("start", ["v0.2.0", "main"])
def test_going_back_is_refused_if_the_format_has_changed(machine: Machine, start: str) -> None:
    machine.clone(f"--branch={start}")
    before = machine.installed()

    result = machine.upgrade("0.1.1")

    assert result.returncode == 1
    assert "Going back" in result.stderr
    assert "minicloud backup" not in machine.calls()
    assert machine.installed() == machine.running() == before


def test_going_back_is_refused_if_a_component_was_added(tmp_path: Path, machine: Machine) -> None:
    """The older version would ignore its data, and leave it out of backups."""
    new = tmp_path / "origin" / "src" / "minicloud" / "queues" / "schema.py"
    new.parent.mkdir(parents=True)
    new.write_text("1")
    machine.publish("v0.3.0")
    assert machine.upgrade("0.3.0").returncode == 0

    result = machine.upgrade("0.2.0")

    assert result.returncode == 1
    assert machine.installed() == "v0.3.0"


def test_going_back_before_restoring_does_not_start_the_older_version(machine: Machine) -> None:
    result = machine.upgrade("0.1.1", "--before-restoring")

    assert result.returncode == 0, result.stderr
    assert machine.installed() == "v0.1.1"
    assert "Now restore a backup" in result.stdout
    assert "minicloud backup" in machine.calls()
    assert "systemctl st" not in machine.calls()


@pytest.mark.parametrize("start", ["main", "v0.2.0"])
def test_nothing_changes_if_the_new_version_cannot_be_installed(
    machine: Machine, start: str
) -> None:
    machine.clone(f"--branch={start}")
    machine.publish("v0.3.0", lock="broken")
    before, branch = machine.git("rev-parse", "HEAD"), machine.branch()

    for wanted in ("0.3.0", "main"):
        result = machine.upgrade(wanted)

        assert result.returncode == 1
        assert "The upgrade failed" in result.stderr
        assert "systemctl st" not in machine.calls()
        assert (machine.git("rev-parse", "HEAD"), machine.branch()) == (before, branch)


@pytest.mark.parametrize("wanted", ["9.9.9", "no-such-branch", "deploy", "--no-such-option"])
def test_unknown_version_changes_nothing(machine: Machine, wanted: str) -> None:
    before = machine.git("rev-parse", "HEAD")

    result = machine.upgrade(wanted)

    assert result.returncode != 0
    assert "uv sync" not in machine.calls()
    assert (machine.git("rev-parse", "HEAD"), machine.branch()) == (before, "main")


def test_version_that_is_installed_is_left_alone(machine: Machine) -> None:
    assert machine.upgrade("0.2.0").returncode == 0
    before = machine.calls()

    result = machine.upgrade("0.2.0")

    assert result.returncode == 0
    assert "installed already" in result.stdout
    assert machine.calls().count("systemctl stop") == before.count("systemctl stop") == 1


def test_branch_without_the_installed_version_is_refused(machine: Machine) -> None:
    """Going back by accident could need a backup."""
    assert machine.upgrade("main").returncode == 0
    before = machine.installed()
    machine.git("reset", "--quiet", "--hard", "v0.1.1", repository="origin")

    result = machine.upgrade()

    assert result.returncode == 1
    assert "doesn't have the version that is installed" in result.stderr
    assert machine.installed() == machine.running() == before


def test_release_must_be_published_on_github(tmp_path: Path, machine: Machine) -> None:
    """A tag is there before the release workflow has checked anything."""
    address = "https://github.com/someone/minicloud"
    machine.git("remote", "set-url", "origin", f"{address}.git")
    machine.git("config", f"url.{tmp_path}/origin.insteadOf", f"{address}.git")
    machine.write_file("published", "v0.1.0")

    result = machine.upgrade("0.2.0")

    assert result.returncode == 1
    assert "not a published release" in result.stderr
    assert "uv sync" not in machine.calls()
    machine.write_file("published", "v0.2.0")
    assert machine.upgrade("0.2.0").returncode == 0
    assert "https://api.github.com/repos/someone/minicloud/releases/tags/v0.2.0" in machine.calls()


def test_release_that_is_still_here_can_be_installed_offline(
    tmp_path: Path, machine: Machine
) -> None:
    machine.publish("v0.2.1")
    for version in ("0.2.0", "0.2.1"):
        assert machine.upgrade(version).returncode == 0
    (tmp_path / "origin").rename(tmp_path / "unreachable")

    assert machine.upgrade("0.2.0").returncode == 0
    result = machine.upgrade("main")

    assert result.returncode == 1
    assert "could not be fetched" in result.stderr
    assert machine.running() == "v0.2.0"


def test_every_format_is_in_a_file_that_the_script_compares() -> None:
    """Otherwise, it would go back to a version that can't read the data."""
    package = ROOT / "src" / "minicloud"
    opened = {
        path: re.findall(r"(?<!class )\bDatabase\((.*)", path.read_text())
        for path in package.rglob("*.py")
        # Opens copies of all of them, with the steps that it is given.
        if path.name != "upgrade_check.py"
    }
    components = {path.parent for path, calls in opened.items() if calls}

    assert [
        call for calls in opened.values() for call in calls if "schema.STEPS)" not in call
    ] == []
    assert {path / "schema.py" for path in components} == set(package.glob("*/schema.py"))
    assert "'src/minicloud/*/schema.py'" in SCRIPT.read_text()
