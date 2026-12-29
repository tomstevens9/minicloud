"""Looks for problems for some time: `make crash`, or `make crash SECONDS=600`.

For every case that fails, this prints its seed, and a plan with as few steps as it could find in a
minute. Repeat them with `make crash OPTIONS="--seed SEED"` or `make crash OPTIONS="--plan FILE"`.
"""

import argparse
import json
import secrets
import signal
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from crashing.cases import Cycle, Result, from_plain, run_case, to_plain
from crashing.shorten import shorten


def main() -> None:
    parser = argparse.ArgumentParser(prog="crashing", description=__doc__)
    parser.add_argument("--seconds", type=float, default=60, help="start no more cases after this")
    parser.add_argument("--cases", type=int, help="how many to run, whatever time they take")
    parser.add_argument("--seed", help="the first case's seed is this and /0, unless it has a /")
    parser.add_argument("--plan", type=Path, help="repeat what is in this file")
    parser.add_argument("--directory", type=Path, help="where to keep the plans that failed")
    parser.add_argument("--first", action="store_true", help="stop when a case has failed")
    options = parser.parse_args()
    # So that directories are removed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("stopped"))
    plan = from_plain(json.loads(options.plan.read_text())) if options.plan else None
    seed = options.seed or secrets.token_hex(4)
    print(f"seed: {seed}", flush=True)

    kills: Counter[tuple[str, str, str]] = Counter()
    failed = count = 0
    started = time.monotonic()
    while count < (options.cases or (1 if plan else sys.maxsize)):
        if not options.cases and time.monotonic() - started > options.seconds:
            break
        result = _run(seed if "/" in seed else f"{seed}/{count}", plan)
        count += 1
        kills += result.kills
        if result.problem:
            failed += 1
            _report(result, options.directory or Path(tempfile.gettempdir()), short=plan is None)
        if "/" in seed or (failed and options.first):
            break

    print("\nWhere processes were stopped, how often:")
    for (how, doing, point), times in sorted(kills.items(), key=lambda entry: -entry[1]):
        print(f"{times:6} {how:8} {doing:20} {point}")
    print(
        f"\n{count} cases in {time.monotonic() - started:.0f} seconds, {kills.total()} stops at "
        f"{len({point for _, _, point in kills})} points, {failed} cases failed"
    )
    sys.exit(1 if failed else 0)


def _run(seed: str, plan: Sequence[Cycle] | None = None) -> Result:
    with tempfile.TemporaryDirectory(prefix="minicloud-crash-") as directory:
        return run_case(seed, Path(directory), plan)


def _report(result: Result, directory: Path, *, short: bool) -> None:
    print(f"\nFAILED: seed {result.seed}: {result.problem}\nThe end of the log:\n{result.log}")
    cycles = result.cycles
    if short:
        cycles, problem = shorten(cycles, lambda shorter: _run(result.seed, shorter).problem)
        if problem:
            print(f"With fewer steps: {problem}")
    path = directory / f"crash-{result.seed.replace('/', '-')}.json"
    path.write_text(json.dumps(to_plain(cycles), indent=1))
    print(f"The plan, which is also in {path}:")
    for number, cycle in enumerate(cycles):
        print(f"  start {number}: stopped at {cycle.start}, Podman {cycle.podman}")
        for position, operation in enumerate(cycle.operations):
            if cycle.kill and cycle.kill.before == position:
                print(f"    from here, stop at {cycle.kill}")
            print(f"    {json.dumps(operation)}")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
