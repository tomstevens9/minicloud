"""Leaves out what a case doesn't need to fail."""

import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace

from crashing.cases import Cycle

_SECONDS = 60


def shorten(
    cycles: Sequence[Cycle], run: Callable[[Sequence[Cycle]], str | None]
) -> tuple[list[Cycle], str | None]:
    """The shortest plan found that still fails, and its problem, or the same plan if none does.

    `run` returns the problem. Any will do, because the same mistake can show in several ways.
    """
    best, best_problem = list(cycles), None
    deadline = time.monotonic() + _SECONDS
    progress = True
    while progress:
        progress = False
        for shorter in _shorter(best):
            if time.monotonic() > deadline:
                return best, best_problem
            if problem := run(shorter):
                best, best_problem, progress = shorter, problem, True
                break
    return best, best_problem


def _shorter(cycles: list[Cycle]) -> Iterator[list[Cycle]]:
    """Plans with one thing less, starting with the largest."""
    for number in reversed(range(len(cycles))):
        if len(cycles) > 1:
            yield cycles[:number] + cycles[number + 1 :]
    for number, cycle in enumerate(cycles):
        changed: list[Cycle] = []
        if cycle.start:
            changed.append(replace(cycle, start=None))
        size = len(cycle.operations) // 2
        while size:
            for first in range(0, len(cycle.operations), size):
                changed += _without(cycle, first, first + size)
            size //= 2
        for each in changed:
            yield [*cycles[:number], each, *cycles[number + 1 :]]


def _without(cycle: Cycle, first: int, last: int) -> Iterator[Cycle]:
    """Without some of its operations, unless the server is stopped at one of them."""
    operations = [*cycle.operations[:first], *cycle.operations[last:]]
    kill = cycle.kill
    if kill and kill.before >= last:
        kill = replace(kill, before=kill.before - (last - first))
    elif kill and kill.before >= first:
        return
    yield replace(cycle, operations=operations, kill=kill)
