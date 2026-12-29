"""American plants, from the EPA's Toxics Release Inventory (TRI): no AI, no key.

A first address lists the yearly forms filed for a substance and says whether the plant makes it; a second one gives
where a plant is. The answers also hold names, phones, e-mails and signatures of contacts: only the columns read here
ever leave this module."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import partial
from sqlite3 import Connection
from typing import Any
from urllib.parse import quote

import httpx2

from goulot.atlas import store
from goulot.atlas.names import same_company
from goulot.atlas.registries import ImportReport, RegistryError
from goulot.atlas.text import count, one_line
from goulot.atlas.zones import zone_of
from goulot.chain.leadtimes import great_circle_km
from goulot.collect.identity import degrees
from goulot.db.connection import Database
from goulot.net.client import fetch
from goulot.net.transport import OutboundBlocked, ResponseTooLarge

SOURCE_ID = "epa_tri"  # in config/atlas.yaml
SOURCE_IDS = {"tri": SOURCE_ID, "cdr": "epa_cdr"}  # the entry of each registry of plants
FORMS_OF_YEAR = ("https://data.epa.gov/dmapservice/tri.tri_reporting_form/tri_chem_id/equals/{chemical}"
                 "/and/reporting_year/equals/{year}/join/tri.tri_chem_activity/")
FACILITY = "https://data.epa.gov/efservice/tri_facility/tri_facility_id/{facility}/JSON"
PAGE_ROWS = 300
MAX_PAGES = 20
MAX_BYTES = 5_000_000  # a full page is about 1 MB
PAUSE_S = 0.2
RETRY_WAIT_S = 5.0  # before the second try of a request
MAX_FAILURES = 3  # requests in a row without an answer: the registry is left alone
SILENT = "Le registre américain ne répond plus : relancez la commande plus tard."
YEARS_TRIED = 3
TEXT_CHARS = 200
FORM_COLUMNS = ("doc_ctrl_num", "tri_facility_id", "active_status", "produce", "used_processed", "sale_distribution")
FACILITY_COLUMNS = ("tri_facility_id", "facility_name", "city_name", "state_abbr", "fac_closed_ind",
                    "epa_registry_id", "standardized_parent_company", "standardized_foreign_parent_company",
                    "pref_latitude", "pref_longitude", "pref_accuracy", "fac_latitude", "fac_longitude")
OWN_COUNTRIES = frozenset({"PR", "VI", "GU", "MP", "AS"})  # countries of their own on the map
EAST_OF_GREENWICH = frozenset({"GU", "MP"})  # the registry writes every other longitude without its western sign
SOUTH_OF_EQUATOR = frozenset({"AS"})  # and its latitude without the southern one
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


class _Unanswered(RegistryError):
    """A request that failed, after its second try when it had one."""

    after_answer = False  # earlier pages of the same list did answer


class _Silent(Exception):
    """Too many requests in a row without an answer."""


def _rows(content: bytes) -> list[dict[str, Any]]:
    if content.startswith(b"PK"):  # whatever the content type says, never opened
        raise _Unanswered("le registre américain a envoyé une archive au lieu des données")
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise _Unanswered("réponse illisible du registre américain")
    return data


def _get(http: httpx2.Client, url: str, *, missing_ok: bool = False) -> list[dict[str, Any]] | None:
    """The rows of an address; None, when `missing_ok`, for a page that does not exist. A timeout, a network
    failure, a 429 or a 5xx gets a second try; an address our own client refuses does not."""
    for second_try in (False, True):
        time.sleep(RETRY_WAIT_S if second_try else PAUSE_S)
        try:
            result = fetch(http, url, max_bytes=MAX_BYTES)
        except httpx2.HTTPError as exc:
            reason = f"registre américain injoignable ({type(exc).__name__})"
            passing = (isinstance(exc, httpx2.TransportError)
                       and not isinstance(exc, (OutboundBlocked, ResponseTooLarge)))
        else:
            if result.status == 200:
                return _rows(result.content)
            if result.status == 404 and missing_ok:
                return None
            reason = f"refus du registre américain (HTTP {result.status})"
            passing = result.status == 429 or result.status >= 500
        if not passing:
            break
    raise _Unanswered(reason)


def fetch_tri_producers(http: httpx2.Client, tri_chemical_id: str, year: int) -> TriAnswer:
    """The facilities that declared making the substance that year, and not only as a by-product or an impurity: a
    power plant « manufactures » an acid in its smoke without producing any."""
    address = FORMS_OF_YEAR.format(chemical=quote(tri_chemical_id, safe=""), year=year)
    documents: set[str] = set()
    found: dict[str, TriProducer] = {}
    forms, incomplete = 0, False
    for page in range(MAX_PAGES):
        url = f"{address}{page * PAGE_ROWS + 1}:{(page + 1) * PAGE_ROWS}/json"
        try:
            rows = _get(http, url, missing_ok=True)
        except _Unanswered as exc:
            exc.after_answer = page > 0
            raise
        if rows is None:  # nobody knows what the EPA answers past the last row: the list ends here, said if cut
            return TriAnswer(year, forms, tuple(found.values()), incomplete or page > 0)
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
            facility = one_line(row["tri_facility_id"], TEXT_CHARS)
            for_sale = row["sale_distribution"] == "1"  # the flags are text: "0" is not false for Python
            if not (facility and row["active_status"] == "1" and row["produce"] == "1"
                    and (for_sale or row["used_processed"] == "1")):
                continue
            if facility not in found or (for_sale and not found[facility].for_sale):
                found[facility] = TriProducer(facility, for_sale, url)
        if len(rows) < PAGE_ROWS:
            return TriAnswer(year, forms, tuple(found.values()), incomplete)
    raise RegistryError("le registre américain renvoie trop de pages")


def company(value: object) -> str | None:
    text = one_line(value, TEXT_CHARS)
    return None if text in ("", "NA") else text


def _number(value: object) -> float | None:
    try:
        number = float(str(value))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def position_point(lat: float | None, lon: float | None, state: str) -> tuple[float, float] | None:
    """None for a position the registry does not give, or out of range."""
    if not lat or not lon:
        return None
    if state not in EAST_OF_GREENWICH:
        lon = -abs(lon)
    if state in SOUTH_OF_EQUATOR:
        lat = -abs(lat)
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def _position(row: dict[str, Any], state: str) -> tuple[float | None, float | None, str, float | None]:
    """The registry's preferred position, else its degrees, minutes and seconds. Never the town's name: the list of
    towns knows no state."""
    preferred = position_point(_number(row.get("pref_latitude")), _number(row.get("pref_longitude")), state)
    declared = position_point(degrees(row.get("fac_latitude")), degrees(row.get("fac_longitude")), state)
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
    rows = _get(http, url) or []
    row = rows[0] if rows else {}
    name = one_line(row.get("facility_name"), TEXT_CHARS)
    state = one_line(row.get("state_abbr"), TEXT_CHARS).upper()
    if (not all(column in row for column in FACILITY_COLUMNS) or not name or not re.fullmatch("[A-Z]{2}", state)
            or one_line(row["tri_facility_id"], TEXT_CHARS) != registry_id):
        raise _NoRecord(f"fiche absente ou illisible pour l'installation {one_line(registry_id, TEXT_CHARS)}")
    lat, lon, precision, gap_km = _position(row, state)
    return RegistryFacility(
        registry="tri", registry_id=registry_id, frs_id=one_line(row["epa_registry_id"], TEXT_CHARS) or None, name=name,
        parent=company(row.get("standardized_parent_company")),
        foreign_parent=company(row.get("standardized_foreign_parent_company")),
        city=one_line(row["city_name"], TEXT_CHARS).title(), state=state, lat=lat, lon=lon, precision=precision,
        gap_km=gap_km, closed=str(row.get("fac_closed_ind")) == "1", url=url)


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


class _Streak:
    """Counts the requests in a row that got no answer."""

    def __init__(self) -> None:
        self.failed = 0

    def ask[T](self, request: Callable[[], T]) -> T:
        try:
            answer = request()
        except RegistryError as exc:
            if not isinstance(exc, _Unanswered):
                self.failed = 0
                raise
            self.failed = 1 if exc.after_answer else self.failed + 1
            if self.failed >= MAX_FAILURES:
                raise _Silent from None
            raise
        self.failed = 0
        return answer


def _substance(chemical: str) -> str:
    """What every address of the forms of that substance starts with."""
    return FORMS_OF_YEAR.partition("{chemical}")[0] + quote(chemical, safe="") + "/"


def _year_read(db: Database, chemical: str, now: datetime) -> int | None:
    """The newest reporting year of the substance the base already holds, from the addresses of its sources. An
    address without a year of four digits, or with one yet to come, says nothing."""
    address = _substance(chemical) + "and/reporting_year/equals/"
    with db.connect() as conn:
        urls = conn.execute("SELECT url FROM atlas_sources WHERE instr(url, ?) = 1", (address,)).fetchall()
    written = (url[len(address):].partition("/")[0] for (url,) in urls)
    return max((int(year) for year in written if re.fullmatch("[0-9]{4}", year) and int(year) <= now.year),
               default=None)


def _latest_answer(http: httpx2.Client, chemical: str, now: datetime, read: int | None,
                   streak: _Streak) -> TriAnswer:
    """The EPA completes a year in October of the next one. No form at all is never « no plant », and a year
    already read is never replaced by an older one."""
    newest = now.year - (1 if now.month >= 11 else 2)
    start = max(newest, read or newest)
    for year in range(start, start - YEARS_TRIED, -1):
        answer = streak.ask(partial(fetch_tri_producers, http, chemical, year))
        if answer.forms:
            return answer
        if year == read:
            raise RegistryError(f"aucune déclaration pour {year}, année déjà lue")
    raise RegistryError(f"aucune déclaration pour les années {start - YEARS_TRIED + 1} à {start}")


def site_head(conn: Connection, site_id: int) -> int:
    """A merged site stands for the site that was kept."""
    followed: set[int] = set()
    while site_id not in followed:
        followed.add(site_id)
        row = conn.execute("SELECT merged_into FROM atlas_sites WHERE id = ?", (site_id,)).fetchone()
        if row is None or row["merged_into"] is None:
            break
        site_id = int(row["merged_into"])
    return site_id


def known_site(conn: Connection, number: str, registry: str = "tri") -> int | None:
    """The site of that number in a registry (a key of `SOURCE_IDS`); a merged one stands for the site kept."""
    row = conn.execute("SELECT id FROM atlas_sites WHERE json_extract(registry_ids_json, '$.' || ?) = ? "
                       "ORDER BY merged_into IS NOT NULL, id LIMIT 1", (registry, number)).fetchone()
    return site_head(conn, int(row["id"])) if row else None


def country_of(state: str) -> str:
    return state if state in OWN_COUNTRIES else "US"


def same_owner(names: Sequence[str | None], others: Sequence[str | None], country_iso2: str) -> bool:
    """Whether one of the names a plant goes by is one of the other's company."""
    return any(same_company(a, b, country_iso2) for a in names for b in others)


def _site_under_facility_number(conn: Connection, facility: RegistryFacility) -> int | None:
    """For a plant whose TRI number no site has: the site of its country under the same facility number, without a
    TRI number of its own, the lowest of the same company. A facility number alone is not enough, even for a single
    site: two companies share one, and the checks then show the two as probable duplicates."""
    if not facility.frs_id:
        return None
    country = country_of(facility.state)
    heads = {site_head(conn, row["id"]) for row in conn.execute(
        "SELECT id FROM atlas_sites WHERE json_extract(registry_ids_json, '$.frs') = ?", (facility.frs_id,))}
    found = [conn.execute("SELECT * FROM atlas_sites WHERE id = ?", (head,)).fetchone() for head in sorted(heads)]
    free = [site for site in found
            if site["country_iso2"] == country and "tri" not in json.loads(site["registry_ids_json"])]
    mine = (facility.parent, facility.foreign_parent, facility.name)
    return next((int(site["id"]) for site in free
                 if same_owner(mine, (site["operator"], site["group_name"], site["name"]), country)), None)


def site_in(facility: RegistryFacility, confidence: str) -> store.SiteIn:
    operator = facility.parent or facility.name
    ids = {facility.registry: facility.registry_id, **({"frs": facility.frs_id} if facility.frs_id else {})}
    return store.SiteIn(
        kind="plant", name=facility.name, operator=operator, group_name=facility.foreign_parent or facility.parent,
        legal_names_json=json.dumps([facility.name], ensure_ascii=False), country_iso2=country_of(facility.state),
        city=facility.city, province=facility.state, lat=facility.lat, lon=facility.lon,
        precision=facility.precision, status="closed" if facility.closed else "operating",
        registry_ids_json=json.dumps(ids, sort_keys=True), confidence=confidence)


def _position_notes(facility: RegistryFacility) -> list[dict[str, str]]:
    if facility.gap_km is None:
        return []
    detail = f"{round(facility.gap_km)} km entre les deux positions du registre"
    return [{"code": "position", "detail": detail}]


def _publisher(registry: str = "tri") -> str:
    return str(store.map_source(SOURCE_IDS[registry])["publisher"])


def _link_source(conn: Connection, site_id: int, url: str, now: datetime, registry: str = "tri") -> None:
    """A source of the whole site, read today."""
    source_id = store.add_source(conn, url, _publisher(registry), now.date().isoformat())
    conn.execute("INSERT OR IGNORE INTO atlas_site_sources (site_id, source_id, recorded_at) VALUES (?, ?, ?)",
                 (site_id, source_id, store.timestamp(now)))


def fill_site(conn: Connection, site_id: int, facility: RegistryFacility, now: datetime) -> bool:
    """Only what the site lacks: a value already there, whoever gave it, stays. What enters brings the record as its
    source, with the day it was read."""
    old = conn.execute("SELECT * FROM atlas_sites WHERE id = ?", (site_id,)).fetchone()
    new = asdict(site_in(facility, old["confidence"]))
    changes: dict[str, Any] = {column: new[column] for column in ("operator", "group_name", "city", "province")
                               if not old[column] and new[column]}
    if old["legal_names_json"] == "[]":
        changes["legal_names_json"] = new["legal_names_json"]
    if old["lat"] is None and old["lon"] is None and facility.lat is not None:
        changes |= {"lat": facility.lat, "lon": facility.lon, "precision": facility.precision}
        notes = json.loads(old["issues_json"])  # several writers share this list
        if not any(note.get("code") == "position" for note in notes):
            changes["issues_json"] = json.dumps(notes + _position_notes(facility), ensure_ascii=False)
    ids = json.loads(old["registry_ids_json"])
    merged = {**json.loads(new["registry_ids_json"]), **ids}
    if merged != ids:
        changes["registry_ids_json"] = json.dumps(merged, sort_keys=True)
    if changes:
        columns = ", ".join(f"{column} = ?" for column in changes)  # names from this function only
        conn.execute(f"UPDATE atlas_sites SET {columns} WHERE id = ?",  # noqa: S608 # nosec B608
                     (*changes.values(), site_id))
        _link_source(conn, site_id, facility.url, now, facility.registry)
    return bool(changes)


def _registry_year(conn: Connection, site_id: int, product: _Product) -> int | None:
    """The newest reporting year of the registry's own rows for the product on the site."""
    newest = conn.execute(
        "SELECT MAX(c.year) FROM atlas_capacities c JOIN atlas_sources s ON s.id = c.source_id "
        "WHERE c.site_id = ? AND c.product_key = ? AND instr(s.url, ?) = 1",
        (site_id, product.key, _substance(product.chemical))).fetchone()[0]
    return None if newest is None else int(newest)


def _add_newer_source(conn: Connection, site_id: int, product: _Product, answer: TriAnswer, url: str,
                      now: datetime) -> bool:
    """A later reporting year confirms the site: its source joins it, once."""
    address = FORMS_OF_YEAR.format(chemical=quote(product.chemical, safe=""), year=answer.year)
    if conn.execute("SELECT 1 FROM atlas_site_sources l JOIN atlas_sources s ON s.id = l.source_id "
                    "WHERE l.site_id = ? AND instr(s.url, ?) = 1", (site_id, address)).fetchone():
        return False
    _link_source(conn, site_id, url, now)
    return True


def _add_producer(conn: Connection, product: _Product, answer: TriAnswer, producer: TriProducer,
                  facility: RegistryFacility, now: datetime, tally: _Tally) -> None:
    read_on = now.date().isoformat()
    confidence = "high" if producer.for_sale else "medium"

    def batch() -> int:
        return store.batch_for(conn, kind="registry", origin="registry", product_key=product.key,
                               zone=zone_of(country_of(facility.state)), report_sha256=None, now=now)

    site_id = known_site(conn, producer.registry_id)
    if site_id is None:  # the CDR may have written the plant already, under its facility number
        site_id = _site_under_facility_number(conn, facility)
    if site_id is None:
        batch_id = batch()
        source_id = store.add_source(conn, facility.url, _publisher(), read_on)
        site_id = store.add_site(conn, site_in(facility, confidence), [source_id], batch_id, now)
        conn.execute("UPDATE atlas_sites SET issues_json = ? WHERE id = ?",
                     (json.dumps(_position_notes(facility), ensure_ascii=False), site_id))
        tally.created.add(site_id)
    else:
        tally.seen.add(site_id)
        if fill_site(conn, site_id, facility, now):
            tally.completed.add(site_id)
        newest = _registry_year(conn, site_id, product)
        if newest is not None:  # without one, whatever others say of the product, the registry's row is still to add
            if answer.year > newest and _add_newer_source(conn, site_id, product, answer, producer.url, now):
                tally.completed.add(site_id)
            return
        batch_id = batch()
        tally.completed.add(site_id)
    # A row without any value: « makes this product, capacity unknown ».
    source_id = store.add_source(conn, producer.url, _publisher(), read_on)
    store.add_capacity(conn, store.CapacityIn(
        site_id=site_id, product_key=product.key, unit=product.unit, form=product.form, year=answer.year,
        basis="capacity", source_id=source_id, confidence=confidence), batch_id, now)
    tally.capacities += 1


def _count_gone(conn: Connection, product: _Product, answer: TriAnswer, tally: _Tally) -> None:
    """Sites this registry once named for the product and no longer does: counted, never changed."""
    declared = {known_site(conn, producer.registry_id) for producer in answer.producers}
    named = conn.execute(
        "SELECT DISTINCT c.site_id FROM atlas_capacities c JOIN atlas_sources s ON s.id = c.source_id "
        "JOIN atlas_sites t ON t.id = c.site_id WHERE c.product_key = ? AND t.merged_into IS NULL "
        "AND instr(s.url, ?) = 1", (product.key, _substance(product.chemical)))
    tally.gone |= {row[0] for row in named} - declared


def import_us(db: Database, http: httpx2.Client, now: datetime,
              progress: Callable[[str], None] = lambda line: None) -> ImportReport:
    """Network first, outside any transaction, then one transaction per product: an interruption keeps the finished
    products, and a product the registry does not answer for is left as it is."""
    # Asked once, whatever the number of its products; a text says why a record cannot be used.
    facilities: dict[str, RegistryFacility | str] = {}
    tally, streak = _Tally(), _Streak()
    products = _products(db)
    if not products:
        progress("Aucun produit de la liste n'est suivi par le registre américain.")
    for product in products:
        try:
            answer = _latest_answer(http, product.chemical, now, _year_read(db, product.chemical, now), streak)
            for producer in answer.producers:
                if producer.registry_id in facilities:
                    continue
                try:
                    facilities[producer.registry_id] = streak.ask(partial(fetch_facility, http, producer.registry_id))
                except _NoRecord as exc:
                    facilities[producer.registry_id] = str(exc)
                except _Unanswered as exc:
                    number = one_line(producer.registry_id, TEXT_CHARS)
                    facilities[producer.registry_id] = f"fiche sans réponse pour l'installation {number} ({exc})"
        except _Silent:
            tally.errors.append(SILENT)
            progress(SILENT)
            break
        except RegistryError as exc:
            tally.errors.append(f"{product.name} : {exc}. Rien n'est modifié pour ce produit.")
            progress(tally.errors[-1])
            continue
        plants = len(answer.producers)
        progress(f"{product.name} : {count(answer.forms, 'déclaration')}, {count(plants, 'usine')} qui en "
                 f"fabrique{'nt' if plants > 1 else ''} ({answer.year})")
        with db.transaction() as conn:
            for producer in answer.producers:
                facility = facilities[producer.registry_id]
                if isinstance(facility, str):
                    tally.rejected.add(producer.registry_id)
                    tally.errors.append(f"{product.name} : {facility}, usine laissée de côté.")
                else:
                    _add_producer(conn, product, answer, producer, facility, now, tally)
            if answer.incomplete:  # a missing row would look like a plant that stopped
                tally.errors.append(f"{product.name} : liste peut-être incomplète (des pages du registre se "
                                    "recouvrent ou manquent).")
            else:
                _count_gone(conn, product, answer, tally)
    return tally.report()
