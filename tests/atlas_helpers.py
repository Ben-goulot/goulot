"""Helpers of the map's tests: a migrated map base, and sites and capacities with a source and a batch."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection

from goulot.atlas import store
from goulot.atlas.products import AtlasProduct, load_products
from goulot.atlas.zones import zone_of
from goulot.db.connection import Database

FIXTURE = Path(__file__).parent / "fixtures" / "atlas" / "produits.yaml"
NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
READ_ON = "2026-12-23"


def fixture_products() -> list[AtlasProduct]:
    return load_products(FIXTURE)


def atlas_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "carte.sqlite")
    db.migrate(store.MIGRATIONS_DIR)
    return db


def ensure_product(conn: Connection, key: str) -> None:
    """The fictional product of that key, or a bare one: a site's batch refers to a product of the base."""
    if conn.execute("SELECT 1 FROM atlas_products WHERE key = ?", (key,)).fetchone():
        return
    known = {p.key: p for p in fixture_products()}
    bare = AtlasProduct(key=key, cas=None, names={"fr": key, "en": key}, hs=(), unit="t/y", registries={}, series=(),
                        family="base", priority=3, target_pct=None, main_zone="europe", share_basis="own", form="",
                        form_factors={})
    store.sync_products(conn, [known.get(key, bare)], NOW)


def _batch(conn: Connection, product: str, country: str) -> int:
    return store.batch_for(conn, kind="manual", origin="file", product_key=product, zone=zone_of(country),
                           report_sha256=None, now=NOW)


def add_test_site(conn: Connection, *, name: str, operator: str | None = None, group: str | None = None,
                  country: str = "FR", lat: float | None = None, lon: float | None = None, kind: str = "plant",
                  status: str = "operating", city: str = "", local_names: Sequence[str] = (),
                  urls: Sequence[str] = ("https://www.epa.gov/x",), product: str = "methanol") -> int:
    ensure_product(conn, product)
    sources = [store.add_source(conn, url, "Test", READ_ON) for url in urls]
    site = store.SiteIn(kind=kind, name=name, operator=operator, group_name=group, country_iso2=country, city=city, lat=lat,
                        lon=lon, precision="exact" if lat is not None else "country", status=status,
                        confidence="medium", local_names_json=json.dumps(list(local_names), ensure_ascii=False))
    return store.add_site(conn, site, sources, _batch(conn, product, country), NOW)


def add_test_capacity(conn: Connection, site_id: int, value: float, unit: str, product: str = "methanol",
                      form: str = "", year: int = 2025, basis: str = "capacity") -> int:
    ensure_product(conn, product)
    country = conn.execute("SELECT country_iso2 FROM atlas_sites WHERE id = ?", (site_id,)).fetchone()[0]
    source_id = conn.execute("SELECT source_id FROM atlas_site_sources WHERE site_id = ? ORDER BY source_id",
                             (site_id,)).fetchone()[0]
    capacity = store.CapacityIn(site_id=site_id, product_key=product, value=value, unit=unit, form=form, year=year,
                                basis=basis, source_id=source_id, confidence="medium")
    return store.add_capacity(conn, capacity, _batch(conn, product, country), NOW)
