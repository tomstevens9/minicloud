"""Commands in the operations guide, when something goes wrong.

The acceptance tests run them on a real machine. These use stand-ins for the commands that need
root, and an ordinary shell that carries on after an error, as when someone pastes the commands.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

GUIDE = Path(__file__).parents[2] / "docs" / "operations.md"

STAND_INS = """
systemctl() { echo "systemctl $*"; }
runuser() { shift 3; "$@"; }
install() { mkdir -p "${@: -1}"; }
"""


@pytest.mark.parametrize("backup", ["damaged", "missing"])
def test_failed_restore_leaves_the_service_and_its_data_alone(tmp_path: Path, backup: str) -> None:
    data, backups = tmp_path / "lib" / "minicloud", tmp_path / "backups"
    data.mkdir(parents=True)
    backups.mkdir()
    (data / "file").write_text("precious")
    if backup == "damaged":
        (backups / "1.tar").write_text("not a backup")
    section = GUIDE.read_text().split("\n## Restoring\n")[1].split("\n## ")[0]
    commands = "".join(re.findall(r"^```bash\n(.*?)^```", section, re.M | re.S))
    for path, replacement in {
        "/var/lib": str(tmp_path / "lib"),
        "/var/backups/minicloud": str(backups),
        "/opt/minicloud/.venv/bin/python": sys.executable,
    }.items():
        assert path in commands
        commands = commands.replace(path, replacement)
    bash = shutil.which("bash")
    assert bash

    result = subprocess.run(
        [bash],
        check=False,
        input=STAND_INS + commands,
        env=os.environ,
        capture_output=True,
        text=True,
    )

    assert "systemctl" not in result.stdout
    assert (data / "file").read_text() == "precious"
