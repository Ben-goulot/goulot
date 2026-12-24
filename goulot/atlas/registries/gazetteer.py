"""Registries that say « this company runs an installation here, in this activity », and nothing about what it makes
(Canada, Australia). Their rows are a private directory, `atlas_installations`: it confirms sites that other imports
created and places them exactly, and never creates one. A new registry is one more module like `ca_npri`."""

from __future__ import annotations

import csv
import io
import json
import math
from dataclasses import astuple, dataclass, fields
from datetime import datetime
from sqlite3 import Connection, Row
from types import ModuleType

import httpx2

from goulot.atlas import store
from goulot.atlas.names import same_company
from goulot.atlas.registries import RegistryError, au_npi, ca_npri
from goulot.atlas.text import one_line
from goulot.chain.leadtimes import great_circle_km
from goulot.collect.base import fold
from goulot.collect.sitematch import company_words
from goulot.db.connection import Database
from goulot.net.client import fetch
from goulot.net.transport import ResponseTooLarge

READERS: dict[str, ModuleType] = {reader.REGISTRY: reader for reader in (ca_npri, au_npi)}
REGISTRY_KEYS = ("npri", "npi", "eu")  # those of the table, as written in a site's registry numbers
TEXT_CHARS = 200
EXACT_SITE_KM = 5
CITY_SITE_KM = 30


@dataclass(frozen=True)
class Installation:
    """A row of `atlas_installations`."""

    registry: str
    registry_id: str
    name: str
    operator: str
    country_iso2: str
    city: str
    province: str
    lat: float
    lon: float
    activity_code: str
    activity_label: str
    last_year: int
    source_id: int


@dataclass(frozen=True)
class GazetteerReport:
    read: int  # rows of the file
    kept: int  # installations of the activities followed, still reporting
    unreadable: int  # rows without an identifier or a position


@dataclass(frozen=True)
class CountryReport:
    sites: int  # sites of the country on the map
    confirmed: int
    precised: int  # positions that became exact


# --- reading a file ---------------------------------------------------------------------------------------
def _number(text: str, limit: float) -> float | None:
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) and abs(number) <= limit else None


def _year(text: str) -> int:
    """The last year of « 2024 » or « 2024/2025 »; 0 when none is said."""
    last = text.split("/")[-1].strip()
    return int(last) if len(last) == 4 and last.isdecimal() else 0


def _table(reader: ModuleType, content: bytes) -> list[list[str]]:
    refused = f"Registre {reader.ADJECTIVE} : "
    if content.startswith(b"PK"):  # whatever the content type says, never opened
        raise RegistryError(refused + "archive refusée. Rien n'est modifié.")
    if content.lstrip()[:1] == b"<":
        raise RegistryError(refused + "une page web au lieu du fichier. Rien n'est modifié.")
    text = content.decode(reader.ENCODING, errors="replace")
    try:
        return list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error:
        raise RegistryError(refused + "fichier illisible. Rien n'est modifié.") from None


def _parse(reader: ModuleType, content: bytes) -> tuple[dict[str, dict[str, str]], int, int]:
    """(the last row of each identifier, rows of the file, unreadable rows)."""
    table = _table(reader, content)
    headers = [reader.column_name(cell) for cell in table[0]] if table else []
    missing = [name for name in reader.COLUMNS.values() if name not in headers]
    if missing:
        raise RegistryError(f"Registre {reader.ADJECTIVE} : colonne « {missing[0]} » absente. Rien n'est modifié.")
    places = {field: headers.index(name) for field, name in reader.COLUMNS.items()}
    found: dict[str, dict[str, str]] = {}
    read, unreadable = 0, 0
    for row in table[1:]:
        if not any(row):
            continue
        read += 1
        cells = {field: one_line(row[i] if i < len(row) else "", TEXT_CHARS) for field, i in places.items()}
        if not cells["registry_id"] or _number(cells["lat"], 90) is None or _number(cells["lon"], 180) is None:
            unreadable += 1
            continue
        found[cells["registry_id"]] = cells
    return found, read, unreadable


def _download(http: httpx2.Client, reader: ModuleType) -> bytes:
    """One request, no second try: the user runs the command again."""
    source = store.map_source(reader.REGISTRY)
    refused = f"Registre {reader.ADJECTIVE} : "
    try:
        result = fetch(http, source["url"], max_bytes=source["max_mb"] * 1024 * 1024)
    except ResponseTooLarge:
        raise RegistryError(refused + "fichier trop gros. Rien n'est modifié.") from None
    except httpx2.HTTPError as exc:
        raise RegistryError(f"{refused}injoignable ({type(exc).__name__}). Relancez la commande plus tard.") from None
    if result.status != 200:
        raise RegistryError(f"{refused}refus (HTTP {result.status}). Relancez la commande plus tard.")
    return result.content


def _kept_last_time(db: Database, registry: str) -> int:
    with db.connect() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) FROM atlas_installations WHERE registry = ? AND source_id = "
            "(SELECT MAX(source_id) FROM atlas_installations WHERE registry = ?)", (registry, registry)).fetchone()[0])


def import_gazetteer(db: Database, http: httpx2.Client, registry: str, now: datetime) -> GazetteerReport:
    """The file is downloaded and read whole before the only transaction opens. A row gone from the file stays in
    the base, with its older source."""
    reader = READERS[registry]
    source = store.map_source(registry)
    found, read, unreadable = _parse(reader, _download(http, reader))
    activities = tuple(source["activities"])
    kept = [cells for cells in found.values()
            if cells["activity_code"].startswith(activities) and _year(cells["last_year"]) >= source["since_year"]]
    if not kept:
        raise RegistryError(f"Registre {reader.ADJECTIVE} : aucune installation lue. Rien n'est modifié.")
    if len(kept) * 2 < _kept_last_time(db, registry):
        raise RegistryError(f"Registre {reader.ADJECTIVE} : moins de la moitié des installations de la dernière "
                            "lecture. Rien n'est modifié.")
    columns = [f.name for f in fields(Installation)]
    updates = ", ".join(f"{c} = excluded.{c}" for c in columns[2:])
    sql = (f"INSERT INTO atlas_installations ({', '.join(columns)}) "  # noqa: S608 # nosec B608 - fixed names
           f"VALUES ({', '.join('?' for _ in columns)}) ON CONFLICT (registry, registry_id) DO UPDATE SET {updates}")
    with db.transaction() as conn:
        source_id = store.add_source(conn, source["url"], source["publisher"], now.date().isoformat())
        conn.executemany(sql, [astuple(Installation(
            registry, c["registry_id"], c["name"], c["operator"], reader.COUNTRY, c["city"], c["province"],
            float(c["lat"]), float(c["lon"]), c["activity_code"], c["activity_label"], _year(c["last_year"]),
            source_id)) for c in kept])
    return GazetteerReport(read=read, kept=len(kept), unreadable=unreadable)


# --- matching a site --------------------------------------------------------------------------------------
def _installations(conn: Connection, where: str, values: tuple[str, ...]) -> list[Installation]:
    """`where` comes from this module only."""
    rows = conn.execute(f"SELECT * FROM atlas_installations WHERE {where} "  # noqa: S608 # nosec B608
                        "ORDER BY registry, registry_id", values)
    return [Installation(**dict(row)) for row in rows]


def _is_exact(site: Row) -> bool:
    return site["precision"] == "exact" and site["lat"] is not None and site["lon"] is not None


def _away_km(site: Row, installation: Installation) -> float:
    return great_circle_km(site["lat"], site["lon"], installation.lat, installation.lon)


def _same_town(site: Row, installation: Installation) -> bool:
    town = fold(site["city"]).strip()
    return bool(town) and fold(installation.city).strip() == town


def _within_reach(site: Row, installation: Installation) -> bool:
    if site["lat"] is None or site["lon"] is None:
        return _same_town(site, installation)
    limit = {"exact": EXACT_SITE_KM, "city": CITY_SITE_KM}.get(site["precision"])
    # No limit: the point of a region or a country says nothing about a plant.
    return limit is not None and _away_km(site, installation) <= limit


def _candidates(site: Row, installations: list[Installation]) -> list[Installation]:
    """Those within the site's reach that are its company's: by their operator and, only when none is, by the name of
    the facility, its town left out (« Sarnia Refinery » names no company)."""
    near = [i for i in installations if _within_reach(site, i)]
    mine = [site["operator"], site["group_name"], *json.loads(site["legal_names_json"])]

    def is_ours(theirs: str) -> bool:
        return any(same_company(name, theirs, site["country_iso2"]) for name in mine)

    def without_town(i: Installation) -> str:
        town = company_words(i.city)
        return " ".join(w for w in company_words(i.name) if w not in town)

    return [i for i in near if is_ours(i.operator)] or [i for i in near if is_ours(without_town(i))]


def _choose(site: Row, candidates: list[Installation]) -> Installation | None:
    """The closest for an exact site. Else the only one; among several, the only one in the site's town."""
    if _is_exact(site):
        return min(candidates, key=lambda i: _away_km(site, i), default=None)
    if len(candidates) > 1:
        candidates = [i for i in candidates if _same_town(site, i)]
    return candidates[0] if len(candidates) == 1 else None


def _taken(conn: Connection, site: Row, found: Installation, installations: list[Installation]) -> bool:
    """One installation, one site: another site of the country has its number, or has none of this registry and could
    be it too. An exact site is not held back by a less precise one."""
    others = conn.execute("SELECT * FROM atlas_sites WHERE country_iso2 = ? AND merged_into IS NULL AND id <> ?",
                          (site["country_iso2"], site["id"]))
    for other in others:
        numbers = json.loads(other["registry_ids_json"])
        if found.registry in numbers:
            if str(numbers[found.registry]) == found.registry_id:
                return True
        elif ((_is_exact(other) or not _is_exact(site)) and _within_reach(other, found)
              and found in _candidates(other, installations)):
            return True
    return False


def _match(conn: Connection, site: Row) -> Installation | None:
    numbers = json.loads(site["registry_ids_json"])
    held = [registry for registry in REGISTRY_KEYS if registry in numbers]
    if held:  # a site that has a number is that installation or none: another would contradict it
        for registry in held:
            known = _installations(conn, "registry = ? AND registry_id = ?", (registry, str(numbers[registry])))
            if known:
                return known[0]
        return None
    installations = _installations(conn, "country_iso2 = ?", (site["country_iso2"],))
    found = _choose(site, _candidates(site, installations))
    return None if found is None or _taken(conn, site, found, installations) else found


def _site_row(conn: Connection, site_id: int) -> Row | None:
    row: Row | None = conn.execute("SELECT * FROM atlas_sites WHERE id = ?", (site_id,)).fetchone()
    return row


def match_installation(conn: Connection, site_id: int) -> Installation | None:
    """The installation that is this site: the one of its registry number; without a number, one of its company,
    close enough, that no other site could be. Reads only."""
    site = _site_row(conn, site_id)
    return _match(conn, site) if site else None


def confirm_site(conn: Connection, site_id: int, now: datetime) -> bool:
    """Applies the match in the caller's transaction: registry number, the official position when the site had no
    exact one, the town and province when empty, and the registry's file as a source when something changed or none
    was linked. True when the registry confirms the site. A merged site is left alone."""
    site = _site_row(conn, site_id)
    if site is None or site["merged_into"] is not None:
        return False
    found = _match(conn, site)
    if found is None:
        return False
    numbers = json.loads(site["registry_ids_json"])
    changes: dict[str, str | float] = {column: value for column, value in
                                       (("city", found.city), ("province", found.province))
                                       if not site[column] and value}
    if found.registry not in numbers:
        numbers[found.registry] = found.registry_id
        changes["registry_ids_json"] = json.dumps(numbers, sort_keys=True)
    if site["precision"] != "exact":
        changes |= {"lat": found.lat, "lon": found.lon, "precision": "exact"}
    if changes:
        columns = ", ".join(f"{column} = ?" for column in changes)  # names from this function only
        conn.execute(f"UPDATE atlas_sites SET {columns} WHERE id = ?",  # noqa: S608 # nosec B608
                     (*changes.values(), site_id))
    linked = conn.execute(
        "SELECT 1 FROM atlas_site_sources l JOIN atlas_sources s ON s.id = l.source_id WHERE l.site_id = ? "
        "AND l.field = '' AND s.url = (SELECT url FROM atlas_sources WHERE id = ?)",
        (site_id, found.source_id)).fetchone()
    if changes or not linked:  # a value added today has today's file as its source
        conn.execute("INSERT OR IGNORE INTO atlas_site_sources (site_id, source_id, recorded_at) VALUES (?, ?, ?)",
                     (site_id, found.source_id, store.timestamp(now)))
    return True


def confirm_country(conn: Connection, registry: str, now: datetime) -> CountryReport:
    """`confirm_site` for every site of the registry's country."""
    sites = conn.execute("SELECT id, precision FROM atlas_sites WHERE country_iso2 = ? AND merged_into IS NULL "
                         "ORDER BY id", (READERS[registry].COUNTRY,)).fetchall()
    confirmed: set[int] = set()
    # A site that takes its number stops competing, which may free another: pass again until nothing new, so the
    # result does not depend on the order of the sites.
    while new := {site_id for site_id, _ in sites if site_id not in confirmed and confirm_site(conn, site_id, now)}:
        confirmed |= new
    exact = {r[0] for r in conn.execute("SELECT id FROM atlas_sites WHERE precision = 'exact'")}
    precised = sum(precision != "exact" and site_id in exact for site_id, precision in sites)
    return CountryReport(sites=len(sites), confirmed=len(confirmed), precised=precised)
