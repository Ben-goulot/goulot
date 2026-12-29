"""How much of the world's capacity the map holds, and how concentrated each product is. A share is never invented: a
missing world total, a unit without conversion or another basis gives « unknown » (None), never 100 % nor a silent
0 %, and one plant never counts twice."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from dataclasses import dataclass, replace
from sqlite3 import Connection, Row
from typing import Any

from goulot.atlas.plants import plant_heads
from goulot.atlas.units import converted, site_amount
from goulot.atlas.zones import zone_of
from goulot.compliance.concentration import hhi

MAX_YEAR_GAP = 2  # a world total or a published share further from the year asked says nothing about it
PUBLISHED_FLOOR_PCT = 70  # below it, the published shares do not describe the concentration
BASES = ("capacity", "production")  # in the order of preference
REFINERIES = "crude_oil"  # a product of « refining » shares is read from the refineries' intake


@dataclass(frozen=True)
class Share:
    product_key: str
    year: int | None
    basis: str
    placed: float
    world: float | None
    placed_pct: float | None  # None: unknown; above 100 it is shown as it is
    unplaced_pct: float | None
    unit: str
    world_year: int | None = None
    sites: int = 0  # counted
    set_aside: int = 0  # counted sites whose values have no conversion


@dataclass(frozen=True)
class Concentration:
    top_country: str | None
    top_country_pct: float | None
    hhi: int | None
    basis: str  # « published » shares, or those of the « placed » sites


@dataclass(frozen=True)
class Coverage:
    share: Share
    target_pct: int | None
    missing_zone: str | None  # for a product below its target: the next report to ask for


@dataclass(frozen=True)
class _Inventory:
    """Where a product's share is read: its own sites, or the refineries'."""

    product_key: str
    unit: str
    factors: dict[str, float]
    bases: tuple[str, ...]


@dataclass(frozen=True)
class _Counted:
    basis: str
    amounts: dict[int, tuple[str, float]]  # site -> country, amount; one site per plant
    set_aside: int
    world: tuple[float, int] | None  # amount, year


def _product(conn: Connection, key: str) -> Row:
    row: Row | None = conn.execute("SELECT * FROM atlas_products WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise ValueError(f"Produit « {key} » absent de la carte.")
    return row


def _inventory(conn: Connection, product_key: str) -> _Inventory:
    product = _product(conn, product_key)
    key: str = product_key
    bases: tuple[str, ...] = BASES
    if product["share_basis"] == "refining":
        key, bases = REFINERIES, ("intake",)
        # Without it in the base, nothing is found under its key: the share is unknown.
        product = conn.execute("SELECT * FROM atlas_products WHERE key = ?", (key,)).fetchone() or product
    return _Inventory(key, product["unit"], json.loads(product["form_factors_json"]), bases)


# --- world totals ---------------------------------------------------------------------------------------------
def _totals(conn: Connection, inventory: _Inventory, basis: str) -> list[tuple[int, float]]:
    """(year, amount) of the usable totals, the preferred one of a year last: most reliable, then last recorded."""
    rows = conn.execute("SELECT t.* FROM atlas_world_totals t JOIN atlas_sources s ON s.id = t.source_id "
                        "WHERE t.product_key = ? AND t.basis = ? ORDER BY s.reliability, t.recorded_at, t.rowid",
                        (inventory.product_key, basis))
    return [(row["year"], amount) for row in rows
            if (amount := converted(row["value"], row, inventory.unit, inventory.factors)) is not None
            and math.isfinite(amount) and amount > 0]  # a total of nothing is no total


def _world(totals: list[tuple[int, float]], year: int | None) -> tuple[float, int] | None:
    """The total of the year asked, else of the nearest one at most two years away (a tie to the later one)."""
    if year is None:
        return None
    near = [y for y, _ in totals if abs(y - year) <= MAX_YEAR_GAP]
    if not near:
        return None
    chosen = min(near, key=lambda y: (abs(y - year), -y))
    return dict(totals)[chosen], chosen


# --- sites ----------------------------------------------------------------------------------------------------
def _rows(conn: Connection, inventory: _Inventory, basis: str) -> dict[int, list[Row]]:
    """The capacity rows of each validated site."""
    found: dict[int, list[Row]] = {}
    for row in conn.execute(
            "SELECT c.*, s.status, s.start_year, s.end_year, s.country_iso2 FROM atlas_capacities c "
            "JOIN atlas_sites s ON s.id = c.site_id WHERE c.product_key = ? AND c.basis = ? "
            "AND s.check_state = 'ok' AND s.merged_into IS NULL ORDER BY c.site_id, c.id",
            (inventory.product_key, basis)):
        found.setdefault(row["site_id"], []).append(row)
    return found


def _runs(site: Row, year: int | None) -> bool:
    """Whether the plant is installed capacity in `year` (None: today, whatever the day). An idled one is; a project
    never; a closed one only up to its year of closure."""
    if site["status"] == "project" or (site["status"] == "closed" and (year is None or site["end_year"] is None)):
        return False
    if year is None:
        return True
    return ((site["start_year"] is None or site["start_year"] <= year)
            and (site["end_year"] is None or site["end_year"] >= year))


def _duplicate_notes(conn: Connection) -> Iterator[tuple[int, dict[str, Any]]]:
    """The probable duplicates the checks noted, on the sites not merged into another one."""
    for row in conn.execute("SELECT id, issues_json FROM atlas_sites WHERE merged_into IS NULL "
                            "AND issues_json LIKE '%probable_duplicate%'"):
        for note in json.loads(row["issues_json"]):
            if note.get("code") == "probable_duplicate":
                yield row["id"], note


def has_old_notes(conn: Connection) -> bool:
    """Whether duplicates were noted without the other site's number, by older checks: the shares cannot read them."""
    return any("other" not in note for _, note in _duplicate_notes(conn))


def _plants(conn: Connection) -> dict[int, int]:
    """site -> the number standing for its plant. A merged site links nothing, as in the checks."""
    merged = {row[0] for row in conn.execute("SELECT id FROM atlas_sites WHERE merged_into IS NOT NULL")}
    return plant_heads((number, note["other"]) for number, note in _duplicate_notes(conn)
                       if "other" in note and note["other"] not in merged)


def _amounts(conn: Connection, inventory: _Inventory, basis: str,
             year: int | None) -> tuple[dict[int, tuple[str, float]], int]:
    """The counted sites' values, and how many sites have a value that could not be converted and no other."""
    found: dict[int, tuple[str, float]] = {}
    set_aside = 0
    for number, rows in _rows(conn, inventory, basis).items():
        if not _runs(rows[0], year):
            continue
        usable = [row for row in rows if row["check_state"] == "ok"]
        amount = site_amount(usable, inventory.unit, inventory.factors, year=year, middle=True)
        if amount is not None and math.isfinite(amount):  # an infinite value stops the export, not the shares
            found[number] = (rows[0]["country_iso2"], amount)
        else:
            set_aside += any(n.get("code") == "unit_unknown" for row in rows for n in json.loads(row["issues_json"]))
    # Of one plant, one site: the most reliable source among those that have a value, then the lowest number.
    trust = dict(conn.execute("SELECT l.site_id, MAX(s.reliability) FROM atlas_site_sources l "
                              "JOIN atlas_sources s ON s.id = l.source_id GROUP BY l.site_id").fetchall())
    plants = _plants(conn)
    kept: dict[int, int] = {}
    for number in sorted(found, key=lambda n: (-trust.get(n, 0), n)):
        kept.setdefault(plants.get(number, number), number)
    return {number: found[number] for number in sorted(kept.values())}, set_aside


def _counted(conn: Connection, inventory: _Inventory, year: int | None) -> _Counted:
    """The basis the share is read on: the first one with a total and a value, else with a value (world unknown),
    else with a total (nothing placed), else the first one."""
    found = [_Counted(basis, *_amounts(conn, inventory, basis, year), _world(_totals(conn, inventory, basis), year))
             for basis in inventory.bases]
    chosen = (next((c for c in found if c.amounts and c.world), None) or next((c for c in found if c.amounts), None)
              or next((c for c in found if c.world), None) or found[0])
    if chosen.amounts:
        return chosen
    # Nothing counted on any basis: a site set aside on another one still means that the share is not zero.
    return replace(chosen, set_aside=max(c.set_aside for c in found))


def reference_year(conn: Connection, product_key: str) -> int | None:
    """The year a product is read on, from the base alone: its latest usable world total on the basis retained,
    else the latest year of a counted value."""
    inventory = _inventory(conn, product_key)
    totals = {b: max((y for y, _ in _totals(conn, inventory, b)), default=None) for b in inventory.bases}
    for basis, year in totals.items():
        if year is not None and _amounts(conn, inventory, basis, year)[0]:
            return year
    for basis in inventory.bases:
        years = [row["year"] for rows in _rows(conn, inventory, basis).values() for row in rows
                 if row["year"] is not None and row["check_state"] == "ok" and _runs(row, row["year"])
                 and site_amount([row], inventory.unit, inventory.factors, year=None, middle=True) is not None]
        if years:
            return int(max(years))
    return next((year for year in totals.values() if year is not None), None)


def product_share(conn: Connection, product_key: str, year: int | None) -> Share:
    inventory = _inventory(conn, product_key)
    counted = _counted(conn, inventory, year)
    placed = sum(amount for _, amount in counted.amounts.values())
    world, world_year = counted.world or (None, None)
    uncounted = not counted.amounts and counted.set_aside > 0  # sites are there, none can be added up: not 0 %
    pct = None if uncounted or not world else 100 * placed / world
    return Share(product_key, year, counted.basis, placed, world, pct,
                 None if pct is None else max(0.0, 100 - pct), inventory.unit, world_year, len(counted.amounts),
                 counted.set_aside)


# --- concentration and coverage -------------------------------------------------------------------------------
def _published(conn: Connection, product_key: str, year: int | None) -> dict[int, dict[str, float]]:
    """year -> country -> the published share, one figure each: the most reliable source, then the last recorded."""
    found: dict[int, dict[str, float]] = {}
    for row in conn.execute("SELECT c.year, c.country_iso2, c.share_pct FROM atlas_country_shares c "
                            "JOIN atlas_sources s ON s.id = c.source_id WHERE c.product_key = ? "
                            "ORDER BY s.reliability, c.recorded_at, c.rowid", (product_key,)):
        if year is None or abs(row["year"] - year) <= MAX_YEAR_GAP:
            found.setdefault(row["year"], {})[row["country_iso2"]] = row["share_pct"]
    return found


def _by_country(amounts: dict[int, tuple[str, float]], world: float) -> dict[str, float]:
    """Placed amounts as percentages of the world, never of what is placed: a lower bound."""
    found: dict[str, float] = {}
    for country, amount in amounts.values():
        found[country] = found.get(country, 0.0) + 100 * amount / world
    return found


def product_concentration(conn: Connection, product_key: str, year: int | None) -> Concentration:
    years = _published(conn, product_key, year)
    covered = [y for y, pct in years.items() if sum(pct.values()) >= PUBLISHED_FLOOR_PCT]
    basis, found = "published", years[max(covered)] if covered else {}
    if not covered:
        counted = _counted(conn, _inventory(conn, product_key), year)
        basis, found = "placed", _by_country(counted.amounts, counted.world[0]) if counted.world else {}
    if not found:
        return Concentration(None, None, None, basis)
    top = max(sorted(found), key=found.__getitem__)
    return Concentration(top, found[top], hhi(found), basis)  # an index of 0 is a tiny share, not an unknown one


def _missing_zone(conn: Connection, product: Row, share: Share) -> str:
    """The zone where the published shares pass what is placed the most; without them, the product's main zone."""
    years = _published(conn, share.product_key, share.year)
    if not years or share.world is None:
        return str(product["main_zone"])
    counted = _counted(conn, _inventory(conn, share.product_key), share.year)
    gaps: dict[str, float] = {}
    for sign, by_country in ((1, years[max(years)]), (-1, _by_country(counted.amounts, share.world))):
        for country, pct in by_country.items():
            try:
                zone = zone_of(country)
            except ValueError:  # a source's text: a code the borders do not know weighs nowhere
                continue
            gaps[zone] = gaps.get(zone, 0.0) + sign * pct
    zone = max(sorted(gaps), key=gaps.__getitem__, default="")
    return zone if gaps.get(zone, 0) > 0 else str(product["main_zone"])


def coverage_report(conn: Connection, year: int | None = None) -> list[Coverage]:
    """Every product, on `year` or on its own reference year."""
    found = []
    for product in conn.execute("SELECT * FROM atlas_products ORDER BY key").fetchall():
        key, target = product["key"], product["target_pct"]
        share = product_share(conn, key, reference_year(conn, key) if year is None else year)
        below = target is not None and (share.placed_pct is None or share.placed_pct < target)
        found.append(Coverage(share, target, _missing_zone(conn, product, share) if below else None))
    return found
