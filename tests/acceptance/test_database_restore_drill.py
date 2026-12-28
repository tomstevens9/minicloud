"""What the restore drill checks of a real database, in the copy that a backup has of it.

The rest of the drill is tested in test_restore_drill.py.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from conftest import Installation

pytestmark = [pytest.mark.timeout(240), pytest.mark.usefixtures("function_runtime")]


def minicloud(command: str, *arguments: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "minicloud", command, "--data-dir", *arguments],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_copies_of_databases_pass(installation: Installation, tmp_path: Path) -> None:
    """PostgreSQL makes the copy of one that is running, and the backup command any other."""
    with installation.run() as server:
        server.create_database().query("CREATE TABLE kept AS SELECT 1 AS value")
        running = minicloud("backup", installation.data_dir, tmp_path / "running")
        assert running.returncode == 0, running.stderr
    stopped = minicloud("backup", installation.data_dir, tmp_path / "stopped")
    assert stopped.returncode == 0, stopped.stderr

    for name in "running", "stopped":
        copy = tmp_path / f"{name}-copy"
        restored = minicloud("restore", copy, tmp_path / name)
        assert restored.returncode == 0, restored.stderr
        result = minicloud("verify", copy)
        assert result.returncode == 0, result.stderr
        assert "1 archives of databases" in result.stdout
