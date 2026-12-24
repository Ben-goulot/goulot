"""The import of a checked answer into the map, with its sources. Nothing already there is overwritten."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from datetime import datetime
from sqlite3 import Connection, Row
from typing import Any
from urllib.parse import urlsplit

from goulot.atlas import store
from goulot.atlas.names import same_company
from goulot.atlas.registries import ImportReport
from goulot.atlas.registries.gazetteer import READERS, confirm_site
from goulot.atlas.research import TEXT_CHARS, ReportSource, _zone_sites, known_sites
from goulot.atlas.structuring import (
    MAX_SHARES_PCT,
    PRECISIONS,
    _amounts,
    _known_id,
    _word,
    capacity_problem,
    input_problem,
    item_refs,
    share_problem,
    site_problem,
    substitute_problem,
    world_total_problem,
    years_over_total,
)
from goulot.atlas.text import count, one_line
from goulot.atlas.units import UNITS, parse_unit, to_canonical
from goulot.chain.leadtimes import great_circle_km
from goulot.collect.base import fold
from goulot.geo import cities

FAR_KM = 5
STRONG, FAIR = 0.9, 0.7  # reliability of one source
SHEET_TABLES = (("inputs", "atlas_inputs"), ("substitutes", "atlas_substitutes"),
                ("country_shares", "atlas_country_shares"))
_REGISTRY = re.compile(r"^[a-z0-9_]{1,12}$")


def known_identities(conn: Connection, zone: str, listed_until: str) -> dict[int, list[str]]:
    """What tells each site listed then apart, kept with an answer: its number changes when the map is rebuilt."""
    return {r["id"]: [r["name"], r["operator"] or "", r["city"], r["country_iso2"]]
            for r in _zone_sites(conn, zone) if r["recorded_at"] <= listed_until}


def cited_known_ids(output: dict[str, Any]) -> set[int]:
    found = (_known_id(site["known_id"]) for site in output["sites"])
    return {number for number in found if number is not None}


def resolve_known_ids(conn: Connection, output: dict[str, Any], identities: dict[str, Any]) -> dict[str, Any]:
    """The answer with the numbers its sites have in this base. A number whose site is not found is one the import
    refuses."""
    sites = []
    for said in output["sites"]:
        if said["known_id"].strip():
            number = _known_id(said["known_id"])
            identity = identities.get(str(number))
            found = None
            if number is not None and isinstance(identity, list) and len(identity) == 4:  # may be edited by hand
                found = _find_site(conn, number, identity)
            said = {**said, "known_id": str(found) if found else f"introuvable {one_line(said['known_id'], 20)}"}
        sites.append(said)
    return {**output, "sites": sites}


def _find_site(conn: Connection, number: int, identity: list[str]) -> int | None:
    name, operator, _, country = identity
    rows = conn.execute("SELECT id, operator FROM atlas_sites WHERE name = ? AND country_iso2 = ? "
                        "AND merged_into IS NULL", (name, country)).fetchall()
    if any(r["id"] == number for r in rows):
        return number
    if len(rows) > 1:
        rows = [r for r in rows if (r["operator"] or "") == operator]
    return int(rows[0]["id"]) if len(rows) == 1 else None


# --- the import -------------------------------------------------------------------------------------------
class _Import:
    """One report entering the map, inside the caller's transaction."""

    def __init__(self, conn: Connection, sources: Sequence[ReportSource], product_key: str, zone: str, sha256: str,
                 now: datetime) -> None:
        self.conn, self.now, self.zone, self.sha256 = conn, now, zone, sha256
        self.product = conn.execute("SELECT * FROM atlas_products WHERE key = ?", (product_key,)).fetchone()
        if self.product is None:
            raise ValueError(f"Produit « {product_key} » absent de la carte : lancez « sync-products ».")
        name = json.loads(self.product["names_json"]).get("fr", product_key)
        self.name = name[:1].upper() + name[1:]
        self.sources = {s.ref: s for s in sources}
        self.errors: list[str] = []
        self.created: set[int] = set()
        self.completed: set[int] = set()
        self.seen: set[int] = set()
        self.capacities = 0
        self.rejected = 0

    def report(self) -> ImportReport:
        completed = self.completed - self.created
        return ImportReport(created=len(self.created), completed=len(completed),
                            unchanged=len(self.seen - completed - self.created), capacities=self.capacities,
                            rejected=self.rejected, errors=tuple(self.errors))

    def refuse(self, what: str, problem: str) -> None:
        self.rejected += 1
        self.errors.append(f"Produit « {self.name} » : {what} refusé, {problem}.")

    def batch(self) -> int:
        return store.batch_for(self.conn, kind="research", origin="session", product_key=self.product["key"],
                               zone=self.zone, report_sha256=self.sha256, now=self.now)

    def ranked(self, item: dict[str, Any]) -> list[ReportSource]:
        """The sources of an item, the most reliable first."""
        return sorted((self.sources[r] for r in item_refs(item)), key=lambda s: -store.source_reliability(s.url))

    def source_ids(self, item: dict[str, Any]) -> list[int]:
        return [store.add_source(self.conn, s.url, s.publisher, s.read_on.isoformat()) for s in self.ranked(item)]

    def confidence(self, item: dict[str, Any]) -> str:
        found = [(store.source_reliability(s.url), (urlsplit(s.url).hostname or "").removeprefix("www."))
                 for s in self.ranked(item)]
        fair = {host for reliability, host in found if reliability >= FAIR}
        if any(reliability >= STRONG for reliability, _ in found) or len(fair) > 1:
            return "high"
        return "medium" if fair else "low"

    # --- sites ----------------------------------------------------------------------------------------------
    def site(self, said: dict[str, Any], known: set[int]) -> None:
        label = f"site « {one_line(said['name'] or said['known_id'], 80)} »"
        if problem := site_problem(said, known, self.sources.keys(), self.now.year):
            self.refuse(label, problem)
            return
        batch_id = self.batch()
        number = _known_id(said["known_id"])
        if number is None:
            number = self.new_site(said, batch_id)
            self.created.add(number)
        else:
            self.seen.add(number)
            if self.complete_site(number, said, batch_id):
                self.completed.add(number)
        for cap in said["capacities"]:
            if problem := capacity_problem(cap, self.sources.keys(), self.now.year):
                self.refuse(f"capacité du {label}", problem)
            elif self.add_capacity(number, cap, batch_id):
                self.completed.add(number)
        self.ensure_capacity_row(number, said, batch_id)

    def new_site(self, said: dict[str, Any], batch_id: int) -> int:
        country = said["country_iso2"].strip().upper()
        lat, lon, precision = _position(said, country, one_line(said["city"], TEXT_CHARS))
        status = _word(said["status"])
        site = store.SiteIn(
            kind=_word(said["kind"]) or "plant", name=one_line(said["name"], TEXT_CHARS),
            operator=one_line(said["operator"], TEXT_CHARS) or None,
            group_name=one_line(said["group"], TEXT_CHARS) or None,
            legal_names_json=_names_json([], said["legal_names"]),
            local_names_json=_names_json([], said["local_names"]), country_iso2=country,
            city=one_line(said["city"] or said["city_local"], TEXT_CHARS),
            province=one_line(said["province"], TEXT_CHARS), lat=lat, lon=lon, precision=precision,
            status=status or "operating", start_year=said["start_year"], end_year=said["end_year"],
            registry_ids_json=json.dumps(_registry_ids(said), sort_keys=True), confidence=self.confidence(said))
        number = store.add_site(self.conn, site, self.source_ids(said), batch_id, self.now)
        if not status:
            self.note("atlas_sites", number, "status_unknown", "état non précisé par le rapport",
                      self.source_ids(said)[0], batch_id)
        return number

    def complete_site(self, number: int, said: dict[str, Any], batch_id: int) -> bool:
        """Only empty fields are filled; what differs is noted and nothing is overwritten."""
        old = self.conn.execute("SELECT * FROM atlas_sites WHERE id = ?", (number,)).fetchone()
        source_ids = self.source_ids(said)
        texts = {"operator": said["operator"], "group_name": said["group"],
                 "city": said["city"] or said["city_local"], "province": said["province"]}
        changes: dict[str, Any] = {column: one_line(value, TEXT_CHARS) for column, value in texts.items()
                                   if not old[column] and one_line(value, TEXT_CHARS)}
        for column in ("start_year", "end_year"):
            if old[column] is None and said[column] is not None:
                changes[column] = said[column]
        lat, lon, precision = _position(said, old["country_iso2"], old["city"] or one_line(said["city"], TEXT_CHARS))
        if old["lat"] is None and old["lon"] is None and lat is not None:
            changes |= {"lat": lat, "lon": lon, "precision": precision}
        for column, key in (("legal_names_json", "legal_names"), ("local_names_json", "local_names")):
            merged = _names_json(json.loads(old[column]), said[key])
            if json.loads(merged) != json.loads(old[column]):
                changes[column] = merged
        numbers = json.loads(old["registry_ids_json"])
        if (merged_ids := {**_registry_ids(said), **numbers}) != numbers:
            changes["registry_ids_json"] = json.dumps(merged_ids, sort_keys=True)
        if changes:
            columns = ", ".join(f"{column} = ?" for column in changes)  # names from this method only
            self.conn.execute(f"UPDATE atlas_sites SET {columns} WHERE id = ?",  # noqa: S608 # nosec B608
                              (*changes.values(), number))
        for detail in _contradictions(old, said):
            self.note("atlas_sites", number, "contradiction", detail, source_ids[0], batch_id)
        for source_id in source_ids:
            self.conn.execute("INSERT OR IGNORE INTO atlas_site_sources (site_id, source_id, recorded_at) "
                              "VALUES (?, ?, ?)", (number, source_id, store.timestamp(self.now)))
        return bool(changes)

    def note(self, table: str, row_id: int, code: str, detail: str, source_id: int, batch_id: int) -> None:
        """`table` comes from this module only."""
        read = self.conn.execute(f"SELECT issues_json FROM {table} WHERE id = ?",  # noqa: S608 # nosec B608
                                 (row_id,)).fetchone()[0]
        notes = json.loads(read)
        if any(n.get("code") == code and n.get("detail") == detail for n in notes):
            return
        notes.append({"code": code, "detail": detail, "source_id": source_id, "batch_id": batch_id})
        self.conn.execute(f"UPDATE {table} SET issues_json = ? WHERE id = ?",  # noqa: S608 # nosec B608
                          (json.dumps(notes, ensure_ascii=False), row_id))

    # --- capacities -----------------------------------------------------------------------------------------
    def _has_capacity(self, number: int, where: str) -> bool:
        """`where` comes from this module only."""
        sql = f"SELECT 1 FROM atlas_capacities WHERE site_id = ? AND product_key = ? {where}"  # noqa: S608 # nosec B608
        return self.conn.execute(sql, (number, self.product["key"])).fetchone() is not None

    def add_capacity(self, number: int, cap: dict[str, Any], batch_id: int) -> bool:
        """The same figure is not repeated; a different one for the same year, form and nature is only noted."""
        amounts = _amounts(cap)
        unit = parse_unit(cap["unit"]) or self.product["unit"]
        form, basis = _word(cap["form"]), _word(cap["basis"]) or "capacity"
        alike = self.conn.execute(
            "SELECT * FROM atlas_capacities WHERE site_id = ? AND product_key = ? AND year IS ? AND form = ? "
            "AND basis = ?", (number, self.product["key"], cap["year"], form, basis)).fetchall()
        if amounts:
            said = [cap["value"], cap["low"], cap["high"]]
            given = [r for r in alike if (r["value"], r["value_low"], r["value_high"]) != (None, None, None)]
            if any(_same_amounts(row, said, unit) for row in given):
                return False
            if given:
                field, kept, read = _difference(given[0], said, unit)
                self.note("atlas_capacities", given[0]["id"], "contradiction", f"{field} : {kept} / {read}",
                          self.source_ids(cap)[0], batch_id)
                return False
        elif self._has_capacity(number, "AND basis = 'planned'" if basis == "planned" else "AND basis <> 'planned'"):
            return False
        store.add_capacity(self.conn, store.CapacityIn(
            site_id=number, product_key=self.product["key"], value=cap["value"], value_low=cap["low"],
            value_high=cap["high"], unit=unit, form=form, year=cap["year"], basis=basis,
            process=one_line(cap["process"], TEXT_CHARS), source_id=self.source_ids(cap)[0],
            confidence=self.confidence(cap)), batch_id, self.now)
        self.capacities += 1
        return True

    def ensure_capacity_row(self, number: int, said: dict[str, Any], batch_id: int) -> None:
        """A row without any value: « makes this product, capacity unknown ». A project does not make it yet."""
        status = self.conn.execute("SELECT status FROM atlas_sites WHERE id = ?", (number,)).fetchone()[0]
        project = status == "project"
        if self._has_capacity(number, "" if project else "AND basis <> 'planned'"):
            return
        store.add_capacity(self.conn, store.CapacityIn(
            site_id=number, product_key=self.product["key"], unit=self.product["unit"],
            basis="planned" if project else "capacity", source_id=self.source_ids(said)[0],
            confidence=self.confidence(said)), batch_id, self.now)
        self.capacities += 1
        self.completed.add(number)

    # --- world total and product sheet ----------------------------------------------------------------------
    def world_total(self, total: dict[str, Any]) -> None:
        if total["value"] is None:
            return
        if problem := world_total_problem(total, self.sources.keys(), self.now.year):
            self.refuse("total mondial", problem)
            return
        unit = str(parse_unit(total["unit"]))
        row = (self.product["key"], total["year"], total["value"], unit, _word(total["form"]), _word(total["basis"]),
               self.source_ids(total)[0])
        if not self.conn.execute(
                "SELECT 1 FROM atlas_world_totals WHERE product_key = ? AND year = ? AND value = ? AND unit = ? "
                "AND form = ? AND basis = ? AND source_id = ?", row).fetchone():
            store.add_world_total(self.conn, *row)

    def _insert_line(self, table: str, row: dict[str, Any], item: dict[str, Any]) -> None:
        """`table` and the column names come from this module only."""
        row = {"product_key": self.product["key"], **row, "source_id": self.source_ids(item)[0],
               "batch_id": self.batch(), "recorded_at": store.timestamp(self.now)}
        self.conn.execute(f"INSERT INTO {table} ({', '.join(row)}) "  # noqa: S608 # nosec B608
                          f"VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))

    def _valid(self, items: list[dict[str, Any]], what: str, problem_of: Any) -> list[dict[str, Any]]:
        kept = []
        for item in items:
            if problem := problem_of(item):
                self.refuse(what, problem)
            else:
                kept.append(item)
        return kept

    def sheet(self, payload: dict[str, Any]) -> None:
        """Each list of the product's sheet enters once; a later report's list is ignored."""
        empty = {part: not self.conn.execute(f"SELECT 1 FROM {table} WHERE product_key = ?",  # noqa: S608 # nosec B608
                                             (self.product["key"],)).fetchone() for part, table in SHEET_TABLES}
        ignored = sum(len(payload[part]) for part, _ in SHEET_TABLES if not empty[part])
        if ignored:
            self.errors.append(f"Produit « {self.name} » : fiche déjà remplie, {count(ignored, 'ligne')} "
                               f"{'ignorées' if ignored > 1 else 'ignorée'}.")
        refs, year = self.sources.keys(), self.now.year
        if empty["inputs"]:
            keys = {r[0] for r in self.conn.execute("SELECT key FROM atlas_products")}
            for item in self._valid(payload["inputs"], "intrant", lambda i: input_problem(i, refs)):
                self._insert_line("atlas_inputs", {
                    "input_key": item["key"] if item["key"] in keys else "",
                    "input_name": one_line(item["name"], TEXT_CHARS),
                    "process": one_line(item["process"], TEXT_CHARS), "yield_t_per_t": item["yield_t_per_t"]}, item)
        if empty["substitutes"]:
            for item in self._valid(payload["substitutes"], "substitut", lambda i: substitute_problem(i, refs)):
                self._insert_line("atlas_substitutes", {"name": one_line(item["name"], TEXT_CHARS)}, item)
        if empty["country_shares"]:
            shares = self._valid(payload["country_shares"], "part d'un pays", lambda i: share_problem(i, refs, year))
            over = years_over_total(shares)
            for item in shares:
                if item["year"] in over:
                    self.refuse("part d'un pays", f"les parts de {item['year']} dépassent {MAX_SHARES_PCT} %")
                else:
                    self._insert_line("atlas_country_shares", {
                        "year": item["year"], "country_iso2": item["country_iso2"].strip().upper(),
                        "share_pct": item["share_pct"]}, item)


def _position(said: dict[str, Any], country: str, city: str) -> tuple[float | None, float | None, str]:
    """Published coordinates keep their precision. Else the town, by its name in the country's script first; a name
    that is unknown or shared by distant towns places nothing."""
    if said["lat"] is not None and said["lon"] is not None:
        precision = _word(said["precision"])
        return said["lat"], said["lon"], precision if precision in PRECISIONS else "city"
    for name in (said["city_local"], city):
        if found := cities.unique(name, country):
            return found["lat"], found["lon"], "city"
    return None, None, "region" if one_line(said["province"], TEXT_CHARS) else "country"


def _names_json(kept: list[str], said: list[str]) -> str:
    found = {fold(name): name for name in kept}
    for name in said:
        written = one_line(name, TEXT_CHARS)
        if written:
            found.setdefault(fold(written), written)
    return json.dumps(list(found.values()), ensure_ascii=False)


def _registry_ids(said: dict[str, Any]) -> dict[str, str]:
    """« gem » is left to the inventory's own import: it is what says a product is covered by it."""
    found = {}
    for item in said["registry_ids"]:
        registry, number = _word(item["registry"]), one_line(item["id"], 40)
        if _REGISTRY.match(registry) and registry != "gem" and number:
            found[registry] = number
    return found


def _contradictions(old: Row, said: dict[str, Any]) -> list[str]:
    found = []
    status = _word(said["status"])
    if status and status != old["status"]:
        found.append(f"status : {old['status']} / {status}")
    operator = one_line(said["operator"], TEXT_CHARS)
    if (operator and old["operator"] and fold(operator) != fold(old["operator"])
            and not same_company(old["operator"], operator, old["country_iso2"])):
        found.append(f"operator : {old['operator']} / {operator}")
    if None not in (old["lat"], old["lon"], said["lat"], said["lon"]):
        away = great_circle_km(old["lat"], old["lon"], said["lat"], said["lon"])
        if away > FAR_KM:
            found.append(f"position : {old['lat']}, {old['lon']} / {said['lat']}, {said['lon']}")
    return found


def _converted(said: float | None, unit: str, kept_unit: str) -> float | None:
    """`said` written in the unit of the row; None when the two units do not compare."""
    return None if said is None or unit not in UNITS else to_canonical(said, unit, kept_unit)


def _same_amounts(row: Row, said: list[float | None], unit: str) -> bool:
    for kept, value in zip((row["value"], row["value_low"], row["value_high"]), said, strict=True):
        if kept is None or value is None:
            if kept is not value:
                return False
        else:
            converted = _converted(value, unit, row["unit"])
            if converted is None or not math.isclose(kept, converted, rel_tol=1e-6):
                return False
    return True


def _difference(row: Row, said: list[float | None], unit: str) -> tuple[str, str, str]:
    """The first field that differs, as kept and as read."""
    fields = list(zip(("value", "low", "high"), (row["value"], row["value_low"], row["value_high"]), said,
                      strict=True))
    field, kept, value = next((f for f in fields if f[1] is None or f[2] is None
                               or _converted(f[2], unit, row["unit"]) != f[1]), fields[0])
    return field, f"{kept} {row['unit']}", f"{value:g} {unit}" if value is not None else "inconnue"


def import_structured(conn: Connection, payload: dict[str, Any], sources: list[ReportSource], product_key: str,
                      zone: str, report_sha256: str, now: datetime) -> ImportReport:
    """A checked answer enters the map, in the caller's transaction. Each invalid item is refused alone."""
    work = _Import(conn, sources, product_key, zone, report_sha256, now)
    known = {s.id for s in known_sites(conn, zone)}
    for said in payload["sites"]:
        work.site(said, known)
    # Once every site of the report exists: two that would take the same installation are both left unconfirmed.
    countries = {reader.COUNTRY for reader in READERS.values()}
    for number in sorted(work.created | work.seen):
        if conn.execute("SELECT country_iso2 FROM atlas_sites WHERE id = ?", (number,)).fetchone()[0] in countries:
            confirm_site(conn, number, now)
    work.world_total(payload["world_total"])
    work.sheet(payload)
    return work.report()
