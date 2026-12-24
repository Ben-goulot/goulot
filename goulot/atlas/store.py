"""The map's base (`carte.sqlite`): opening, sources, review batches, sites and the product list. Every value
carries a source; the app's base is never opened from here."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from sqlite3 import Connection
from typing import Any
from urllib.parse import urlsplit

import httpx2
import yaml

from goulot.atlas.products import AtlasProduct
from goulot.chain.identify import wikidata_labels
from goulot.db.backup import backup
from goulot.db.connection import Database, utcnow
from goulot.llm.budget import Budget
from goulot.net.allowlist import Allowlist, normalize_host
from goulot.pipeline.corroborate import config as reliability_config
from goulot.pipeline.corroborate import domain_reliability
from goulot.security.clock import Clock
from goulot.security.fs import ensure_private_dir
from goulot.settings import CONFIG_DIR, Settings

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
NAME_LANGS = ("fr", "en", "de", "zh", "ja", "ko")
WIKIDATA_PAUSE_S = 1.0

log = logging.getLogger("goulot.atlas")


class AtlasMissing(Exception):
    """No map on this Mac yet; the message is in French."""


@dataclass(frozen=True)
class SyncResult:
    added: int
    updated: int
    unchanged: int
    missing: tuple[str, ...] = ()  # keys of the base that are no longer in the list: kept, never deleted


@dataclass(frozen=True, kw_only=True)
class SiteIn:
    kind: str
    name: str
    operator: str | None = None
    group_name: str | None = None
    legal_names_json: str = "[]"
    local_names_json: str = "[]"
    country_iso2: str
    city: str = ""
    province: str = ""
    lat: float | None = None
    lon: float | None = None
    precision: str
    status: str
    start_year: int | None = None
    end_year: int | None = None
    registry_ids_json: str = "{}"
    confidence: str


@dataclass(frozen=True, kw_only=True)
class CapacityIn:
    site_id: int
    product_key: str
    value: float | None = None
    value_low: float | None = None
    value_high: float | None = None
    unit: str
    form: str = ""
    year: int | None = None
    basis: str
    process: str = ""
    source_id: int | None
    confidence: str


@dataclass(frozen=True, kw_only=True)
class LineIn:
    kind: str
    name: str
    operator: str | None = None
    countries_json: str = "[]"
    geometry_json: str = "[]"
    capacity: float | None = None
    unit: str = ""
    status: str
    registry_ids_json: str = "{}"
    source_id: int | None


def open_db(settings: Settings, *, create: bool = False) -> Database:
    """The map's base, migrated; an existing one is backed up before a pending migration."""
    path = settings.atlas_db_path
    existing = path.exists()
    if not existing and not create:
        raise AtlasMissing("Pas encore de carte sur ce Mac : lancez « ./bin/goulot atlas sync-products ».")
    ensure_private_dir(settings.home)
    db = Database(path)
    if existing and db.pending_migrations(MIGRATIONS_DIR):
        backup(db, settings.backup_dir, label="carte")
    db.migrate(MIGRATIONS_DIR)
    return db


class _ReadOnly(Database):
    """The map's base as the app reads it: the installed app and the working copy that owns the base may differ in
    version, so nothing is created, migrated or written."""

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def month_spend(settings: Settings, clock: Clock) -> tuple[float, float] | None:
    """(spent, cap) of the map's AI budget this month; None without a map, a budget table or a readable base."""
    try:
        if not settings.atlas_db_path.exists():
            return None
        db = _ReadOnly(settings.atlas_db_path)
        with db.connect() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'llm_calls'").fetchone():
                return None
        budget = Budget(db, clock)
        return budget.spent("atlas"), budget.cap("atlas")
    except (sqlite3.Error, OSError, ValueError) as exc:
        log.warning("map base unreadable: %s", type(exc).__name__)
        return None


@lru_cache(maxsize=1)
def atlas_config() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((CONFIG_DIR / "atlas.yaml").read_text(encoding="utf-8"))
    return data


def map_source(source_id: str) -> dict[str, Any]:
    """The entry of that site in config/atlas.yaml."""
    sources: dict[str, dict[str, Any]] = {source["id"]: source for source in atlas_config()["sources"]}
    return sources[source_id]


def map_allowlist() -> Allowlist:
    """The sites of config/atlas.yaml, for the map's commands only: the watch never gets them."""
    return Allowlist(host for source in atlas_config()["sources"] for host in source["hosts"])


def source_reliability(url: str) -> float:
    """The watch's reliability of the address, with the map's own domains on top."""
    cfg, classes = atlas_config(), reliability_config()["classes"]
    extra = {d: float(classes["official"]) for d in cfg["official_domains"]}
    extra |= {d: float(classes["agency_specialized"]) for d in cfg["specialized_domains"]}
    parts = urlsplit(url)
    return domain_reliability(normalize_host(parts.hostname or ""), parts.path, extra)


def timestamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _insert(conn: Connection, table: str, row: dict[str, Any]) -> int:
    """`table` and the column names come from this module only, never from data."""
    marks = ", ".join("?" for _ in row)
    cursor = conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})",  # noqa: S608 # nosec B608
                          tuple(row.values()))
    return int(cursor.lastrowid or 0)  # always set after an INSERT


def _require_source(source_id: int | None) -> None:
    if source_id is None:
        raise ValueError("Valeur sans source : elle n'entre pas dans la carte.")


# --- products ---------------------------------------------------------------------------------------------
def _product_row(product: AtlasProduct, names: dict[str, str]) -> dict[str, Any]:
    return {
        "key": product.key, "cas": product.cas, "names_json": _json(names), "hs_json": _json(product.hs),
        "family": product.family, "priority": product.priority, "target_pct": product.target_pct,
        "unit": product.unit, "form": product.form, "form_factors_json": _json(product.form_factors),
        "main_zone": product.main_zone, "share_basis": product.share_basis,
        "registries_json": _json(product.registries),
    }


def _sync_series(conn: Connection, product: AtlasProduct, stamp: str) -> bool:
    """The series of the file replace those of the base; what a check saw of a kept series stays."""
    stored = {(r["source"], r["series"]): (r["rank"], r["rhythm"], bool(r["internal"])) for r in conn.execute(
        "SELECT source, series, rank, rhythm, internal FROM atlas_series WHERE product_key = ?", (product.key,))}
    wanted = {(s.source, s.series): (s.rank, s.rhythm, s.internal) for s in product.series}
    for source, series in stored.keys() - wanted.keys():
        conn.execute("DELETE FROM atlas_series WHERE product_key = ? AND source = ? AND series = ?",
                     (product.key, source, series))
    for (source, series), (rank, rhythm, internal) in wanted.items():
        conn.execute(
            "INSERT INTO atlas_series (product_key, rank, source, series, rhythm, internal, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (product_key, source, series) DO UPDATE SET "
            "rank = excluded.rank, rhythm = excluded.rhythm, internal = excluded.internal",
            (product.key, rank, source, series, rhythm, int(internal), stamp))
    return stored != wanted


def sync_products(conn: Connection, products: Sequence[AtlasProduct], now: datetime) -> SyncResult:
    """A name given by the file wins; one the base got elsewhere (Wikidata) is kept while the CAS number is."""
    added = updated = unchanged = 0
    stamp = timestamp(now)
    for product in products:
        old = conn.execute("SELECT * FROM atlas_products WHERE key = ?", (product.key,)).fetchone()
        holder = conn.execute("SELECT key FROM atlas_products WHERE cas = ? AND key <> ?",
                              (product.cas, product.key)).fetchone()
        if holder:
            raise ValueError(f"Produit « {product.key} » : le numéro CAS {product.cas} est déjà celui de "
                             f"« {holder[0]} » dans la carte (clé renommée ?). Rien n'est modifié.")
        kept: dict[str, str] = json.loads(old["names_json"]) if old and old["cas"] == product.cas else {}
        row = _product_row(product, {**kept, **product.names})
        changed = old is None or any(old[column] != value for column, value in row.items())
        if old is None:
            _insert(conn, "atlas_products", {**row, "recorded_at": stamp})
        elif changed:
            columns = ", ".join(f"{column} = ?" for column in row)
            conn.execute(f"UPDATE atlas_products SET {columns}, recorded_at = ? WHERE key = ?",  # noqa: S608 # nosec B608
                         (*row.values(), stamp, product.key))
        series_changed = _sync_series(conn, product, stamp)
        if old is None:
            added += 1
        elif changed or series_changed:
            updated += 1
        else:
            unchanged += 1
    listed = {product.key for product in products}
    stored = [r[0] for r in conn.execute("SELECT key FROM atlas_products ORDER BY key")]
    return SyncResult(added, updated, unchanged, tuple(key for key in stored if key not in listed))


def complete_names(client: httpx2.Client, cas: str, names: dict[str, str]) -> dict[str, str] | None:
    """`names` with the Wikidata labels of the languages it lacks; None when Wikidata did not answer."""
    missing = tuple(lang for lang in NAME_LANGS if lang not in names)
    if not missing:
        return names
    found = wikidata_labels(client, cas, missing)
    return None if found is None else {**found, **names}


def fill_names(db: Database, client: httpx2.Client) -> list[str]:
    """One Wikidata request per product of the base that lacks a name and has a CAS number. Returns the products
    Wikidata did not answer for: they are asked again next time."""
    with db.connect() as conn:
        rows = conn.execute("SELECT key, cas, names_json FROM atlas_products WHERE cas IS NOT NULL ORDER BY key")
        wanted = [(r["key"], r["cas"], json.loads(r["names_json"])) for r in rows]
    wanted = [w for w in wanted if set(NAME_LANGS) - set(w[2])]
    unanswered: list[str] = []
    for index, (key, cas, names) in enumerate(wanted):
        if index:
            time.sleep(WIKIDATA_PAUSE_S)
        completed = complete_names(client, cas, names)
        if completed is None:
            unanswered.append(key)
        elif completed != names:
            with db.transaction() as conn:
                conn.execute("UPDATE atlas_products SET names_json = ? WHERE key = ?", (_json(completed), key))
    return unanswered


# --- sources, batches and values ----------------------------------------------------------------------------
def add_source(conn: Connection, url: str, publisher: str, read_on: str) -> int:
    """One row per address and day of reading."""
    parts = urlsplit(url)
    host = normalize_host(parts.hostname or "")
    if parts.scheme != "https" or not host:
        raise ValueError(f"Source refusée, adresse non https : {url}")
    if any(host == d or host.endswith("." + d) for d in atlas_config()["excluded_domains"]):
        raise ValueError(f"Source refusée, domaine exclu : {host}")
    row = conn.execute("SELECT id FROM atlas_sources WHERE url = ? AND read_on = ?", (url, read_on)).fetchone()
    if row:
        return int(row[0])
    return _insert(conn, "atlas_sources", {"url": url, "publisher": publisher, "reliability": source_reliability(url),
                                           "read_on": read_on, "recorded_at": utcnow()})


def batch_for(conn: Connection, *, kind: str, origin: str, product_key: str | None, zone: str | None,
              report_sha256: str | None, now: datetime) -> int:
    """The current batch of these values, not reviewed yet, or a new one once it holds `batch_max_sites` sites,
    created or completed: a batch to review again stays small."""
    row = conn.execute(
        "SELECT id FROM atlas_batches WHERE kind = ? AND origin = ? AND product_key IS ? AND zone IS ? "
        "AND report_sha256 IS ? AND review_state = 'new' ORDER BY id DESC LIMIT 1",
        (kind, origin, product_key, zone, report_sha256)).fetchone()
    if row:
        sites = conn.execute(
            "SELECT COUNT(*) FROM (SELECT id FROM atlas_sites WHERE batch_id = ? "
            "UNION SELECT site_id FROM atlas_capacities WHERE batch_id = ?)", (row[0], row[0])).fetchone()[0]
        if sites < atlas_config()["batch_max_sites"]:
            return int(row[0])
    return _insert(conn, "atlas_batches", {"kind": kind, "origin": origin, "product_key": product_key, "zone": zone,
                                           "report_sha256": report_sha256, "recorded_at": timestamp(now)})


def add_site(conn: Connection, site: SiteIn, source_ids: list[int], batch_id: int, now: datetime) -> int:
    if not source_ids:
        raise ValueError("Site sans source : il n'entre pas dans la carte.")
    stamp = timestamp(now)
    site_id = _insert(conn, "atlas_sites", {**asdict(site), "batch_id": batch_id, "recorded_at": stamp})
    for source_id in dict.fromkeys(source_ids):
        _insert(conn, "atlas_site_sources", {"site_id": site_id, "source_id": source_id, "recorded_at": stamp})
    return site_id


def add_capacity(conn: Connection, cap: CapacityIn, batch_id: int, now: datetime) -> int:
    _require_source(cap.source_id)
    return _insert(conn, "atlas_capacities", {**asdict(cap), "batch_id": batch_id, "recorded_at": timestamp(now)})


def add_world_total(conn: Connection, product_key: str, year: int, value: float, unit: str, form: str, basis: str,
                    source_id: int | None) -> None:
    _require_source(source_id)
    _insert(conn, "atlas_world_totals", {"product_key": product_key, "year": year, "value": value, "unit": unit,
                                         "form": form, "basis": basis, "source_id": source_id,
                                         "recorded_at": utcnow()})


def add_line(conn: Connection, line: LineIn, batch_id: int, now: datetime) -> int:
    _require_source(line.source_id)
    return _insert(conn, "atlas_lines", {**asdict(line), "batch_id": batch_id, "recorded_at": timestamp(now)})
