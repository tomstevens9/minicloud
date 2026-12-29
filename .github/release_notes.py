"""Prints what CHANGELOG.md says about a version, for its release on GitHub.

python3 .github/release_notes.py v0.2.0

Fails unless that is the version in pyproject.toml, and the changelog has it with a date.
"""

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]
FILES = "https://github.com/tomstevens9/minicloud/blob"


def main() -> None:
    [tag] = sys.argv[1:]
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    if tag != f"v{version}":
        sys.exit(f"The tag is {tag}, but the version in pyproject.toml is {version}")
    found = re.search(
        rf"^## {re.escape(version)} \(\d{{4}}-\d\d-\d\d\)\n(.*?)(?=^## |\Z)",
        (ROOT / "CHANGELOG.md").read_text(),
        re.MULTILINE | re.DOTALL,
    )
    if not found or not found[1].strip():
        sys.exit(f"CHANGELOG.md has no entry that starts with '## {version} (YYYY-MM-DD)'")
    # Links to files in the repository don't work on the page of a release.
    print(re.sub(r"\]\((?!https?:)", f"]({FILES}/{tag}/", found[1].strip()))


if __name__ == "__main__":
    main()
