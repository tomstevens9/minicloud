"""Checks a copy of a data directory that was just restored, without starting a server on it.

Restoring already compares every file with the checksum that it had when the backup was made. That
says nothing about whether the file was right by then, or was in the backup at all. So this compares
what the databases mention with the files that are there, and with the checksums from when a client
stored them. Each component says how to check its own part.
"""

import errno
import hashlib
import sqlite3
import tarfile
import zlib
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from minicloud.database import Database

type Check = Callable[[Path, "Findings"], None]
"""Given a component's directory, says what is wrong with it.

It may raise OSError or sqlite3.Error if it can't go on."""

_CHUNK = 1024 * 1024


@dataclass
class Findings:
    checked: Counter[str] = field(default_factory=Counter)
    """How many of each kind of thing have been looked at."""
    problems: list[str] = field(default_factory=list)


class FileDigest:
    """The size and checksums of what is in a file."""

    def __init__(self, path: Path) -> None:
        self.size = 0
        self.md5 = hashlib.md5(usedforsecurity=False)
        self.sha256 = hashlib.sha256()
        self.crc32 = 0
        with path.open("rb") as file:
            while data := file.read(_CHUNK):
                self.size += len(data)
                self.md5.update(data)
                self.sha256.update(data)
                self.crc32 = zlib.crc32(data, self.crc32)


def verify(data_dir: Path, components: Mapping[str, Check]) -> Findings:
    """Check every component, also after one of them turns out to be damaged."""
    findings = Findings()
    for component, check in components.items():
        found = Findings(findings.checked)
        try:
            check(data_dir / component, found)
        except (OSError, sqlite3.Error) as error:
            found.problems.append(str(error))
        findings.problems += [f"{component}: {problem}" for problem in found.problems]
    return findings


@contextmanager
def checked_database(
    path: Path, steps: Sequence[str], findings: Findings
) -> Iterator[sqlite3.Connection]:
    """Check a component's own database, and then read it."""
    if not path.exists():
        # It would be created.
        raise FileNotFoundError(errno.ENOENT, "there is no database", str(path))
    # This upgrades it, as a server would.
    with closing(Database(path, steps)) as database, database.transaction() as rows:
        for (result,) in rows.execute("PRAGMA integrity_check"):
            if result != "ok":
                findings.problems.append(f"the database is damaged: {result}")
        for table, *_ in rows.execute("PRAGMA foreign_key_check"):
            findings.problems.append(f"a row of {table} refers to something that is missing")
        findings.checked["metadata databases"] += 1
        yield rows


def check_archive(path: Path, name: str, findings: Findings, needed: Collection[str] = ()) -> None:
    """Check that a tar file can be read to its end, and has certain files."""
    missing = set(needed)
    try:
        with tarfile.open(path, "r:") as tar:
            for member in tar:
                missing.discard(member.name.removeprefix("./"))
    except FileNotFoundError:
        findings.problems.append(f"{name} has no file in the backup")
        return
    except tarfile.TarError as error:
        findings.problems.append(f"the archive of {name} is damaged: {error}")
        return
    findings.problems += [f"{name} has no {file}" for file in sorted(missing)]
