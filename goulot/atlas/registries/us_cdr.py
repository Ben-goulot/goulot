"""The volumes American plants declare to the EPA (Chemical Data Reporting): the first figures of the map. No request
leaves for them: the user downloads the EPA's archive and unpacks it themself, and one of its files is read.

A figure is never invented, never counted twice, never given to the wrong plant. What the company keeps secret stays
unknown, and only the columns named here ever leave this module."""

from __future__ import annotations

import csv
import json
import math
import re
import statistics
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from goulot.atlas import checks, store
from goulot.atlas.names import same_company
from goulot.atlas.registries import RegistryError
from goulot.atlas.registries.us_epa import (
    RegistryFacility,
    company,
    country_of,
    fill_site,
    known_site,
    position_point,
    same_owner,
    site_head,
    site_in,
)
from goulot.atlas.text import one_line
from goulot.atlas.units import UNITS
from goulot.atlas.zones import zone_of
from goulot.chain.geo import load_borders
from goulot.chain.leadtimes import great_circle_km
from goulot.db.connection import Database

SOURCE_ID = "epa_cdr"  # in config/atlas.yaml
FILE_END = "manufacture-import information.csv"  # the three other files are not read: national totals include imports
EXPECTED = "sources/cdr-2024"
MAX_FILE_BYTES = 200 * 1024 * 1024
TEXT_CHARS = 200
TONNES_PER_POUND = UNITS["lb/y"][1]
UNIT = "t/y"
WITHHELD = "CBI"  # what the file writes for what a company keeps to itself
MAKES = frozenset({"manufacture", "both"})
TOWN_KM = 25  # the plants of a town further than this from their middle do not say where it is
POUNDS = re.compile(r"[0-9]{1,3}(,[0-9]{3}){0,5}|[0-9]{1,18}")  # « 2,711,205,217 »
YEAR_COLUMN = re.compile(r"([0-9]{4}) DOMESTIC PV")
COLUMNS = ("CHEMICAL ID", "STANDARDIZED PARENT COMPANY NAME", "DOMESTIC PARENT COMPANY NAME", "SITE NAME",
           "SITE CITY", "SITE STATE", "SITE LATITUDE", "SITE LONGITUDE", "EPA-TSCA PROGRAM ID",
           "EPA FACILITY REGISTRY ID", "ACTIVITY")
ZIPPED = ("Volumes américains : archive encore compressée dans « sources » : double-cliquez l'archive pour la "
          "décompresser. L'import continue sans eux.")


@dataclass(frozen=True, kw_only=True)
class RegistryVolume:
    """What one plant says of one substance for the year, its rows added up."""

    registry_id: str
    frs_id: str | None
    name: str
    parent: str | None  # the domestic parent
    group: str | None
    city: str
    state: str
    lat: float | None
    lon: float | None
    precision: str
    pounds: int | None  # None: kept secret
    year: int
    masked: bool  # some or all of it is secret: with `pounds`, those are a minimum


@dataclass(frozen=True)
class CdrFile:
    year: int
    volumes: dict[str, tuple[RegistryVolume, ...]]  # by CAS number
    secret: int = 0  # rows of a plant kept secret: it cannot be placed
    unreadable: int = 0
    # (state, town) -> program number -> position, of every plant of the file, whatever it makes
    towns: dict[tuple[str, str], dict[str, tuple[float, float]]] = field(default_factory=dict)


@dataclass(frozen=True)
class CdrReport:
    folder: int  # the reporting cycle, from the folder's name
    year: int  # of the figures, from the file's header
    products: int = 0
    plants: int = 0
    published: int = 0  # plants with a figure
    created: int = 0
    secret: int = 0
    unreadable: int = 0
    other_source: int = 0  # figures another source already gave


# --- the folder and its file --------------------------------------------------------------------------------
def _unreadable(reason: str) -> RegistryError:
    return RegistryError(f"Volumes américains : fichier non reconnu ({reason}), l'import continue sans eux.")


def _left_zipped(path: Path) -> bool:
    """The EPA's archive as it came. Another archive of the folder is nobody's business."""
    return path.suffix.lower() == ".zip" and "cdr" in path.name.lower()


def _cdr_folder(atlas_dir: Path) -> tuple[int, Path]:
    """The most recent `sources/cdr-<year>`."""
    sources = atlas_dir / "sources"
    found = sorted((int(named[1]), path) for path in sources.glob("cdr-*")
                   if (named := re.fullmatch("cdr-([0-9]{4})", path.name)) and path.is_dir())
    if found:
        return found[-1]
    if any(map(_left_zipped, sources.glob("*"))):
        raise RegistryError(ZIPPED)
    raise RegistryError(f"Volumes américains : dossier « {EXPECTED} » absent, l'import continue sans eux.")


def _data_file(folder: Path) -> Path:
    """Its place in the folder does not matter: unpacking an archive may add a folder of its own."""
    found = [path for path in folder.rglob("*") if path.name.lower().endswith(FILE_END)
             and not path.name.startswith(".") and path.is_file()]
    if len(found) == 1:
        if found[0].stat().st_size > MAX_FILE_BYTES:
            raise _unreadable("fichier trop gros")
        return found[0]
    if found:
        raise _unreadable("plusieurs fichiers « Manufacture-Import Information.csv »")
    if any(map(_left_zipped, [*folder.rglob("*"), *folder.parent.glob("*")])):
        raise RegistryError(ZIPPED)
    raise _unreadable("fichier « Manufacture-Import Information.csv » absent")


def _rows(path: Path) -> Iterator[list[str]]:
    """The rows one by one, the header first. A comma-separated text in cp1252 (en dashes)."""
    try:
        with path.open(encoding="cp1252", errors="replace", newline="") as handle:
            yield from csv.reader(handle)
    except (OSError, csv.Error):
        raise _unreadable("lecture impossible") from None


def _text(value: str) -> str:
    """"" for what the company keeps secret."""
    text = one_line(value, TEXT_CHARS)
    return "" if text.upper() == WITHHELD else text


def _decimals(text: str) -> int:
    return len(text.strip().partition(".")[2])


def _coordinate(text: str) -> float | None:
    return float(text) if re.fullmatch(r"-?[0-9]{1,3}(\.[0-9]+)?", text.strip()) else None


def _plant(cell: dict[str, str]) -> RegistryVolume | None:
    """The plant of a row, without its figure; None when the row does not name one."""
    number, name = _text(cell["EPA-TSCA PROGRAM ID"]), _text(cell["SITE NAME"])
    state = _text(cell["SITE STATE"]).upper()
    if not (number and name and re.fullmatch("[A-Z]{2}", state)):
        return None
    standard = company(_text(cell["STANDARDIZED PARENT COMPANY NAME"]))
    domestic = company(_text(cell["DOMESTIC PARENT COMPANY NAME"]))
    latitude, longitude = cell["SITE LATITUDE"], cell["SITE LONGITUDE"]
    point = position_point(_coordinate(latitude), _coordinate(longitude), state)  # latitude 0.0: unknown
    precision = "region"
    if point:
        precision = "exact" if min(_decimals(latitude), _decimals(longitude)) >= 3 else "city"
    return RegistryVolume(
        registry_id=number, frs_id=_text(cell["EPA FACILITY REGISTRY ID"]) or None, name=name,
        parent=domestic or standard, group=standard or domestic, city=_text(cell["SITE CITY"]).title(), state=state,
        lat=point[0] if point else None, lon=point[1] if point else None, precision=precision, pounds=None, year=0,
        masked=False)


def read_cdr(folder: Path, cas: Collection[str]) -> CdrFile:
    """The volumes of the plants that make one of these substances. The file is read once, row by row, for all of
    them."""
    rows = _rows(_data_file(folder))
    header = next(rows, [])
    for column in COLUMNS:
        if header.count(column) != 1:
            raise _unreadable(f"colonne « {column} » absente ou en double")
    years = [(name, found[1]) for name in header if (found := YEAR_COLUMN.fullmatch(name))]
    if len(years) != 1:
        raise _unreadable("il faut une seule colonne « année DOMESTIC PV »")
    [(volume_column, year)] = years
    at = {column: header.index(column) for column in (*COLUMNS, volume_column)}
    wanted = set(cas)
    plants: dict[str, RegistryVolume] = {}
    figures: dict[tuple[str, str], tuple[int | None, bool]] = {}  # (CAS, plant) -> pounds, secret
    secret = unreadable = 0
    towns: dict[tuple[str, str], dict[str, tuple[float, float]]] = {}
    positioned: set[str] = set()
    for row in rows:
        if len(row) == len(header) and row[at["EPA-TSCA PROGRAM ID"]] not in positioned:
            anyone = _plant({column: row[index] for column, index in at.items()})
            if anyone and anyone.lat is not None and anyone.lon is not None and (town := checks.town_key(anyone.city)):
                towns.setdefault((anyone.state, town), {})[anyone.registry_id] = (anyone.lat, anyone.lon)
                positioned.add(row[at["EPA-TSCA PROGRAM ID"]])
        substance = row[at["CHEMICAL ID"]].strip() if len(row) > at["CHEMICAL ID"] else ""
        if substance not in wanted:
            continue
        if len(row) != len(header):
            unreadable += 1
            continue
        cell = {column: row[index] for column, index in at.items()}
        volume = cell[volume_column].strip()
        pounds: int | None = None
        if volume.upper() == WITHHELD:
            if cell["ACTIVITY"].strip().lower() not in MAKES:
                continue  # it imports
        elif not volume:
            continue  # nothing made that year
        elif not POUNDS.fullmatch(volume):
            unreadable += 1
            continue
        elif not (pounds := int(volume.replace(",", ""))):
            continue
        plant = _plant(cell)
        if plant is None:
            secret += 1
            continue
        plants.setdefault(plant.registry_id, plant)
        total, masked = figures.get((substance, plant.registry_id), (None, False))
        if pounds is None:
            masked = True
        else:
            total = (total or 0) + pounds
        figures[substance, plant.registry_id] = (total, masked)
    volumes: dict[str, list[RegistryVolume]] = {}
    for (substance, number), (total, masked) in figures.items():
        volumes.setdefault(substance, []).append(
            replace(plants[number], pounds=total, masked=masked, year=int(year)))
    by_substance = {substance: tuple(found) for substance, found in volumes.items()}
    return CdrFile(int(year), by_substance, secret, unreadable, towns)


# --- finding each plant among the known sites -----------------------------------------------------------------
@dataclass
class _Plant:
    facts: RegistryVolume  # its names and place, the same for all its substances
    facility: RegistryFacility  # the same, as the registries' shared writing reads it
    outside: bool  # a position outside its country, left out
    products: set[str] = field(default_factory=set)
    published: bool = False


def _outside(state: str, lat: float, lon: float, borders: list[dict[str, Any]] | None) -> bool:
    """Whether the checks would find the point outside the country."""
    view = checks.SiteView(id=0, country_iso2=country_of(state))
    return bool(borders) and checks.position_issue(view, lat, lon, borders or []) is not None


def _town_middle(read: CdrFile, plant: RegistryVolume,
                 borders: list[dict[str, Any]] | None) -> tuple[float, float] | None:
    """Where the file itself puts the plant's town: the middle of its other plants, when all of them are close."""
    town = read.towns.get((plant.state, checks.town_key(plant.city)), {})
    others = [at for number, at in town.items()
              if number != plant.registry_id and not _outside(plant.state, *at, borders)]
    if not others:
        return None
    lat, lon = (round(statistics.median(axis), 5) for axis in zip(*others, strict=True))
    return (lat, lon) if all(great_circle_km(lat, lon, *at) <= TOWN_KM for at in others) else None


def _facility(volume: RegistryVolume, borders: list[dict[str, Any]] | None) -> tuple[RegistryFacility, bool]:
    url = str(store.map_source(SOURCE_ID)["url"])
    lat, lon, precision, outside = volume.lat, volume.lon, volume.precision, False
    if lat is not None and lon is not None and _outside(volume.state, lat, lon, borders):
        lat, lon, precision, outside = None, None, "region", True
    return RegistryFacility(
        registry="cdr", registry_id=volume.registry_id, frs_id=volume.frs_id, name=volume.name, parent=volume.parent,
        foreign_parent=volume.group, city=volume.city, state=volume.state, lat=lat, lon=lon, precision=precision,
        gap_km=None, closed=False, url=url), outside


def _same_owner(plant: _Plant, site: checks.SiteView) -> bool:
    mine = (plant.facts.parent, plant.facts.group, plant.facts.name)
    return same_owner(mine, (site.operator, site.group, site.name), site.country_iso2)


def _named_alike(plant: _Plant, site: checks.SiteView) -> bool:
    """Both registries name a plant by its company: the same one in the two plant names, close by and with a product
    in common, even when the owners are written differently. For this matching only, never for the checks."""
    return (site.kind != "field" and bool(plant.products & site.products)
            and _km(plant, site) < checks.DUPLICATE_KM
            and same_company(plant.facility.name, site.name, site.country_iso2))


def _view(plant: _Plant) -> checks.SiteView:
    """The plant as the checks would read it. Without its numbers: the facility number was looked at before, and two
    companies may share it."""
    at = plant.facility
    return checks.SiteView(
        id=0, name=at.name, operator=at.parent or at.name, group=at.foreign_parent or at.parent,
        country_iso2=country_of(at.state), city=at.city, lat=at.lat, lon=at.lon, precision=at.precision,
        products=frozenset(plant.products))


def _km(plant: _Plant, site: checks.SiteView) -> float:
    """Infinite when either has no position."""
    lat, lon = plant.facility.lat, plant.facility.lon
    if lat is None or lon is None or site.lat is None or site.lon is None:
        return math.inf
    return great_circle_km(lat, lon, site.lat, site.lon)


def _match(conn: Connection, plants: dict[str, _Plant]) -> dict[str, int]:
    """Program number -> known site, decided for the whole file before anything is written: by that number, then by
    the facility number, then as the one probable duplicate. A site receives one program number only."""
    order = sorted(plants)
    found = {number: site for number in order if (site := known_site(conn, number, "cdr")) is not None}
    taken: set[int] = set()  # the sites that have a program number already
    facility_numbers: dict[int, set[str]] = {}  # of a kept site and of those merged into it
    for row in conn.execute("SELECT id, registry_ids_json FROM atlas_sites"):
        ids = json.loads(row["registry_ids_json"])
        if "cdr" in ids:
            taken.add(site_head(conn, row["id"]))
        if "frs" in ids:
            facility_numbers.setdefault(site_head(conn, row["id"]), set()).add(ids["frs"])
    free = {view.id: view for view, _ in checks.read_sites(conn) if view.id not in taken}

    def give(number: str, site_id: int) -> None:
        found[number] = site_id
        del free[site_id]

    shared: dict[tuple[str, str], list[str]] = {}
    for number in order:
        frs = plants[number].facility.frs_id
        if number not in found and frs:
            shared.setdefault((country_of(plants[number].facility.state), frs), []).append(number)
    for (country, frs), asking in shared.items():
        def under(country: str = country, frs: str = frs) -> list[checks.SiteView]:
            return [v for v in free.values() if v.country_iso2 == country and frs in facility_numbers.get(v.id, ())]

        for number in asking:
            if owned := [v for v in under() if _same_owner(plants[number], v)]:
                give(number, owned[0].id)
        left = [number for number in asking if number not in found]
        # Alone to ask, it takes the first one; several strangers, and nothing tells whose site it is.
        if len(left) == 1 and (sites := under()):
            give(left[0], sites[0].id)
    claims: dict[int, list[str]] = {}  # site -> the numbers that have it as their only probable duplicate
    for number in order:
        if number in found:
            continue
        mine = _view(plants[number])
        alike = [v for v in free.values() if v.country_iso2 == mine.country_iso2
                 and (checks.duplicate_reason(mine, v) or _named_alike(plants[number], v))]
        if len(alike) == 1:
            claims.setdefault(alike[0].id, []).append(number)
    for site_id, asking in claims.items():  # the nearest takes it, then the order of the numbers
        claimed = free[site_id]
        give(min(asking, key=lambda number: (_km(plants[number], claimed), number)), site_id)
    return found


# --- import -----------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Product:
    key: str
    cas: str
    form: str  # "h3po4" when the figure, the weight of the substance, is a form of its own


@dataclass
class _Tally:
    plants: set[int] = field(default_factory=set)
    published: set[int] = field(default_factory=set)
    created: set[int] = field(default_factory=set)
    other_source: int = 0


def _products(db: Database) -> list[_Product]:
    with db.connect() as conn:
        rows = conn.execute("SELECT key, form_factors_json, registries_json FROM atlas_products "
                            "ORDER BY priority, key").fetchall()
    return [_Product(row["key"], cas, "h3po4" if "h3po4" in json.loads(row["form_factors_json"]) else "")
            for row in rows if (cas := json.loads(row["registries_json"]).get("cdr"))]


def _batch(conn: Connection, product: _Product, plant: _Plant, now: datetime) -> int:
    zone = zone_of(country_of(plant.facility.state))
    return store.batch_for(conn, kind="registry", origin="registry", product_key=product.key, zone=zone,
                           report_sha256=None, now=now)


def _read_source(conn: Connection, now: datetime) -> int:
    source = store.map_source(SOURCE_ID)
    return store.add_source(conn, source["url"], source["publisher"], now.date().isoformat())


def _add_site(conn: Connection, product: _Product, plant: _Plant, now: datetime) -> int:
    batch_id = _batch(conn, product, plant, now)
    site = site_in(plant.facility, "high" if plant.published else "medium")
    site_id = store.add_site(conn, site, [_read_source(conn, now)], batch_id, now)
    if plant.outside:
        notes = [{"code": "position", "detail": "position du registre hors du pays, non gardée"}]
        conn.execute("UPDATE atlas_sites SET issues_json = ? WHERE id = ?",
                     (json.dumps(notes, ensure_ascii=False), site_id))
    return site_id


def _add_amount(conn: Connection, product: _Product, plant: _Plant, site_id: int, said: list[RegistryVolume],
                now: datetime, tally: _Tally) -> None:
    """One production row per site, product, year and form. A figure of this file corrects its own row in place; one
    another source gave stays alone. A secret volume only says that the site makes the product."""
    figures = [volume.pounds for volume in said if volume.pounds is not None]
    year, value, low = said[0].year, None, None
    confidence = "high" if figures else "medium"
    if not figures:
        if conn.execute("SELECT 1 FROM atlas_capacities WHERE site_id = ? AND product_key = ? AND basis <> 'planned'",
                        (site_id, product.key)).fetchone():
            return
    else:
        tonnes = round(sum(figures) * TONNES_PER_POUND, 1)
        value, low = (None, tonnes) if any(volume.masked for volume in said) else (tonnes, None)
        alike = conn.execute(
            "SELECT c.id, c.value, c.value_low, c.value_high, s.url FROM atlas_capacities c "
            "JOIN atlas_sources s ON s.id = c.source_id WHERE c.site_id = ? AND c.product_key = ? AND c.year = ? "
            "AND c.form = ? AND c.basis = 'production'", (site_id, product.key, year, product.form)).fetchall()
        for row in alike:
            if row["url"] != plant.facility.url:
                continue
            if (row["value"], row["value_low"]) != (value, low):
                conn.execute(
                    "UPDATE atlas_capacities SET value = ?, value_low = ?, value_high = NULL, source_id = ?, "
                    "confidence = ?, check_state = 'pending', recorded_at = ? WHERE id = ?",
                    (value, low, _read_source(conn, now), confidence, store.timestamp(now), row["id"]))
            return
        if any((row["value"], row["value_low"], row["value_high"]) != (None, None, None) for row in alike):
            tally.other_source += 1
            return
    store.add_capacity(conn, store.CapacityIn(
        site_id=site_id, product_key=product.key, value=value, value_low=low, unit=UNIT, form=product.form, year=year,
        basis="production", source_id=_read_source(conn, now), confidence=confidence),
        _batch(conn, product, plant, now), now)


def import_cdr(db: Database, atlas_dir: Path, now: datetime) -> CdrReport | None:
    """The file is read whole, outside any transaction, then written in one transaction per product. None: no
    product of the map is followed by the CDR."""
    products = _products(db)
    if not products:
        return None
    cycle, folder = _cdr_folder(atlas_dir)
    read = read_cdr(folder, {product.cas for product in products})
    borders = load_borders()
    plants: dict[str, _Plant] = {}
    for product in products:
        for volume in read.volumes.get(product.cas, ()):
            plant = plants.get(volume.registry_id)
            if plant is None:
                plant = plants[volume.registry_id] = _Plant(volume, *_facility(volume, borders))
            plant.products.add(product.key)
            plant.published |= volume.pounds is not None
    for plant in plants.values():
        if plant.facility.lat is None and (middle := _town_middle(read, plant.facts, borders)):
            plant.facility = replace(plant.facility, lat=middle[0], lon=middle[1], precision="city")
    with db.connect() as conn:
        found = _match(conn, plants)
    tally, listed = _Tally(), 0
    for product in products:
        volumes = read.volumes.get(product.cas, ())
        if not volumes:
            continue
        listed += 1
        with db.transaction() as conn:
            sites: dict[int, list[RegistryVolume]] = {}  # two numbers of merged sites add up on the one kept
            owners: dict[int, _Plant] = {}
            for volume in volumes:
                plant = plants[volume.registry_id]
                site_id = found.get(volume.registry_id)
                if site_id is None:
                    site_id = found[volume.registry_id] = _add_site(conn, product, plant, now)
                    tally.created.add(site_id)
                else:
                    fill_site(conn, site_id, plant.facility, now)
                sites.setdefault(site_id, []).append(volume)
                owners.setdefault(site_id, plant)
            for site_id, said in sites.items():
                tally.plants.add(site_id)
                if any(volume.pounds is not None for volume in said):
                    tally.published.add(site_id)
                _add_amount(conn, product, owners[site_id], site_id, said, now, tally)
    return CdrReport(cycle, read.year, listed, len(tally.plants), len(tally.published), len(tally.created),
                     read.secret, read.unreadable, tally.other_source)
