"""Which version deploy/upgrade.sh installs, and when it refuses.

The acceptance tests run it on a real machine. Here it works on a small repository in a temporary
directory, with stand-ins for the commands that need root.
"""

import fcntl
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "deploy" / "upgrade.sh"

STAND_INS = r"""
id() { echo 0; }
install() { mkdir -p "${@: -1}"; }
runuser() { echo "runuser $*"; }
systemctl() { echo "systemctl $*"; }
sleep() { :; }
# The real one refuses other addresses, such as http://::1:9001/health.
curl() { [[ ${*: -1} =~ ^http://(\[[0-9a-f:]+\]|[^:/]+):[0-9]+/health$ ]] && echo ok; }
uv() { if grep --quiet broken uv.lock; then return 1; fi; }
"""


@dataclass(frozen=True)
class Machine:
    directory: Path

    def git(self, *arguments: str, repository: str = "opt") -> str:
        git = shutil.which("git")
        assert git
        settings = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
        command = [git, "-C", str(self.directory / repository), *settings, *arguments]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()

    def publish(self, tag: str | None = None, **files: str) -> None:
        """Commit to the branch main, where the machine gets new versions from."""
        names = {"schema": "src/minicloud/storage/schema.py", "lock": "uv.lock"}
        for name, text in files.items():
            path = self.directory / "origin" / names.get(name, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "--all", repository="origin")
        self.git("commit", "--quiet", "--allow-empty", "--message=change", repository="origin")
        if tag:
            self.git("tag", tag, repository="origin")

    def upgrade(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        script = SCRIPT.read_text()
        for path, replacement in {
            "/opt/minicloud": "opt",
            "/var/backups/minicloud": "backups",
            "/etc/minicloud/minicloud.env": "settings",
            "/etc/systemd/system/": "units/",
            "/run/minicloud-offsite.lock": "lock",
        }.items():
            assert path in script
            script = script.replace(path, f"{self.directory}/{replacement}")
        bash = shutil.which("bash")
        assert bash
        return subprocess.run(
            [bash, "-s", "--", *arguments],
            check=False,
            input=STAND_INS + script,
            capture_output=True,
            text=True,
        )

    def installed(self) -> str:
        return self.git("describe", "--tags", "--always")

    def branch(self) -> str:
        return self.git("branch", "--show-current")


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    """It follows main, which is one commit past the newest of three releases.

    Only 0.2.0 changed the format of the data.
    """
    machine = Machine(tmp_path)
    for name in ("origin", "units"):
        (tmp_path / name).mkdir()
    (tmp_path / "settings").touch()
    machine.git("init", "--quiet", "--initial-branch=main", repository="origin")
    (tmp_path / "origin" / "deploy").mkdir()
    (tmp_path / "origin" / "deploy" / "minicloud.service").touch()
    machine.publish("v0.1.0", schema="1", lock="1")
    machine.publish("v0.1.1", lock="2")
    machine.publish("v0.2.0", schema="2")
    machine.publish()
    machine.git("clone", "--quiet", "origin", "opt", repository=".")
    return machine


def test_no_version_means_the_newest_of_the_branch(machine: Machine) -> None:
    machine.publish("v0.3.0")
    machine.publish(lock="3")

    result = machine.upgrade()

    assert result.returncode == 0, result.stderr
    assert machine.branch() == "main"
    newest = machine.git("rev-parse", "main", repository="origin")
    assert machine.git("rev-parse", "HEAD") == newest
    assert "systemctl restart minicloud" in result.stdout


@pytest.mark.parametrize("host", ["::1", "127.0.0.1"])
def test_health_is_checked_at_the_address_in_the_settings(
    tmp_path: Path, machine: Machine, host: str
) -> None:
    (tmp_path / "settings").write_text(f"MINICLOUD_OPTIONS=--host {host} --management-port 9100\n")

    result = machine.upgrade()

    assert result.returncode == 0, result.stderr


def test_backup_leaves_as_much_space_as_the_server_does(tmp_path: Path, machine: Machine) -> None:
    (tmp_path / "settings").write_text("MINICLOUD_OPTIONS='--min-free-mib=5000'\n")

    result = machine.upgrade()

    assert re.search(r"minicloud backup .*--min-free-mib 5000 ", result.stdout)


def test_nothing_happens_during_a_backup_or_another_upgrade(
    tmp_path: Path, machine: Machine
) -> None:
    with (tmp_path / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        result = machine.upgrade()

    assert result.returncode == 1
    assert "is running" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("version", ["0.2.0", "v0.2.0"])
def test_release_replaces_a_branch(machine: Machine, version: str) -> None:
    result = machine.upgrade(version)

    assert result.returncode == 0, result.stderr
    assert (machine.installed(), machine.branch()) == ("v0.2.0", "")
    assert result.stdout.index("minicloud backup") < result.stdout.index("systemctl restart")


def test_release_is_found_after_the_clone_was_made(machine: Machine) -> None:
    assert machine.upgrade("0.2.0").returncode == 0
    machine.publish("v0.3.0", schema="3")

    assert machine.upgrade("0.3.0").returncode == 0

    assert machine.installed() == "v0.3.0"


def test_branch_replaces_a_release(tmp_path: Path, machine: Machine) -> None:
    # As someone has it who cloned a release, and so never had the branch.
    shutil.rmtree(tmp_path / "opt")
    machine.git("clone", "--quiet", "--branch=v0.1.0", "origin", "opt", repository=".")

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
    assert result.stdout == ""


def test_going_back_keeps_the_data_if_the_format_is_the_same(machine: Machine) -> None:
    machine.git("checkout", "--quiet", "v0.1.1")

    result = machine.upgrade("0.1.0")

    assert result.returncode == 0, result.stderr
    assert machine.installed() == "v0.1.0"
    assert "systemctl restart minicloud" in result.stdout


@pytest.mark.parametrize("start", ["v0.2.0", "main"])
def test_going_back_is_refused_if_the_format_has_changed(machine: Machine, start: str) -> None:
    machine.git("checkout", "--quiet", start)
    before = machine.installed()

    result = machine.upgrade("0.1.1")

    assert result.returncode == 1
    assert "Going back" in result.stderr
    assert result.stdout == "", "not even a backup was made"
    assert machine.installed() == before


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
    assert "minicloud backup" in result.stdout
    assert "Now restore a backup" in result.stdout
    assert "systemctl restart" not in result.stdout


@pytest.mark.parametrize("start", ["main", "v0.2.0"])
def test_failure_puts_the_old_version_back(machine: Machine, start: str) -> None:
    machine.git("checkout", "--quiet", start)
    machine.publish("v0.3.0", lock="broken")
    before, branch = machine.git("rev-parse", "HEAD"), machine.branch()

    for wanted in ("0.3.0", "main"):
        result = machine.upgrade(wanted)

        assert result.returncode == 1
        assert "The upgrade failed" in result.stderr
        assert "systemctl" not in result.stdout
        assert (machine.git("rev-parse", "HEAD"), machine.branch()) == (before, branch)


@pytest.mark.parametrize("wanted", ["9.9.9", "no-such-branch", "deploy", "--no-such-option"])
def test_unknown_version_changes_nothing(machine: Machine, wanted: str) -> None:
    before = machine.git("rev-parse", "HEAD")

    result = machine.upgrade(wanted)

    assert result.returncode != 0
    assert result.stdout == ""
    assert (machine.git("rev-parse", "HEAD"), machine.branch()) == (before, "main")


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
