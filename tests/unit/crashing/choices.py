"""Random choices that are the same for the same seed, on every machine and version of Python.

The `random` module makes no such promise for most of its methods.
"""

import hashlib
from collections.abc import Mapping, Sequence


class Choices:
    def __init__(self, seed: str) -> None:
        self._seed = seed
        self._made = 0

    def number(self, first: int, last: int) -> int:
        """From first to last, which can both come up."""
        self._made += 1
        digest = hashlib.sha256(f"{self._seed}/{self._made}".encode()).digest()
        return first + int.from_bytes(digest) % (last - first + 1)

    def chance(self, percent: int) -> bool:
        return self.number(1, 100) <= percent

    def one_of[T](self, options: Sequence[T]) -> T:
        return options[self.number(0, len(options) - 1)]

    def weighted[T](self, options: Mapping[T, int]) -> T:
        """One of the keys, whose values say how likely each is."""
        wanted = self.number(1, sum(options.values()))
        for option, weight in options.items():
            wanted -= weight
            if wanted <= 0:
                return option
        raise AssertionError("the weights changed")

    def some_of[T](self, options: Sequence[T], most: int) -> list[T]:
        """At least one, in random order."""
        left = list(options)
        count = self.number(1, min(most, len(left)))
        return [left.pop(self.number(0, len(left) - 1)) for _ in range(count)]


def content(token: str, size: int) -> bytes:
    """Bytes that no other token gives, unless there are very few of them."""
    return hashlib.shake_256(token.encode()).digest(size)
