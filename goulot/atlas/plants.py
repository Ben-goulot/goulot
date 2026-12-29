"""Which sites are one plant, and which of them a total counts. The probable duplicates are chained: A with B and B with
C make one group, even when A and C are no pair. Of a group a total counts one site, and every other one that its
registry numbers tell apart from those already kept: a doubt is counted once, two numbered plants are two."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from sqlite3 import Connection

OWN_NUMBERS = ("cdr", "tri")  # these registries give each plant one number of its own; several `frs` exist for a place


def told_apart(a: Mapping[str, str], b: Mapping[str, str]) -> bool:
    """Whether the registry numbers of two sites say that they are two plants."""
    return any(a.get(registry) and b.get(registry) and a[registry] != b[registry] for registry in OWN_NUMBERS)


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


def counted_sites(conn: Connection, sites: Iterable[int], heads: Mapping[int, int]) -> list[int]:
    """Of these sites, each with a value, those a total counts, by number. `heads` is `plant_heads` of the probable
    duplicates. In a group, the most reliable source comes first, then the lowest number."""
    trust = dict(conn.execute("SELECT l.site_id, MAX(s.reliability) FROM atlas_site_sources l "
                              "JOIN atlas_sources s ON s.id = l.source_id GROUP BY l.site_id").fetchall())
    numbers = {row[0]: json.loads(row[1]) for row in conn.execute("SELECT id, registry_ids_json FROM atlas_sites")}
    kept: dict[int, list[int]] = {}  # group -> its sites already counted
    for site in sorted(sites, key=lambda n: (-trust.get(n, 0), n)):
        group = kept.setdefault(heads.get(site, site), [])
        if all(told_apart(numbers[site], numbers[other]) for other in group):
            group.append(site)
    return sorted(site for group in kept.values() for site in group)
