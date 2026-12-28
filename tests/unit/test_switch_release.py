"""What deploy/upgrade.sh leaves behind when something goes wrong, at each point where it can.

The acceptance tests in test_deployment_failures.py do some of this on a real machine.
"""

import os
import re
import signal
from pathlib import Path

import pytest
from upgrade_machine import Machine, make_machine

CLONE = "opt/minicloud.before-releases"
STOP, START = "systemctl stop minicloud", "systemctl start minicloud"
# Commands in the order in which an upgrade runs them, up to when the server is stopped.
BEFORE = [
    "uv sync * --only-group smoke*",
    "uv sync * --no-dev *",
    "uv run *",
    "python -m minicloud check-upgrade *",
    "python *check_server.py note *",
    "python -m minicloud backup *",
]
# Enough of them for what ends an upgrade from outside, because nothing has changed yet.
INSTALLING, BACKING_UP = BEFORE[1], BEFORE[-1]
AFTER = [
    STOP,
    "python -I -c *renameat2*/opt/minicloud",
    "systemctl daemon-reload",
    START,
    "sleep 15",
    "python *check_server.py check *",
]


@pytest.fixture(params=["clone", "releases"])
def machine(tmp_path: Path, request: pytest.FixtureRequest) -> Machine:
    """It runs 0.2.0, either from a clone or from its own directory. 0.2.1 has another unit."""
    machine = make_machine(tmp_path)
    if request.param == "clone":
        machine.clone("--branch=v0.2.0")
    else:
        assert machine.upgrade("0.2.0").returncode == 0
        (tmp_path / "calls").write_text("")
    machine.publish("v0.2.1", unit="third")
    return machine


def is_moved(machine: Machine) -> bool:
    return machine.current.is_symlink()


def unit(machine: Machine) -> str:
    return (machine.units / "minicloud.service").read_text().strip()


def assert_runs(machine: Machine, version: str) -> None:
    assert machine.running() == machine.installed() == version
    assert unit(machine) == {"v0.2.0": "second", "v0.2.1": "third"}.get(version, "third")
    assert not (machine.releases / "unfinished").exists()
    assert (machine.data / "content").read_text() == "original\n"


def test_everything_that_can_fail_comes_before_the_outage(machine: Machine) -> None:
    result = machine.upgrade("0.2.1")

    assert result.returncode == 0, result.stderr
    assert_runs(machine, "v0.2.1")
    calls = machine.calls()
    found = [
        calls.index(part)
        for part in ("mkdocs build", " backup ", STOP, f"{START}\n", " check http")
    ]
    assert found == sorted(found)
    # Nothing else in between. The lines have several arguments with line breaks.
    assert "uv " not in calls[calls.index(" backup ") :]
    [*_, entry] = machine.log()
    assert (entry["outcome"], entry["from"], entry["to"]) == ("succeeded", "v0.2.0", "v0.2.1")
    assert entry["to_commit"] == machine.git("rev-parse", "HEAD")
    assert Path(entry["backup"]).read_text() == "original\n"


def test_clone_is_kept_and_can_be_put_back(tmp_path: Path) -> None:
    machine = make_machine(tmp_path)
    before = machine.git("rev-parse", "HEAD")
    machine.publish()
    assert machine.upgrade().returncode == 0
    assert is_moved(machine)
    assert machine.git("rev-parse", "HEAD") != before

    # As the guide says.
    machine.run(f"{STOP}; rm {machine.current}; mv {tmp_path / CLONE} {machine.current}; {START}")

    assert machine.running() == machine.installed()
    assert machine.git("rev-parse", "HEAD") == before
    assert machine.branch() == "main"
    # And it can be moved again.
    assert machine.upgrade().returncode == 0
    assert is_moved(machine)


def test_clone_can_be_moved_without_changing_the_version(tmp_path: Path) -> None:
    """So that not everything changes at once."""
    machine = make_machine(tmp_path)
    before = machine.git("rev-parse", "HEAD")

    result = machine.upgrade()

    assert result.returncode == 0, result.stderr
    assert is_moved(machine)
    assert machine.running() == machine.installed()
    assert machine.git("rev-parse", "HEAD") == before
    assert "is installed already" in machine.upgrade().stdout


@pytest.mark.parametrize("call", BEFORE)
def test_failure_before_the_outage_changes_nothing(machine: Machine, call: str) -> None:
    moved = is_moved(machine)
    machine.fail_at(call)

    result = machine.upgrade("0.2.1")

    assert result.returncode == 1
    assert "Nothing was changed" in result.stderr
    assert "interrupted" not in result.stderr
    assert STOP not in machine.calls()
    assert is_moved(machine) == moved
    assert_runs(machine, "v0.2.0")
    assert machine.log()[-1]["outcome"] == "failed before the change"


@pytest.mark.parametrize(
    ("call", "by"),
    [
        *((call, signal.SIGTERM) for call in [INSTALLING, BACKING_UP, *AFTER]),
        (START, signal.SIGINT),
        (START, signal.SIGHUP),
    ],
)
def test_interruption_leaves_the_old_version_running(
    machine: Machine, call: str, by: signal.Signals
) -> None:
    if "renameat2" in call and is_moved(machine):
        pytest.skip("only a clone is exchanged")
    moved = is_moved(machine)
    machine.kill_at(call, by)

    result = machine.upgrade("0.2.1")

    assert not (machine.directory / "kill").exists(), "the command was run"
    assert result.returncode == 1
    assert "it was interrupted" in result.stderr
    assert is_moved(machine) == moved
    assert not (machine.directory / CLONE).is_symlink()
    assert_runs(machine, "v0.2.0")
    outcome = "went back" if call in AFTER else "failed before the change"
    assert machine.log()[-1]["outcome"] == outcome

    assert machine.upgrade("0.2.1").returncode == 0
    assert_runs(machine, "v0.2.1")


@pytest.mark.parametrize(
    ("call", "reboot"),
    [
        *((call, False) for call in [INSTALLING, BACKING_UP, *AFTER]),
        *((call, True) for call in AFTER),
    ],
)
def test_power_cut_is_dealt_with_the_next_time(machine: Machine, call: str, reboot: bool) -> None:
    if "renameat2" in call and is_moved(machine):
        pytest.skip("only a clone is exchanged")
    machine.kill_at(call, signal.SIGKILL)

    result = machine.upgrade("0.2.1")

    assert result.returncode == -signal.SIGKILL
    # The machine can always start one of the two versions, completely installed.
    assert (machine.current / ".venv" / "bin" / "python").exists()
    if reboot:
        machine.reboot()
        assert machine.running() in ("v0.2.0", "v0.2.1")
    elif call in (INSTALLING, BACKING_UP):
        assert machine.running() == "v0.2.0"

    result = machine.upgrade("0.2.1")
    if result.returncode:
        assert "was interrupted" in result.stderr
        assert_runs(machine, "v0.2.0")
        assert machine.upgrade("0.2.1").returncode == 0

    assert_runs(machine, "v0.2.1")


@pytest.mark.parametrize("behaviour", ["unhealthy", "crashing", "wrong"])
def test_bad_version_is_replaced_by_the_old_one(machine: Machine, behaviour: str) -> None:
    moved = is_moved(machine)
    machine.publish("v0.2.2", behaviour=behaviour)

    result = machine.upgrade("0.2.2")

    assert result.returncode == 1
    assert "v0.2.0 is back" in result.stderr
    assert is_moved(machine) == moved
    assert_runs(machine, "v0.2.0")
    entry = machine.log()[-1]
    assert (entry["outcome"], entry["to"]) == ("went back", "v0.2.2")
    assert entry["reason"]


def test_bad_version_with_a_new_format_is_not_replaced(machine: Machine) -> None:
    machine.publish("v0.3.0", behaviour="wrong", schema="3", format="3")

    result = machine.upgrade("0.3.0")

    assert result.returncode == 1
    assert "EVERYTHING WRITTEN SINCE THEN IS LOST" in result.stderr
    # The old version could not use the data any more.
    assert machine.installed() == "v0.3.0"
    assert machine.log()[-1]["format_changes"] == ["storage: 2 to 3"]
    assert (machine.data / "format").read_text() == "3\n"

    # The commands that it prints work as they are.
    machine.write_file("var/lib/minicloud/content", "written since then")
    [commands] = re.findall(r"^\(\n.*^\)\n", result.stderr, re.M | re.S)
    restored = machine.run(commands)

    assert restored.returncode == 0, restored.stderr
    assert_runs(machine, "v0.2.0")
    [aside] = machine.data.parent.glob("minicloud.before-*")
    assert (aside / "content").read_text() == "written since then\n"


def test_newer_version_can_replace_one_that_failed_with_a_new_format(machine: Machine) -> None:
    machine.publish("v0.3.0", behaviour="unhealthy", schema="3", format="3")
    assert machine.upgrade("0.3.0").returncode == 1
    machine.publish("v0.3.1", behaviour="good")

    result = machine.upgrade("0.3.1")

    assert result.returncode == 0, result.stderr
    assert "there will be no smoke test" in result.stderr
    assert_runs(machine, "v0.3.1")


@pytest.mark.parametrize("call", [STOP, "systemctl daemon-reload", START])
def test_interruption_with_a_new_format(machine: Machine, call: str) -> None:
    """The old version comes back only until the new one has been started."""
    machine.publish("v0.3.0", behaviour="unhealthy", schema="3", format="3")
    machine.kill_at(call, signal.SIGTERM)

    result = machine.upgrade("0.3.0")

    assert result.returncode == 1
    if call != START:
        assert_runs(machine, "v0.2.0")
    else:
        assert machine.installed() == "v0.3.0"
        assert "EVERYTHING WRITTEN SINCE THEN IS LOST" in result.stderr


@pytest.mark.parametrize("reboot", [False, True])
def test_power_cut_with_a_new_format(machine: Machine, reboot: bool) -> None:
    """Nothing says whether the new version was started, so going back could need a backup."""
    machine.publish("v0.3.0", behaviour="unhealthy", schema="3", format="3")
    machine.kill_at("systemctl daemon-reload", signal.SIGKILL)
    machine.upgrade("0.3.0")
    if reboot:
        machine.reboot()

    result = machine.upgrade()

    assert result.returncode == 1
    assert "EVERYTHING WRITTEN SINCE THEN IS LOST" in result.stderr
    [commands] = re.findall(r"^\(\n.*^\)\n", result.stderr, re.M | re.S)
    assert machine.run(commands).returncode == 0
    assert_runs(machine, "v0.2.0")


def test_new_version_that_cannot_use_the_data_is_never_started(machine: Machine) -> None:
    (machine.data / "format").write_text("9\n")

    result = machine.upgrade("0.2.1")

    assert result.returncode == 1
    assert "can't use the current data or settings" in result.stderr
    assert STOP not in machine.calls()


def test_going_back_that_fails_is_tried_again_the_next_time(machine: Machine) -> None:
    """The directory of the units can't be written to, until someone solves that."""
    machine.publish("v0.2.2", behaviour="unhealthy")
    path = machine.directory / "bin" / "sleep"
    script = path.read_text()
    path.write_text(f'{script}\nchmod a-w "$MACHINE/etc/systemd/system/minicloud.service"\n')
    if os.geteuid() == 0:
        pytest.skip("root can write to everything")

    result = machine.upgrade("0.2.2")

    assert result.returncode == 1
    assert "THAT FAILED TOO" in result.stderr
    assert machine.log()[-1]["outcome"] == "going back failed"

    (machine.units / "minicloud.service").chmod(0o644)
    path.write_text(script)
    assert machine.upgrade("0.2.1").returncode == 1

    assert_runs(machine, "v0.2.0")
    assert machine.upgrade("0.2.1").returncode == 0


def test_edited_unit_is_refused_before_the_outage(machine: Machine) -> None:
    (machine.units / "minicloud.service").write_text("edited\n")

    result = machine.upgrade("0.2.1")

    assert result.returncode == 1
    assert "-edited\n+third\n" in result.stderr
    assert "systemctl edit minicloud.service" in result.stderr
    assert STOP not in machine.calls()
    assert unit(machine) == "edited"


def test_unit_from_any_older_version_is_replaced(machine: Machine) -> None:
    """Earlier versions of the script left the optional ones as they were."""
    (machine.units / "minicloud.service").write_text("first\n")

    assert machine.upgrade("0.2.1").returncode == 0

    assert unit(machine) == "third"


def test_optional_units_are_replaced_only_if_they_are_installed(machine: Machine) -> None:
    timer, service = "deploy/minicloud-offsite-backup.timer", "deploy/minicloud-firewall.service"
    machine.publish("v0.2.2", **{timer: "old", service: "old"})
    assert machine.upgrade("0.2.2").returncode == 0
    installed = machine.units / "minicloud-offsite-backup.timer"
    installed.write_text("old\n")
    machine.publish("v0.2.3", **{timer: "new", service: "new"})

    assert machine.upgrade("0.2.3").returncode == 0

    assert installed.read_text() == "new\n"
    assert not (machine.units / "minicloud-firewall.service").exists()
    assert "systemctl try-restart minicloud-offsite-backup.timer" in machine.calls()


def test_firewall_rules_are_shown_and_not_replaced(machine: Machine) -> None:
    machine.publish("v0.2.2", **{"deploy/minicloud-firewall.nft": "new rules"})
    machine.write_file("etc/minicloud-firewall.nft", "own rules")

    result = machine.upgrade("0.2.2")

    assert result.returncode == 0, result.stderr
    assert "-own rules\n+new rules\n" in result.stderr
    assert (machine.directory / "etc/minicloud-firewall.nft").read_text() == "own rules\n"


def test_images_are_built_before_the_outage_if_there_are_containers(machine: Machine) -> None:
    machine.write_file("etc/subuid", "minicloud:1000000:65536")

    assert machine.upgrade("0.2.1").returncode == 0

    calls = machine.calls()
    assert calls.index("minicloud build-runtime") < calls.index(STOP)
    assert re.search(r"check_server.py note \S+ --functions", calls)


def test_three_versions_and_backups_are_kept(machine: Machine) -> None:
    own = machine.directory / "var" / "backups" / "minicloud" / "2020-01-01-000000.tar"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.touch()
    for number in range(2, 7):
        machine.publish(f"v0.2.{number}")
        assert machine.upgrade(f"0.2.{number}").returncode == 0

    kept = {path.parent.name for path in machine.releases.glob("*/.prepared")}
    assert kept == {"v0.2.4", "v0.2.5", "v0.2.6"}
    assert own.exists(), "the script didn't make it"
    made = [path.name for path in own.parent.glob("*-before-*.tar")]
    assert sorted(name.partition("-before-")[2] for name in made) == [
        "v0.2.4.tar",
        "v0.2.5.tar",
        "v0.2.6.tar",
    ]
