"""What the workflow that publishes a release takes from the changelog."""

import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
CHANGELOG = """# Changelog

## Unreleased

Not yet.

## 0.2.0 (2027-01-31)

See [Upgrading](docs/operations.md#upgrading) and [AWS](https://aws.amazon.com/).

### Fixed

- A mistake

## 0.1.0 (2026-12-31)

The first.
"""


def notes(directory: Path, tag: str, version: str) -> subprocess.CompletedProcess[str]:
    (directory / ".github").mkdir()
    script = shutil.copy(ROOT / ".github" / "release_notes.py", directory / ".github")
    (directory / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
    (directory / "CHANGELOG.md").write_text(CHANGELOG)
    return subprocess.run(
        [sys.executable, script, tag], check=False, capture_output=True, text=True
    )


def test_notes_are_the_entry_of_the_version(tmp_path: Path) -> None:
    result = notes(tmp_path, "v0.2.0", "0.2.0")

    assert result.returncode == 0, result.stderr
    files = "https://github.com/tomstevens9/minicloud/blob/v0.2.0"
    assert result.stdout == (
        f"See [Upgrading]({files}/docs/operations.md#upgrading) and [AWS](https://aws.amazon.com/)."
        "\n\n### Fixed\n\n- A mistake\n"
    )


@pytest.mark.parametrize(
    ("tag", "version", "problem"),
    [
        ("v0.2.0", "0.1.0", "the version in pyproject.toml is 0.1.0"),
        ("0.2.0", "0.2.0", "The tag is 0.2.0"),
        ("v0.3.0", "0.3.0", "CHANGELOG.md has no entry"),
    ],
)
def test_mistakes_stop_the_release(tmp_path: Path, tag: str, version: str, problem: str) -> None:
    result = notes(tmp_path, tag, version)

    assert result.returncode == 1
    assert problem in result.stderr
    assert result.stdout == ""


def test_newest_release_in_the_changelog_is_the_version() -> None:
    """There is none until the first release."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    released = re.findall(r"^## (\d\S*)", (ROOT / "CHANGELOG.md").read_text(), re.M)

    assert released[:1] in ([], [project["version"]])
