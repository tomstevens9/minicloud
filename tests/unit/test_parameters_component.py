"""What the parameters component promises about its files."""

import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

from minicloud.parameters import Parameters, snapshot


def assert_only_new_values(files: Iterable[Path]) -> None:
    contents = b"".join(path.read_bytes() for path in files)
    assert b"kept-value" in contents and b"new-value" in contents
    assert b"deleted-value" not in contents
    assert b"replaced-value" not in contents


def test_old_values_are_not_on_the_disk(tmp_path: Path) -> None:
    """SQLite otherwise leaves them in its log, and in parts of the file that it no longer uses.

    Whether it does the latter by default depends on how Python was built.
    """
    data, scratch = tmp_path / "data", tmp_path / "scratch"
    scratch.mkdir()
    with closing(Parameters(data, "home-1")) as parameters:
        parameters.put("/kept", "kept-value", secret=True)
        parameters.put("/deleted", "deleted-value" * 20, secret=True)
        parameters.put("/replaced", "replaced-value" * 20, secret=True)
        parameters.delete("/deleted")
        parameters.put("/replaced", "new-value", secret=None, overwrite=True)

        assert_only_new_values(data.iterdir())
        with snapshot(data, scratch) as files:
            assert_only_new_values(path for path, _ in files.values())


def test_changing_while_something_else_reads(tmp_path: Path) -> None:
    """A backup can be reading the log, which then can't be emptied until the next change."""
    with closing(Parameters(tmp_path, "home-1")) as parameters:
        parameters.put("/key", "old-value", secret=True)
        with closing(sqlite3.connect(tmp_path / "metadata.sqlite3", isolation_level=None)) as other:
            other.execute("BEGIN")
            other.execute("SELECT * FROM parameters").fetchall()
            parameters.put("/key", "newer-value", secret=None, overwrite=True)
            other.execute("ROLLBACK")
        assert parameters.get("/key").value == "newer-value"

        parameters.put("/key", "newest-value", secret=None, overwrite=True)
        contents = b"".join(path.read_bytes() for path in tmp_path.iterdir())
    assert b"newest-value" in contents
    assert b"old-value" not in contents and b"newer-value" not in contents
