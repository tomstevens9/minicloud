"""A short version of `make crash`, and proof that it would notice something.

See the package `crashing` for how it works. The seeds are fixed, so that a failure is a change in
the server and not bad luck. To look for new problems, run `make crash`.
"""

import json
from pathlib import Path

import pytest
from crashing.cases import Cycle, Kill, Result, from_plain, run_case, to_plain
from crashing.choices import Choices, content
from crashing.observe import check_files
from crashing.server import Order, Problem

BUCKET = {"do": "create_bucket", "bucket": "plain"}
PUT = {"do": "put_object", "bucket": "plain", "key": "a", "size": 9000, "new": False}


def put(token: str) -> dict[str, object]:
    return {**PUT, "token": token}


def test_random_operations(tmp_path: Path) -> None:
    result = run_case("tests/1", tmp_path)

    assert result.problem is None, describe(result)
    assert result.kills.total() >= 3


def test_overwriting_an_object_happens_completely_or_not_at_all(tmp_path: Path) -> None:
    points = [
        "storage/files.py:write write halfway",
        "storage/files.py:_flush_directory fsync before",
        "storage/store.py:_record_object commit before",
        "storage/store.py:_record_object commit after",
        "storage/files.py:_remove_file unlink before",
    ]
    plan = [Cycle([BUCKET, put("first")], Kill(2, Order(1)))]
    plan += [Cycle([put(point)], Kill(0, Order(1, point=point))) for point in points]

    result = run_case("fixed", tmp_path, plan)

    assert result.problem is None, describe(result)
    # If one is missing, the code has moved, and the point has another name now.
    assert {point for _, _, point in result.kills} >= set(points)


def test_deleting_several_objects_happens_completely_or_not_at_all(tmp_path: Path) -> None:
    puts = [{**put(key), "key": key} for key in ("a", "d")]
    delete = {"do": "delete_objects", "bucket": "plain", "keys": ["a", "d"]}
    # There is no second commit, unless each object gets one of its own.
    kill = Kill(3, Order(2, point="storage/store.py:delete_objects commit before"))

    result = run_case("deletions", tmp_path, [Cycle([BUCKET, *puts, delete], kill)])

    assert result.problem is None, describe(result)


def test_wrong_data_and_files_are_noticed(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    assert run_case("fixed", tmp_path, [Cycle([BUCKET, put("first")])]).problem is None
    check_files(data_dir, patience=0)

    # It expects a new server to have nothing.
    surprised = run_case("fixed", tmp_path, [Cycle()])
    assert "('object', 'plain', 'a') should not be there" in (surprised.problem or "")

    [file] = (data_dir / "storage" / "objects").iterdir()
    file.rename(file.with_name("other"))
    with pytest.raises(Problem, match=f"{file.name} is missing.*other is left over"):
        check_files(data_dir, patience=0)


def test_plans_and_choices_can_be_repeated() -> None:
    plan = [Cycle([put("first")], Kill(0, Order(1, "SIGTERM", "point", 0.1)), Order(3))]
    choices = Choices("seed")

    assert from_plain(json.loads(json.dumps(to_plain(plan)))) == plan
    assert [choices.number(1, 100) for _ in range(5)] == [21, 88, 64, 36, 37]
    assert content("token", 4).hex() == "669b15b0"


def describe(result: Result) -> str:
    return f"{result.problem}\n{result.log}\n{json.dumps(to_plain(result.cycles), indent=1)}"
