"""American plants, from the EPA's Toxics Release Inventory (TRI): no AI, no key.

A first address lists the yearly forms filed for a substance and says whether the plant makes it; a second one gives
where a plant is. The answers also hold names, phones, e-mails and signatures of contacts: only the columns read here
ever leave this module."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from sqlite3 import Connection
from typing import Any
from urllib.parse import quote

import httpx2

from goulot.atlas import store
from goulot.atlas.registries import ImportReport, RegistryError
from goulot.atlas.zones import zone_of
from goulot.chain.leadtimes import great_circle_km
from goulot.collect.identity import degrees
from goulot.db.connection import Database
from goulot.net.client import fetch

PUBLISHER = "US EPA, Toxics Release Inventory"
FORMS_OF_YEAR = ("https://data.epa.gov/dmapservice/tri.tri_reporting_form/tri_chem_id/equals/{chemical}"
                 "/and/reporting_year/equals/{year}/join/tri.tri_chem_activity/")
FACILITY = "https://data.epa.gov/efservice/tri_facility/tri_facility_id/{facility}/JSON"
PAGE_ROWS = 300
MAX_PAGES = 20
MAX_BYTES = 5_000_000  # a full page is about 1 MB
PAUSE_S = 0.2
YEARS_TRIED = 3
TEXT_CHARS = 200
FORM_COLUMNS = ("doc_ctrl_num", "tri_facility_id", "active_status", "produce", "used_processed", "sale_distribution")
OWN_COUNTRIES = frozenset({"PR", "VI", "GU", "MP", "AS"})  # countries of their own on the map
EAST_OF_GREENWICH = frozenset({"GU", "MP"})  # the registry writes every other longitude without its western sign
EXACT_UP_TO_M = 1000
FAR_APART_KM = 5


@dataclass(frozen=True)
class TriProducer:
    registry_id: str
    for_sale: bool  # sold, as opposed to made for the plant's own use only
    url: str  # the page that named it


@dataclass(frozen=True)
class TriAnswer:
    year: int
    forms: int
    producers: tuple[TriProducer, ...]
    incomplete: bool  # pages that overlap: rows may be missing


@dataclass(frozen=True)
class RegistryFacility:
    registry: str
    registry_id: str
    frs_id: str | None
    name: str
    parent: str | None
    foreign_parent: str | None
    city: str
    state: str
    lat: float | None
    lon: float | None
    precision: str
    gap_km: float | None  # set when the registry's two positions are far apart
    closed: bool
    url: str


class _NoRecord(RegistryError):
    """One facility without a usable record: it alone is left out."""


def _get(http: httpx2.Client, url: str) -> list[dict[str, Any]]:
    time.sleep(PAUSE_S)
    try:
        result = fetch(http, url, max_bytes=MAX_BYTES)
    except httpx2.HTTPError as exc:
        raise RegistryError(f"registre américain injoignable ({type(exc).__name__})") from None
    if result.status != 200:
        raise RegistryError(f"refus du registre américain (HTTP {result.status})")
    if result.content.startswith(b"PK"):  # whatever the content type says, never opened
        raise RegistryError("le registre américain a envoyé une archive au lieu des données")
    try:
        data = json.loads(result.content)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise RegistryError("réponse illisible du registre américain")
    return data


def fetch_tri_producers(http: httpx2.Client, tri_chemical_id: str, year: int) -> TriAnswer:
    """The facilities that declared making the substance that year, and not only as a by-product or an impurity: a
    power plant « manufactures » hydrochloric acid in its smoke without producing any."""
    address = FORMS_OF_YEAR.format(chemical=quote(tri_chemical_id, safe=""), year=year)
    documents: set[str] = set()
    found: dict[str, TriProducer] = {}
    forms, incomplete = 0, False
    for page in range(MAX_PAGES):
        url = f"{address}{page * PAGE_ROWS + 1}:{(page + 1) * PAGE_ROWS}/json"
        rows = _get(http, url)
        for row in rows:
            if not all(column in row for column in FORM_COLUMNS):
                raise RegistryError("réponse illisible du registre américain")
            document = row["doc_ctrl_num"]
            if document is not None:
                if str(document) in documents:
                    incomplete = True
                    continue
                documents.add(str(document))
            forms += 1
            facility = _text(row["tri_facility_id"])
            for_sale = row["sale_distribution"] == "1"  # the flags are text: "0" is not false for Python
            if not (facility and row["active_status"] == "1" and row["produce"] == "1"
                    and (for_sale or row["used_processed"] == "1")):
                continue
            if facility not in found or (for_sale and not found[facility].for_sale):
                found[facility] = TriProducer(facility, for_sale, url)
        if len(rows) < PAGE_ROWS:
            return TriAnswer(year, forms, tuple(found.values()), incomplete)
    raise RegistryError("le registre américain renvoie trop de pages")


def _text(value: object) -> str:
    """One printable line; a source's text is data, shown as text."""
    if value is None:
        return ""
    return "".join(c for c in " ".join(str(value).split()) if c.isprintable())[:TEXT_CHARS]


def _company(value: object) -> str | None:
    text = _text(value)
    return None if text in ("", "NA") else text


def _number(value: object) -> float | None:
    try:
        number = float(str(value))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _point(lat: float | None, lon: float | None, state: str) -> tuple[float, float] | None:
    """None for a position the registry does not give, or out of range."""
    if not lat or not lon:
        return None
    if state not in EAST_OF_GREENWICH:
        lon = -abs(lon)
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def _position(row: dict[str, Any], state: str) -> tuple[float | None, float | None, str, float | None]:
    """The registry's preferred position, else its degrees, minutes and seconds. Never the town's name: the list of
    towns knows no state."""
    preferred = _point(_number(row.get("pref_latitude")), _number(row.get("pref_longitude")), state)
    declared = _point(degrees(row.get("fac_latitude")), degrees(row.get("fac_longitude")), state)
    if preferred is None:
        return (*declared, "exact", None) if declared else (None, None, "region", None)
    if declared is not None:
        gap = great_circle_km(*preferred, *declared)
        if gap > FAR_APART_KM:
            return (*preferred, "city", gap)
    accuracy = _number(row.get("pref_accuracy"))
    return (*preferred, "exact" if accuracy is not None and accuracy <= EXACT_UP_TO_M else "city", None)


def fetch_facility(http: httpx2.Client, registry_id: str) -> RegistryFacility:
    url = FACILITY.format(facility=quote(registry_id, safe=""))
    rows = _get(http, url)
    row = rows[0] if rows else {}
    name, state = _text(row.get("facility_name")), _text(row.get("state_abbr")).upper()
    if _text(row.get("tri_facility_id")) != registry_id or not name or not re.fullmatch("[A-Z]{2}", state):
        raise _NoRecord(f"fiche absente ou illisible pour l'installation {_text(registry_id)}")
    lat, lon, precision, gap_km = _position(row, state)
    return RegistryFacility(
        registry="tri", registry_id=registry_id, frs_id=_text(row.get("epa_registry_id")) or None, name=name,
        parent=_company(row.get("standardized_parent_company")),
        foreign_parent=_company(row.get("standardized_foreign_parent_company")),
        city=_text(row.get("city_name")).title(), state=state, lat=lat, lon=lon, precision=precision, gap_km=gap_km,
        closed=str(row.get("fac_closed_ind")) == "1", url=url)


# --- import -----------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Product:
    key: str
    name: str
    unit: str
    form: str
    chemical: str


class _Tally:
    """Sites are counted once a run, whatever the number of their products."""

    def __init__(self) -> None:
        self.created: set[int] = set()
        self.completed: set[int] = set()
        self.seen: set[int] = set()
        self.gone: set[int] = set()
        self.rejected: set[str] = set()
        self.capacities = 0
        self.errors: list[str] = []

    def report(self) -> ImportReport:
        completed = self.completed - self.created
        return ImportReport(
            created=len(self.created), completed=len(completed),
            unchanged=len(self.seen - completed - self.created), capacities=self.capacities,
            rejected=len(self.rejected), gone=len(self.gone), errors=tuple(self.errors))


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n > 1 else ''}"


def _products(db: Database) -> list[_Product]:
    with db.connect() as conn:
        rows = conn.execute("SELECT key, names_json, unit, form, registries_json FROM atlas_products "
                            "ORDER BY priority, key").fetchall()
    products = []
    for row in rows:
        chemical = json.loads(row["registries_json"]).get("tri")
        if chemical:
            name = json.loads(row["names_json"]).get("fr", row["key"])
            products.append(_Product(row["key"], name[:1].upper() + name[1:], row["unit"], row["form"], chemical))
    return products


def _latest_answer(http: httpx2.Client, chemical: str, now: datetime) -> TriAnswer:
    """The EPA completes a year in October of the next one. No form at all is never « no plant »."""
    newest = now.year - (1 if now.month >= 11 else 2)
    for year in range(newest, newest - YEARS_TRIED, -1):
        answer = fetch_tri_producers(http, chemical, year)
        if answer.forms:
            return answer
    raise RegistryError(f"aucune déclaration pour les années {newest - YEARS_TRIED + 1} à {newest}")


def _known_site(conn: Connection, tri: str) -> int | None:
    """The site of that facility; a merged one stands for the site that was kept."""
    row = conn.execute("SELECT id, merged_into FROM atlas_sites WHERE json_extract(registry_ids_json, '$.tri') = ? "
                       "ORDER BY merged_into IS NOT NULL, id LIMIT 1", (tri,)).fetchone()
    followed: set[int] = set()
    while row and row["merged_into"] is not None and row["id"] not in followed:
        followed.add(row["id"])
        row = conn.execute("SELECT id, merged_into FROM atlas_sites WHERE id = ?", (row["merged_into"],)).fetchone()
    return int(row["id"]) if row else None


def _country(facility: RegistryFacility) -> str:
    return facility.state if facility.state in OWN_COUNTRIES else "US"


def _site(facility: RegistryFacility, confidence: str) -> store.SiteIn:
    operator = facility.parent or facility.name
    ids = {"tri": facility.registry_id, **({"frs": facility.frs_id} if facility.frs_id else {})}
    return store.SiteIn(
        kind="plant", name=facility.name, operator=operator, group_name=facility.foreign_parent or facility.parent,
        legal_names_json=json.dumps([facility.name], ensure_ascii=False), country_iso2=_country(facility),
        city=facility.city, province=facility.state, lat=facility.lat, lon=facility.lon,
        precision=facility.precision, status="closed" if facility.closed else "operating",
        registry_ids_json=json.dumps(ids, sort_keys=True), confidence=confidence)


def _issues(facility: RegistryFacility) -> str:
    if facility.gap_km is None:
        return "[]"
    detail = f"{round(facility.gap_km)} km entre les deux positions du registre"
    return json.dumps([{"code": "position", "detail": detail}], ensure_ascii=False)


def _fill(conn: Connection, site_id: int, facility: RegistryFacility) -> bool:
    """Only what the site lacks: a value already there, whoever gave it, stays."""
    old = conn.execute("SELECT * FROM atlas_sites WHERE id = ?", (site_id,)).fetchone()
    new = asdict(_site(facility, old["confidence"]))
    changes: dict[str, Any] = {column: new[column] for column in ("operator", "group_name", "city", "province")
                               if not old[column] and new[column]}
    if old["legal_names_json"] == "[]":
        changes["legal_names_json"] = new["legal_names_json"]
    if old["lat"] is None and old["lon"] is None and facility.lat is not None:
        changes |= {"lat": facility.lat, "lon": facility.lon, "precision": facility.precision}
        if old["issues_json"] == "[]" and facility.gap_km is not None:
            changes["issues_json"] = _issues(facility)
    ids = json.loads(old["registry_ids_json"])
    merged = {**json.loads(new["registry_ids_json"]), **ids}
    if merged != ids:
        changes["registry_ids_json"] = json.dumps(merged, sort_keys=True)
    if changes:
        columns = ", ".join(f"{column} = ?" for column in changes)  # names from this function only
        conn.execute(f"UPDATE atlas_sites SET {columns} WHERE id = ?",  # noqa: S608 # nosec B608
                     (*changes.values(), site_id))
    return bool(changes)


def _add_newer_source(conn: Connection, site_id: int, product: _Product, answer: TriAnswer, url: str,
                      now: datetime) -> bool:
    """A later reporting year confirms the site: its source joins it, once."""
    newest = conn.execute("SELECT MAX(year) FROM atlas_capacities WHERE site_id = ? AND product_key = ?",
                          (site_id, product.key)).fetchone()[0]
    if newest is None or answer.year <= newest:
        return False
    address = FORMS_OF_YEAR.format(chemical=quote(product.chemical, safe=""), year=answer.year)
    if conn.execute("SELECT 1 FROM atlas_site_sources l JOIN atlas_sources s ON s.id = l.source_id "
                    "WHERE l.site_id = ? AND instr(s.url, ?) = 1", (site_id, address)).fetchone():
        return False
    source_id = store.add_source(conn, url, PUBLISHER, now.date().isoformat())
    conn.execute("INSERT OR IGNORE INTO atlas_site_sources (site_id, source_id, recorded_at) VALUES (?, ?, ?)",
                 (site_id, source_id, store.timestamp(now)))
    return True


def _add_producer(conn: Connection, product: _Product, answer: TriAnswer, producer: TriProducer,
                  facility: RegistryFacility, now: datetime, tally: _Tally) -> None:
    read_on = now.date().isoformat()
    confidence = "high" if producer.for_sale else "medium"

    def batch() -> int:
        return store.batch_for(conn, kind="registry", origin="registry", product_key=product.key,
                               zone=zone_of(_country(facility)), report_sha256=None, now=now)

    site_id = _known_site(conn, producer.registry_id)
    if site_id is None:
        batch_id = batch()
        source_id = store.add_source(conn, facility.url, PUBLISHER, read_on)
        site_id = store.add_site(conn, _site(facility, confidence), [source_id], batch_id, now)
        conn.execute("UPDATE atlas_sites SET issues_json = ? WHERE id = ?", (_issues(facility), site_id))
        tally.created.add(site_id)
    else:
        tally.seen.add(site_id)
        if _fill(conn, site_id, facility):
            tally.completed.add(site_id)
        if conn.execute("SELECT 1 FROM atlas_capacities WHERE site_id = ? AND product_key = ?",
                        (site_id, product.key)).fetchone():
            if _add_newer_source(conn, site_id, product, answer, producer.url, now):
                tally.completed.add(site_id)
            return
        batch_id = batch()
        tally.completed.add(site_id)
    # A row without any value: « makes this product, capacity unknown ».
    source_id = store.add_source(conn, producer.url, PUBLISHER, read_on)
    store.add_capacity(conn, store.CapacityIn(
        site_id=site_id, product_key=product.key, unit=product.unit, form=product.form, year=answer.year,
        basis="capacity", source_id=source_id, confidence=confidence), batch_id, now)
    tally.capacities += 1


def _count_gone(conn: Connection, product: _Product, answer: TriAnswer, tally: _Tally) -> None:
    """Sites this registry once named for the product and no longer does: counted, never changed."""
    declared = {_known_site(conn, producer.registry_id) for producer in answer.producers}
    address = FORMS_OF_YEAR.partition("{chemical}")[0] + quote(product.chemical, safe="") + "/"
    named = conn.execute(
        "SELECT DISTINCT c.site_id FROM atlas_capacities c JOIN atlas_sources s ON s.id = c.source_id "
        "JOIN atlas_sites t ON t.id = c.site_id WHERE c.product_key = ? AND t.merged_into IS NULL "
        "AND instr(s.url, ?) = 1", (product.key, address))
    tally.gone |= {row[0] for row in named} - declared


def import_us(db: Database, http: httpx2.Client, now: datetime,
              progress: Callable[[str], None] = lambda line: None) -> ImportReport:
    """Network first, outside any transaction, then one transaction per product: an interruption keeps the finished
    products, and a product the registry does not answer for is left as it is."""
    # Asked once, whatever the number of its products; a text says why a record cannot be used.
    facilities: dict[str, RegistryFacility | str] = {}
    tally = _Tally()
    products = _products(db)
    if not products:
        progress("Aucun produit de la liste n'est suivi par le registre américain.")
    for product in products:
        try:
            answer = _latest_answer(http, product.chemical, now)
            for producer in answer.producers:
                if producer.registry_id not in facilities:
                    try:
                        facilities[producer.registry_id] = fetch_facility(http, producer.registry_id)
                    except _NoRecord as exc:
                        facilities[producer.registry_id] = str(exc)
        except RegistryError as exc:
            tally.errors.append(f"{product.name} : {exc}. Rien n'est modifié pour ce produit.")
            progress(tally.errors[-1])
            continue
        plants = len(answer.producers)
        progress(f"{product.name} : {_count(answer.forms, 'déclaration')}, {_count(plants, 'usine')} qui en "
                 f"fabrique{'nt' if plants > 1 else ''} ({answer.year})")
        with db.transaction() as conn:
            for producer in answer.producers:
                facility = facilities[producer.registry_id]
                if isinstance(facility, str):
                    tally.rejected.add(producer.registry_id)
                    tally.errors.append(f"{product.name} : {facility}, usine non ajoutée.")
                else:
                    _add_producer(conn, product, answer, producer, facility, now, tally)
            if answer.incomplete:  # a missing row would look like a plant that stopped
                tally.errors.append(f"{product.name} : liste peut-être incomplète (des pages du registre se "
                                    "recouvrent).")
            else:
                _count_gone(conn, product, answer, tally)
    return tally.report()
