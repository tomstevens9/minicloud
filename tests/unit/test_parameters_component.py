"""What the parameters component promises about its files."""

from contextlib import closing
from pathlib import Path

from minicloud.parameters import Parameters, snapshot


def test_old_values_are_not_in_a_backup(tmp_path: Path) -> None:
    """SQLite otherwise leaves them in parts of the file that it no longer uses.

    Whether it does by default depends on how Python was built.
    """
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with closing(Parameters(tmp_path / "parameters", "home-1")) as parameters:
        parameters.put("/kept", "kept-value", secret=True)
        parameters.put("/deleted", "deleted-value" * 20, secret=True)
        parameters.put("/replaced", "replaced-value" * 20, secret=True)
        parameters.delete("/deleted")
        parameters.put("/replaced", "new-value", secret=None, overwrite=True)

        with snapshot(tmp_path / "parameters", scratch) as files:
            contents = b"".join(path.read_bytes() for path, _ in files.values())

    assert b"kept-value" in contents and b"new-value" in contents
    assert b"deleted-value" not in contents
    assert b"replaced-value" not in contents
