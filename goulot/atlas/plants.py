"""Which sites are one plant: the probable duplicates, chained. A with B and B with C make one plant, even when A and C
are no pair; every total counts it once."""

from __future__ import annotations

from collections.abc import Iterable


def plant_heads(pairs: Iterable[tuple[int, int]]) -> dict[int, int]:
    """site -> the number standing for its plant; a site without a pair is left out."""
    head: dict[int, int] = {}

    def find(number: int) -> int:
        while head.setdefault(number, number) != number:
            number = head[number]
        return number

    for one, other in pairs:
        head[find(one)] = find(other)
    return {number: find(number) for number in list(head)}
