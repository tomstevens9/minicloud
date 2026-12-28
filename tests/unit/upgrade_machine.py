"""A machine that deploy/upgrade.sh can change, in a temporary directory.

git, the files and the links are real. The commands that need root, systemd, the internet or a
server are replaced by small scripts, which add what they were asked to do to the file "calls". A
release behaves as the files in it say:

    uv.lock         "broken" if its dependencies can't be installed
    format          the format of the data, as a number that the server upgrades to when it starts
    behaviour       "unhealthy", "crashing" or "wrong", for one that fails only the smoke test
"""

import json
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parents[2]
SCRIPTS = [ROOT / "deploy" / name for name in ("upgrade.sh", "switch-release.sh")]

# Every one starts with this. A test can have one of them fail, or end the upgrade as Ctrl+C or a
# power cut would.
_START = r"""#!/bin/bash
call="${0##*/} $*"
echo "$call" >> "$MACHINE/calls"
if [ -e "$MACHINE/kill" ]; then
  { read -r signal; read -r pattern; } < "$MACHINE/kill"
  # shellcheck disable=SC2053
  if [[ $call == $pattern ]]; then
    rm "$MACHINE/kill"
    kill -"$signal" "$(cat "$MACHINE/pid")"
    if [ "$signal" = KILL ]; then exit 1; fi
  fi
fi
if [ -e "$MACHINE/fail" ]; then
  # shellcheck disable=SC2053
  if [[ $call == $(cat "$MACHINE/fail") ]]; then exit 1; fi
fi
lib=$MACHINE/var/lib/minicloud
"""

_COMMANDS = {
    "id": "echo 0",
    "sleep": "",
    # How often to ask whether the server is healthy.
    "seq": "echo 1 2 3",
    "sync": "",
    "install": 'mkdir -p "${@: -1}"',
    "runuser": 'shift 3; exec "$@"',
    "mountpoint": "exit 1",
    "podman": "echo podman version 5.4.2",
    "systemctl": r"""
case $1 in
  --version) echo "systemd 257 (257.9-1)" ;;
  stop) rm -f "$MACHINE/running" ;;
  start)
    unit=$MACHINE/run/systemd/system/$2
    if [ -e "$unit" ]; then
      # One of the script's own, with the settings of the server.
      value() { sed -n "s/^$1=[a-z]*:\?//p" "$unit"; }
      # shellcheck disable=SC2046
      eval "exec $(sed -n 's/^ExecStart=//p' "$unit")" \
        < "$(value StandardInput)" > "$(value StandardOutput)" 2> "$(value StandardError)"
    fi
    version=$(realpath "$MACHINE/opt/minicloud")
    echo "$version" > "$MACHINE/running"
    echo $RANDOM$RANDOM > "$MACHINE/process"
    # Like the real server, it upgrades the data, or refuses what is newer.
    new=$(cat "$version/format")
    if ((new > $(cat "$lib/format"))); then echo "$new" > "$lib/format"; fi
    ;;
  show)
    case $* in
      *ExecStart*) echo "{ path=$MACHINE/opt/minicloud/.venv/bin/python ; argv[]=... }" ;;
      *MainPID*)
        if grep -q crashing "$(cat "$MACHINE/running")/behaviour"; then
          echo $RANDOM$RANDOM > "$MACHINE/process"
        fi
        cat "$MACHINE/process"
        ;;
    esac
    ;;
esac
""",
    # The real one refuses addresses such as http://::1:9001/health.
    "curl": r"""
url=${*: -1}
if [[ $url == https://api.github.com/* ]]; then grep -qx "${url##*/}" "$MACHINE/published"; exit; fi
[[ $url =~ ^http://(\[[0-9a-f:]+\]|[^:/]+):[0-9]+/health$ ]] || exit 3
version=$(cat "$MACHINE/running" 2> /dev/null) || exit 7
format=$(cat "$version/format")
if grep -q unhealthy "$version/behaviour" || ((format < $(cat "$lib/format"))); then
  echo unavailable
else
  echo ok
fi
""",
    "uv": r"""
[ "$2" = --directory ] || exit 2
cd "$3" || exit 2
if [ "$1" = run ]; then mkdir -p site; exit; fi
if [ -z "${UV_PROJECT_ENVIRONMENT:-}" ] && grep -q broken uv.lock; then exit 1; fi
environment=${UV_PROJECT_ENVIRONMENT:-.venv}
mkdir -p "$environment/bin"
cp "$MACHINE/bin/python" "$environment/bin/python"
""",
    # In place of the interpreter of a version, or of the smoke test's.
    "python": r"""
own=$(realpath "${0%/.venv/*}")
case $* in
  -I*) exec python3 "$@" ;;
  *" backup "*) cp "$lib/content" "${@: -1}" ;;
  *" restore "*) cp "$own/format" "$lib.restored/format"; cp "${@: -1}" "$lib.restored/content" ;;
  *" check-upgrade "*)
    was=$(cat "$lib/format") now=$(cat "$own/format")
    if ((now < was)); then echo "it is newer" >&2; exit 1; fi
    if ((now > was)); then echo "storage: $was to $now"; fi
    ;;
  *check_server.py\ note*) echo '{"objects": true}' ;;
  *check_server.py\ check*)
    grep -q objects && ! grep -q wrong "$(cat "$MACHINE/running")/behaviour"
    ;;
esac
""",
}


@dataclass(frozen=True)
class Machine:
    directory: Path

    @property
    def current(self) -> Path:
        return self.directory / "opt" / "minicloud"

    @property
    def releases(self) -> Path:
        return self.directory / "opt" / "minicloud-releases"

    @property
    def units(self) -> Path:
        return self.directory / "etc" / "systemd" / "system"

    @property
    def data(self) -> Path:
        return self.directory / "var" / "lib" / "minicloud"

    def git(self, *arguments: str, repository: str = "opt/minicloud") -> str:
        settings = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
        command = [_find("git"), "-C", str(self.directory / repository), *settings, *arguments]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()

    def publish(self, tag: str | None = None, **files: str) -> None:
        """Commit to the branch main, where the machine gets new versions from."""
        names = {
            "schema": "src/minicloud/storage/schema.py",
            "lock": "uv.lock",
            "unit": "deploy/minicloud.service",
        }
        for name, text in files.items():
            self.write_file(f"origin/{names.get(name, name)}", text)
        self.git("add", "--all", repository="origin")
        self.git("commit", "--quiet", "--allow-empty", "--message=change", repository="origin")
        if tag:
            self.git("tag", tag, repository="origin")

    def write_file(self, name: str, text: str) -> None:
        path = self.directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{text}\n")

    def clone(self, *options: str) -> None:
        """Install as the guide says, and start the server."""
        shutil.rmtree(self.current, ignore_errors=True)
        self.git("clone", "--quiet", *options, "origin", "opt/minicloud", repository=".")
        self.install_clone()

    def install_clone(self) -> None:
        """Do what the guide says after changing the files in a clone."""
        python = self.current / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.directory / "bin" / "python", python)
        shutil.copy(self.current / "deploy" / "minicloud.service", self.units)
        shutil.copy(self.current / "format", self.data)
        self.run("systemctl start minicloud")
        (self.directory / "calls").write_text("")

    def run(self, script: str) -> subprocess.CompletedProcess[str]:
        path = f"{self.directory / 'bin'}:{os.environ['PATH']}"
        return subprocess.run(
            [_find("bash"), "-c", script],
            env=os.environ | {"PATH": path, "MACHINE": str(self.directory)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    def upgrade(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """The file "pid" has the number of the process, which stays the same until the end."""
        script = f"{self.current}/deploy/upgrade.sh"
        return self.run(f'echo $$ > "$MACHINE/pid"; exec bash {script} {" ".join(arguments)}')

    def kill_at(self, call: str, by: signal.Signals) -> None:
        """End the next upgrade as soon as it runs a command that matches the pattern."""
        self.write_file("kill", f"{by.name.removeprefix('SIG')}\n{call}")

    def fail_at(self, call: str) -> None:
        """From now on, commands that match the pattern do nothing and fail."""
        self.write_file("fail", call)

    def reboot(self) -> None:
        self.run("systemctl stop minicloud; systemctl start minicloud")

    def calls(self) -> str:
        return (self.directory / "calls").read_text()

    def installed(self) -> str:
        return self.git("describe", "--tags", "--always")

    def running(self) -> str | None:
        """The version that the server is, or nothing if it is stopped or not healthy."""
        health = self.run("curl http://127.0.0.1:9001/health").stdout.strip()
        if health != "ok":
            return None
        path = (self.directory / "running").read_text().strip()
        return self.git("describe", "--tags", "--always", repository=path)

    def branch(self) -> str:
        """The one that is followed, if it isn't a release."""
        if self.current.is_symlink():
            return (self.current / ".prepared").read_text().strip()
        return self.git("branch", "--show-current")

    def log(self) -> list[dict[str, Any]]:
        path = self.directory / "var" / "log" / "minicloud-deployments.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]


def make_machine(directory: Path) -> Machine:
    """It has a clone that follows main, which is one commit past the newest of three releases.

    Only 0.2.0 changed the format of the data.
    """
    machine = Machine(directory)
    for name in ("origin/deploy", "etc/systemd/system", "run", "var/log", "var/lib/minicloud"):
        (directory / name).mkdir(parents=True)
    machine.write_file("etc/minicloud/minicloud.env", "")
    machine.write_file("var/lib/minicloud/content", "original")
    for name, script in _COMMANDS.items():
        machine.write_file(f"bin/{name}", _START + script)
        (directory / "bin" / name).chmod(0o755)
    for path in SCRIPTS:
        # Every absolute path in them that a test must not touch.
        text, count = re.subn(r"(?<![\w.}])/(opt|etc|var|run)/", r"$MACHINE/\1/", path.read_text())
        assert count > 1
        machine.write_file(f"origin/deploy/{path.name}", text)
    machine.write_file("origin/tests/smoke/check_server.py", "")
    machine.write_file("origin/src/minicloud/__main__.py", "check-upgrade")
    machine.git("init", "--quiet", "--initial-branch=main", repository="origin")
    machine.publish("v0.1.0", schema="1", format="1", lock="1", behaviour="good", unit="first")
    machine.publish("v0.1.1", lock="2")
    machine.publish("v0.2.0", schema="2", format="2", unit="second")
    machine.publish()
    machine.clone()
    return machine


def _find(program: str) -> str:
    path = shutil.which(program)
    assert path
    return path
