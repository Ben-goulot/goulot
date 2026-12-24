"""The import of a checked answer into the map, with its sources. Nothing already there is overwritten."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection, Row
from typing import Any

from goulot.atlas import checks, store
from goulot.atlas.names import same_company
from goulot.atlas.registries import ImportReport
from goulot.atlas.registries.gazetteer import READERS, confirm_site
from goulot.atlas.research import TEXT_CHARS, ReportSource, known_sites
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
OWN_REGISTRIES = frozenset({"tri", "npri", "npi", "gem", "toxicsreleaseinventory", "nationalpollutantreleaseinventory",
                            "nationalpollutantinventory", "globalenergymonitor"})
SHEET_TABLES = (("inputs", "atlas_inputs"), ("substitutes", "atlas_substitutes"),
                ("country_shares", "atlas_country_shares"))
_REGISTRY = re.compile(r"^[a-z0-9_]{1,12}$")


def identities(conn: Connection, numbers: Collection[int]) -> dict[str, dict[str, Any]]:
    """What tells each of these sites apart, kept with a sending: their numbers change when the map is rebuilt."""
    rows = conn.execute("SELECT id, name, operator, city, country_iso2, registry_ids_json FROM atlas_sites")
    return {str(r["id"]): {"name": r["name"], "operator": r["operator"] or "", "town": r["city"],
                           "country": r["country_iso2"], "registry": json.loads(r["registry_ids_json"])}
            for r in rows if r["id"] in numbers}


def cited_known_ids(output: dict[str, Any]) -> set[int]:
    found = (_known_id(site["known_id"]) for site in output["sites"])
    return {number for number in found if number is not None}


def resolve_known_ids(conn: Connection, output: dict[str, Any],
                      sent: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """The answer with the numbers its sites have in this base, and the cited sites of the list sent that the base
    lacks (name, town). A number outside that list is one the import refuses."""
    sites, missing = [], []
    for said in output["sites"]:
        if said["known_id"].strip():
            number = _known_id(said["known_id"])
            identity = sent.get(str(number))
            found = None
            if number is not None and identity is not None:
                found = _find_site(conn, number, identity)
                if found is None:
                    missing.append(_named(identity))
            said = {**said, "known_id": str(found) if found else f"introuvable {one_line(said['known_id'], 20)}"}
        sites.append(said)
    return {**output, "sites": sites}, list(dict.fromkeys(missing))


def _named(identity: Any) -> tuple[str, str]:
    """A structure file may be edited by hand: nothing of an identity is taken for granted."""
    held = identity if isinstance(identity, dict) else {}
    return one_line(str(held.get("name") or "?"), 80), one_line(str(held.get("town") or ""), 80)


def _find_site(conn: Connection, number: int, identity: Any) -> int | None:
    """The same number in the same registry; else the same name, country and town (without a town: the same operator);
    among several, the same operator, then the same map number. Without town nor operator: the only site of that name
    in that country."""
    if not (isinstance(identity, dict) and isinstance(identity.get("registry"), dict)
            and all(isinstance(identity.get(k), str) for k in ("name", "operator", "town", "country"))):
        return None
    name, operator, town = (fold(identity[k]) for k in ("name", "operator", "town"))
    rows = conn.execute("SELECT id, name, operator, city, country_iso2, registry_ids_json FROM atlas_sites "
                        "WHERE merged_into IS NULL").fetchall()
    held = identity["registry"].items()
    found = [r for r in rows if any(json.loads(r["registry_ids_json"]).get(k) == v for k, v in held)]
    if not found:
        named = [r for r in rows if fold(r["name"]) == name and r["country_iso2"] == identity["country"]]
        if not town and not operator:
            return int(named[0]["id"]) if len(named) == 1 else None
        found = [r for r in named
                 if (fold(r["city"]) == town if town else fold(r["operator"] or "") == operator)]
    if len(found) > 1:
        found = [r for r in found if fold(r["operator"] or "") == operator] or found
    if len(found) > 1:
        found = [r for r in found if r["id"] == number]
    return int(found[0]["id"]) if len(found) == 1 else None


# --- the import -------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Lines:
    """The lines of a plant behind one total: as written, with their sources and their sum."""

    detail: str
    source_ids: list[int]
    total: dict[str, Any]


class _Import:
    """One report entering the map, inside the caller's transaction."""

    def __init__(self, conn: Connection, sources: Sequence[ReportSource], product_key: str, zone: str, sha256: str,
                 now: datetime) -> None:
        self.conn, self.now, self.zone, self.sha256 = conn, now, zone, sha256
        self.product = conn.execute("SELECT * FROM atlas_products WHERE key = ?", (product_key,)).fetchone()
        if self.product is None:
            raise ValueError(f"Produit « {product_key} » absent de la carte : lancez « sync-products ».")
        self.product_words = checks.product_words(conn)
        name = json.loads(self.product["names_json"]).get("fr", product_key)
        self.name = name[:1].upper() + name[1:]
        self.sources = {s.ref: s for s in sources}
        self.errors: list[str] = []
        self.created: set[int] = set()
        self.completed: set[int] = set()
        self.seen: set[int] = set()
        self.capacities = 0
        self.rejected = 0
        self.lines: dict[int, list[tuple[dict[str, Any], int]]] = {}  # each site's valid capacities and their batch
        self.named: list[tuple[int, dict[str, Any], int]] = []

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

    def confidence(self, item: dict[str, Any], operator: str | None, group: str | None) -> str:
        return checks.confidence([s.url for s in self.ranked(item)], operator, group, self.product_words)

    def site_confidence(self, number: int, item: dict[str, Any]) -> str:
        """An item of a site: its company's own domain counts for it."""
        company = self.conn.execute("SELECT operator, group_name FROM atlas_sites WHERE id = ?", (number,)).fetchone()
        return self.confidence(item, company["operator"], company["group_name"])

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
            else:
                self.lines.setdefault(number, []).append((cap, batch_id))
        self.named.append((number, said, batch_id))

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
            registry_ids_json=json.dumps(_registry_ids(said), sort_keys=True),
            confidence=self.confidence(said, said["operator"], said["group"]))
        number = store.add_site(self.conn, site, self.source_ids(said), batch_id, self.now)
        if not status:
            self.note("atlas_sites", number, "status_unknown", "état non précisé par le rapport", batch_id,
                      source_id=self.source_ids(said)[0])
        return number

    def complete_site(self, number: int, said: dict[str, Any], batch_id: int) -> bool:
        """Only empty fields are filled, and a state noted as unknown; what differs is noted and nothing is
        overwritten."""
        old = self.conn.execute("SELECT * FROM atlas_sites WHERE id = ?", (number,)).fetchone()
        source_ids = self.source_ids(said)
        town = one_line(said["city_local"] or said["city"], TEXT_CHARS)
        elsewhere = bool(old["city"] and town) and not _same_town(old["city"], old["country_iso2"], said)
        texts = {"operator": said["operator"], "group_name": said["group"],
                 "city": said["city"] or said["city_local"], "province": "" if elsewhere else said["province"]}
        changes: dict[str, Any] = {column: one_line(value, TEXT_CHARS) for column, value in texts.items()
                                   if not old[column] and one_line(value, TEXT_CHARS)}
        for column in ("start_year", "end_year"):
            if old[column] is None and said[column] is not None:
                changes[column] = said[column]
        if old["lat"] is None and old["lon"] is None and not elsewhere:  # a site with a town: from that town only
            city = old["city"] or one_line(said["city"], TEXT_CHARS)
            lat, lon, precision = _position(said, old["country_iso2"], city)
            if lat is not None:
                changes |= {"lat": lat, "lon": lon, "precision": precision}
            elif "province" in changes and old["precision"] == "country":
                changes["precision"] = "region"
        for column, key in (("legal_names_json", "legal_names"), ("local_names_json", "local_names")):
            merged = _names_json(json.loads(old[column]), said[key])
            if json.loads(merged) != json.loads(old[column]):
                changes[column] = merged
        numbers = json.loads(old["registry_ids_json"])
        if (merged_ids := {**_registry_ids(said), **numbers}) != numbers:
            changes["registry_ids_json"] = json.dumps(merged_ids, sort_keys=True)
        notes = json.loads(old["issues_json"])
        status = _word(said["status"])
        unknown = bool(status) and any(n.get("code") == "status_unknown" for n in notes)
        if unknown:  # the first sourced state
            changes["status"] = status
            changes["issues_json"] = json.dumps([n for n in notes if n.get("code") != "status_unknown"],
                                                ensure_ascii=False)
        if changes:
            columns = ", ".join(f"{column} = ?" for column in changes)  # names from this method only
            self.conn.execute(f"UPDATE atlas_sites SET {columns} WHERE id = ?",  # noqa: S608 # nosec B608
                              (*changes.values(), number))
        found = _contradictions(old, {**said, "status": ""} if unknown else said)
        if elsewhere:
            found.append(f"city : {old['city']} / {town}")
        for detail in found:
            self.note("atlas_sites", number, "contradiction", detail, batch_id, source_id=source_ids[0])
        for source_id in source_ids:
            self.conn.execute("INSERT OR IGNORE INTO atlas_site_sources (site_id, source_id, recorded_at) "
                              "VALUES (?, ?, ?)", (number, source_id, store.timestamp(self.now)))
        return bool(changes)

    def note(self, table: str, row_id: int, code: str, detail: str, batch_id: int, **sources: Any) -> None:
        """`table` comes from this module only."""
        read = self.conn.execute(f"SELECT issues_json FROM {table} WHERE id = ?",  # noqa: S608 # nosec B608
                                 (row_id,)).fetchone()[0]
        notes = json.loads(read)
        if any(n.get("code") == code and n.get("detail") == detail for n in notes):
            return
        notes.append({"code": code, "detail": detail, **sources, "batch_id": batch_id})
        self.conn.execute(f"UPDATE {table} SET issues_json = ? WHERE id = ?",  # noqa: S608 # nosec B608
                          (json.dumps(notes, ensure_ascii=False), row_id))

    # --- capacities -----------------------------------------------------------------------------------------
    def _has_capacity(self, number: int, where: str) -> bool:
        """`where` comes from this module only."""
        sql = f"SELECT 1 FROM atlas_capacities WHERE site_id = ? AND product_key = ? {where}"  # noqa: S608 # nosec B608
        return self.conn.execute(sql, (number, self.product["key"])).fetchone() is not None

    def _unit(self, cap: dict[str, Any]) -> str:
        return parse_unit(cap["unit"]) or str(self.product["unit"])

    def capacities_of(self, number: int, entries: list[tuple[dict[str, Any], int]]) -> None:
        """Entries of one year, form and nature that are each a line of the site, each with its own process, are added
        up; beside them, an entry without a process is the site's total and the lines are only noted."""
        groups: dict[Any, list[tuple[dict[str, Any], int]]] = {}
        for i, (cap, batch_id) in enumerate(entries):
            key = (cap["year"], _word(cap["form"]), _word(cap["basis"]) or "capacity") if _amounts(cap) else i
            groups.setdefault(key, []).append((cap, batch_id))
        for group in groups.values():
            lines = [(c, b) for c, b in group if one_line(c["process"], TEXT_CHARS)]
            processes = {fold(one_line(c["process"], TEXT_CHARS)) for c, _ in lines}
            total = self._sum([c for c, _ in lines]) if 1 < len(lines) == len(processes) else None
            if total is None:
                for cap, batch_id in group:
                    self.add_capacity(number, cap, batch_id)
                continue
            batch_id = lines[0][1]
            detail = " + ".join(f"{_written(c['value'], c['low'], c['high'], self._unit(c))} "
                                f"({one_line(c['process'], TEXT_CHARS)})" for c, _ in lines)
            added = _Lines(detail, list(dict.fromkeys(i for c, _ in lines for i in self.source_ids(c))), total)
            totals = [(c, b) for c, b in group if not one_line(c["process"], TEXT_CHARS)]
            if totals:  # the report's own total: the lines are noted on the first one only
                for i, (cap, b) in enumerate(totals):
                    self.add_capacity(number, cap, b, lines=None if i else added)
            else:
                confidence = min((self.site_confidence(number, c) for c, _ in lines), key=checks.CONFIDENCES.index)
                self.add_capacity(number, total, batch_id, confidence, added)

    def _sum(self, lines: list[dict[str, Any]]) -> dict[str, Any] | None:
        """One entry for the lines, in the first one's unit; None when they cannot be added."""
        unit = self._unit(lines[0])
        total = {**lines[0], "unit": unit,
                 "process": " ; ".join(one_line(c["process"], TEXT_CHARS) for c in lines)}
        for field in ("value", "low", "high"):
            said = [None if c[field] is None else to_canonical(c[field], self._unit(c), unit) for c in lines]
            if all(c[field] is None for c in lines):
                total[field] = None
            elif any(v is None for v in said):
                return None
            else:
                total[field] = round(sum(v for v in said if v is not None), 9)
        return total

    def add_capacity(self, number: int, cap: dict[str, Any], batch_id: int, confidence: str | None = None,
                     lines: _Lines | None = None) -> None:
        """The same figure is not repeated; a different one for the same year, form and nature is only noted. The
        lines behind a total are noted on the row that holds it, or told by the contradiction."""
        amounts = _amounts(cap)
        unit = self._unit(cap)
        form, basis = _word(cap["form"]), _word(cap["basis"]) or "capacity"
        alike = self.conn.execute(
            "SELECT * FROM atlas_capacities WHERE site_id = ? AND product_key = ? AND year IS ? AND form = ? "
            "AND basis = ?", (number, self.product["key"], cap["year"], form, basis)).fetchall()
        if amounts:
            said = [cap["value"], cap["low"], cap["high"]]
            given = [r for r in alike if (r["value"], r["value_low"], r["value_high"]) != (None, None, None)]
            for row in given:
                if _same_amounts(row, said, unit):
                    self._note_lines(row["id"], lines, batch_id)
                    return
            if given:
                kept = _written(given[0]["value"], given[0]["value_low"], given[0]["value_high"], given[0]["unit"])
                read = _written(cap["value"], cap["low"], cap["high"], unit)
                detail = f"value : {kept} / {read}"
                if lines:  # « = » only for their sum: a report may give another total beside its lines
                    summed = _same_figure(lines.total, self._unit(lines.total), [cap["value"], cap["low"], cap["high"]],
                                          unit)
                    detail += f" = {lines.detail}" if summed else f" ; lignes : {lines.detail}"
                self.note("atlas_capacities", given[0]["id"], "contradiction", detail, batch_id,
                          source_id=self.source_ids(cap)[0])
                return
        elif self._has_capacity(number, "AND basis = 'planned'" if basis == "planned" else "AND basis <> 'planned'"):
            return
        row_id = store.add_capacity(self.conn, store.CapacityIn(
            site_id=number, product_key=self.product["key"], value=cap["value"], value_low=cap["low"],
            value_high=cap["high"], unit=unit, form=form, year=cap["year"], basis=basis,
            process=one_line(cap["process"], TEXT_CHARS), source_id=self.source_ids(cap)[0],
            confidence=confidence or self.site_confidence(number, cap)), batch_id, self.now)
        self.capacities += 1
        self.completed.add(number)
        self._note_lines(row_id, lines, batch_id)

    def _note_lines(self, row_id: int, lines: _Lines | None, batch_id: int) -> None:
        if lines:
            self.note("atlas_capacities", row_id, "sum_of_lines", lines.detail, batch_id, source_ids=lines.source_ids)

    def ensure_capacity_row(self, number: int, said: dict[str, Any], batch_id: int) -> None:
        """A row without any value: « makes this product, capacity unknown ». A project does not make it yet."""
        status = self.conn.execute("SELECT status FROM atlas_sites WHERE id = ?", (number,)).fetchone()[0]
        project = status == "project"
        if self._has_capacity(number, "" if project else "AND basis <> 'planned'"):
            return
        store.add_capacity(self.conn, store.CapacityIn(
            site_id=number, product_key=self.product["key"], unit=self.product["unit"],
            basis="planned" if project else "capacity", source_id=self.source_ids(said)[0],
            confidence=self.site_confidence(number, said)), batch_id, self.now)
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


def _read_by_the_map(registry: str) -> bool:
    """A registry whose numbers the map reads itself, however its name is written."""
    words = re.findall(r"[a-z0-9]+", fold(registry))
    joined = re.sub(r"(facility|registry|number|id|no)+$", "", "".join(words))
    return joined in OWN_REGISTRIES or bool(OWN_REGISTRIES & set(words))


def _registry_ids(said: dict[str, Any]) -> dict[str, str]:
    """A number the map reads from the registry itself is never taken from a report: a wrong one would tie the site to
    another installation. `confirm_site` finds it by company and town."""
    found = {}
    for item in said["registry_ids"]:
        registry, number = _word(item["registry"]), one_line(item["id"], 40)
        if _REGISTRY.match(registry) and not _read_by_the_map(item["registry"]) and number:
            found[registry] = number
    return found


def _same_town(city: str, country: str, said: dict[str, Any]) -> bool:
    known = {fold(name) for name in (city, *cities.names(city, country))}
    return any(fold(one_line(said[field], TEXT_CHARS)) in known for field in ("city", "city_local") if said[field])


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


def _same_figure(total: dict[str, Any], unit: str, said: list[float | None], said_unit: str) -> bool:
    """The sum of the lines (`total`, in `unit`) and a figure read are the same."""
    for summed, value in zip((total["value"], total["low"], total["high"]), said, strict=True):
        if summed is None or value is None:
            if summed is not value:
                return False
        else:
            converted = _converted(value, said_unit, unit)
            if converted is None or not math.isclose(summed, converted, rel_tol=1e-6):
                return False
    return True


def _written(value: float | None, low: float | None, high: float | None, unit: str) -> str:
    """A figure as read, whole: a value, a range or both, never rounded."""

    def number(x: float) -> str:
        return str(int(x)) if float(x).is_integer() else repr(float(x))

    bounds = ""
    if low is not None and high is not None:
        bounds = f"{number(low)}–{number(high)}"
    elif low is not None:
        bounds = f"≥ {number(low)}"
    elif high is not None:
        bounds = f"≤ {number(high)}"
    if value is None:
        return f"{bounds or 'inconnue'} {unit}"
    return f"{number(value)}{f' ({bounds})' if bounds else ''} {unit}"


def import_structured(conn: Connection, payload: dict[str, Any], sources: list[ReportSource], product_key: str,
                      zone: str, report_sha256: str, now: datetime) -> ImportReport:
    """A checked answer enters the map, in the caller's transaction. Each invalid item is refused alone."""
    work = _Import(conn, sources, product_key, zone, report_sha256, now)
    known = {s.id for s in known_sites(conn, zone)}
    for said in payload["sites"]:
        work.site(said, known)
    for number in dict.fromkeys(n for n, _, _ in work.named):  # once every entry of a site is known
        work.capacities_of(number, work.lines.get(number, []))
        for named, said, batch_id in work.named:
            if named == number:
                work.ensure_capacity_row(number, said, batch_id)
    # Once every site of the report exists: two that would take the same installation are both left unconfirmed.
    countries = {reader.COUNTRY for reader in READERS.values()}
    for number in sorted(work.created | work.seen):
        if conn.execute("SELECT country_iso2 FROM atlas_sites WHERE id = ?", (number,)).fetchone()[0] in countries:
            confirm_site(conn, number, now)
    work.world_total(payload["world_total"])
    work.sheet(payload)
    return work.report()
