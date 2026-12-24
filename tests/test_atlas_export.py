"""The export of the map: checked rows only, deterministic, whitelisted keys, never a price."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from goulot.atlas import export as atlas_export
from goulot.atlas import store
from goulot.db.connection import Database
from tests.atlas_helpers import NOW, add_test_capacity, add_test_site, atlas_db, fixture_products


def filled(tmp_path: Path) -> Database:
    """One validated site with a validated capacity and every kind of row beside it."""
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        store.sync_products(conn, fixture_products(), NOW)
        site_id = add_test_site(conn, name="Usine A", local_names=("甲厂",), lat=48.0, lon=2.0)
        add_test_capacity(conn, site_id, 100, "kt/y")
        conn.execute("UPDATE atlas_sites SET check_state = 'ok'")
        conn.execute("UPDATE atlas_capacities SET check_state = 'ok'")
        source = store.add_source(conn, "https://www.iea.org/x", "IEA", "2026-12-01")
        batch = conn.execute("SELECT batch_id FROM atlas_sites").fetchone()[0]
        store.add_world_total(conn, "methanol", 2025, 180.0, "Mt/y", "", "capacity", source)
        store.add_line(conn, store.LineIn(kind="oil_pipeline", name="L", status="operating", source_id=source,
                                          countries_json='["FR", "DE"]'), batch, NOW)
        conn.execute("INSERT INTO atlas_inputs VALUES ('methanol', '', 'gaz', 'reforming', 0.6, ?, ?, ?)",
                     (source, batch, NOW.isoformat()))
        conn.execute("INSERT INTO atlas_substitutes VALUES ('methanol', 'éthanol', ?, ?, ?)",
                     (source, batch, NOW.isoformat()))
        conn.execute("INSERT INTO atlas_country_shares VALUES ('methanol', 2025, 'CN', 60, ?, ?, ?)",
                     (source, batch, NOW.isoformat()))
    return db


def exported(db: Database, out: Path) -> dict[str, Any]:
    with db.connect() as conn:
        atlas_export.export(conn, out, NOW)
    return atlas_export.load_export(out)


def test_export_carries_the_checked_map(tmp_path: Path) -> None:
    db = filled(tmp_path)
    with db.connect() as conn:
        manifest = atlas_export.export(conn, tmp_path / "out", NOW)
    data = atlas_export.load_export(tmp_path / "out")
    assert (manifest.format, manifest.products, manifest.sites, manifest.sources) == ("atlas-export-1", 4, 1, 2)
    assert manifest.written_at == "2026-12-23T09:00:00+00:00"
    [site] = data["sites"]
    assert site["local_names"] == ["甲厂"] and [s["field"] for s in site["sources"]] == [""]
    assert [c["value"] for c in data["capacities"]] == [100]
    assert data["lines"][0]["countries"] == ["FR", "DE"]
    assert (len(data["world_totals"]), len(data["inputs"]), len(data["substitutes"]),
            len(data["country_shares"])) == (1, 1, 1, 1)
    assert [s["product_key"] for s in data["shares"]] == ["methanol"] and data["flows"] == []
    methanol = next(p for p in data["products"] if p["key"] == "methanol")
    assert methanol["series"][0] == {"rank": 1, "source": "czce", "series": "EXAMPLE-EXCHANGE", "rhythm": "daily",
                                     "internal": True}  # identifiers, never a price


def test_export_is_deterministic(tmp_path: Path) -> None:
    db = filled(tmp_path)
    with db.connect() as conn:
        first = atlas_export.export(conn, tmp_path / "a", NOW)
        second = atlas_export.export(conn, tmp_path / "b", NOW + timedelta(days=1))
    assert (tmp_path / "a" / "carte.json").read_bytes() == (tmp_path / "b" / "carte.json").read_bytes()
    assert first.sha256 == second.sha256 and first.written_at != second.written_at


@pytest.mark.parametrize("state", ["pending", "failed"])
def test_export_excludes_unchecked_sites(tmp_path: Path, state: str) -> None:
    db = filled(tmp_path)
    with db.transaction() as conn:
        hidden = add_test_site(conn, name="Usine B", urls=("https://www.epa.gov/b",))
        add_test_capacity(conn, hidden, 7, "kt/y")
        conn.execute("UPDATE atlas_capacities SET check_state = 'ok'")
        conn.execute("UPDATE atlas_sites SET check_state = ? WHERE id = ?", (state, hidden))
    data = exported(db, tmp_path / "out")
    assert [s["name"] for s in data["sites"]] == ["Usine A"]
    assert [c["value"] for c in data["capacities"]] == [100]
    assert "https://www.epa.gov/b" not in [s["url"] for s in data["sources"]]


def test_export_excludes_merged_sites_and_unchecked_capacities(tmp_path: Path) -> None:
    db = filled(tmp_path)
    with db.transaction() as conn:
        merged = add_test_site(conn, name="Usine B", urls=("https://www.epa.gov/b",))
        kept = conn.execute("SELECT id FROM atlas_sites WHERE name = 'Usine A'").fetchone()[0]
        conn.execute("UPDATE atlas_sites SET check_state = 'ok', merged_into = ? WHERE id = ?", (kept, merged))
        add_test_capacity(conn, kept, 7, "kt/y")  # pending
    data = exported(db, tmp_path / "out")
    assert [s["name"] for s in data["sites"]] == ["Usine A"]
    assert [c["value"] for c in data["capacities"]] == [100]
    assert len(data["sources"]) == 2


def _objects(node: Any) -> list[dict[str, Any]]:
    """Every object schema of a JSON Schema document."""
    if isinstance(node, list):
        return [o for item in node for o in _objects(item)]
    if not isinstance(node, dict):
        return []
    own = [node] if node.get("type") == "object" else []
    return own + [o for value in node.values() for o in _objects(value)]


def test_export_keys_are_whitelisted(tmp_path: Path) -> None:
    schema = json.loads(atlas_export.FORMAT_FILE.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    items = schema["properties"]
    closed_maps = [items["products"]["items"]["properties"]["registries"],
                   items["sites"]["items"]["properties"]["registry_ids"]]  # listed keys, none of them required
    for node in _objects(schema):
        if "properties" in node:  # a record: every key is listed and required, no other one passes
            assert node["additionalProperties"] is False
            assert node in closed_maps or set(node["required"]) == set(node["properties"])
        else:  # an open map (names, form factors): bounded value type
            assert isinstance(node["additionalProperties"], dict)
    data = exported(filled(tmp_path), tmp_path / "out")
    Draft202012Validator(schema).validate(data)
    data["sites"][0]["batch_id"] = 1
    assert not Draft202012Validator(schema).is_valid(data)


def test_export_refuses_a_document_outside_the_format(tmp_path: Path) -> None:
    db = filled(tmp_path)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET registry_ids_json = '{\"tri\": 3}'")
    with db.connect() as conn, pytest.raises(ValueError, match="format"):
        atlas_export.export(conn, tmp_path / "out", NOW)
    assert not (tmp_path / "out" / "carte.json").exists()


def test_infinite_value_stops_the_export(tmp_path: Path) -> None:
    db = filled(tmp_path)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_capacities SET value = 9e999")
    with db.connect() as conn, pytest.raises(ValueError, match="infinie"):
        atlas_export.export(conn, tmp_path / "out", NOW)
    assert not (tmp_path / "out").exists()


def test_load_export_rejects_tampered_file(tmp_path: Path) -> None:
    out = tmp_path / "out"
    exported(filled(tmp_path), out)
    carte = out / "carte.json"
    carte.write_bytes(carte.read_bytes().replace(b"Usine A", b"Usine Z"))
    with pytest.raises(ValueError, match="empreinte"):
        atlas_export.load_export(out)


def test_load_export_rejects_another_format(tmp_path: Path) -> None:
    out = tmp_path / "out"
    exported(filled(tmp_path), out)
    manifest = out / "manifeste.json"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("atlas-export-1", "atlas-export-9"),
                        encoding="utf-8")
    with pytest.raises(ValueError, match="format"):
        atlas_export.load_export(out)


def checked(db: Database) -> None:
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET check_state = 'ok'")
        conn.execute("UPDATE atlas_capacities SET check_state = 'ok'")


def capacity_of(db: Database, **fields: Any) -> int:
    """A capacity of the validated site of `filled`, from its own source."""
    with db.transaction() as conn:
        site_id, source_id, batch = conn.execute(
            "SELECT s.id, x.source_id, s.batch_id FROM atlas_sites s JOIN atlas_site_sources x ON x.site_id = s.id"
        ).fetchone()
        capacity = store.CapacityIn(site_id=site_id, product_key="methanol", source_id=source_id,
                                    confidence="medium", **fields)
        return store.add_capacity(conn, capacity, batch, NOW)


def test_capacity_without_value_says_what_a_site_makes(tmp_path: Path) -> None:
    db = filled(tmp_path)
    added = capacity_of(db, unit="", basis="capacity")
    checked(db)
    [row] = [c for c in exported(db, tmp_path / "out")["capacities"] if c["id"] == added]
    assert (row["value"], row["value_low"], row["value_high"]) == (None, None, None)
    assert row["product_key"] == "methanol"


def test_planned_capacity_is_a_basis_of_its_own(tmp_path: Path) -> None:
    db = filled(tmp_path)
    added = capacity_of(db, value=50.0, unit="kt/y", basis="planned")
    checked(db)
    [row] = [c for c in exported(db, tmp_path / "out")["capacities"] if c["id"] == added]
    assert row["basis"] == "planned"
    with pytest.raises(sqlite3.IntegrityError):
        capacity_of(db, value=50.0, unit="kt/y", basis="rumoured")


def test_site_town_and_process_are_kept_and_exported(tmp_path: Path) -> None:
    db = filled(tmp_path)
    with db.transaction() as conn:
        add_test_site(conn, name="Usine B", city="宁波", urls=("https://www.epa.gov/b",))
        conn.execute("UPDATE atlas_sites SET province = 'Zhejiang' WHERE name = 'Usine B'")
    added = capacity_of(db, value=50.0, unit="kt/y", basis="capacity", process="coal")
    checked(db)
    data = exported(db, tmp_path / "out")
    assert [(s["city"], s["province"]) for s in data["sites"]] == [("", ""), ("宁波", "Zhejiang")]
    assert {c["id"]: c["process"] for c in data["capacities"]}[added] == "coal"
    assert store.SiteIn(kind="plant", name="C", country_iso2="CN", province="Zhejiang", precision="city",
                        status="operating", confidence="low").province == "Zhejiang"
