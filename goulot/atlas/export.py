"""Export of the map for the private repository: checked rows only, deterministic, never a price. The document is
validated against its format before it is written: a key nobody listed stops the export."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from jsonschema import Draft202012Validator

from goulot.atlas import shares, store
from goulot.atlas.plants import confirmed_sites

EXPORT_FORMAT = "atlas-export-1"
FORMAT_FILE = Path(__file__).resolve().parent / "formats" / "export_v1.json"
MAP_FILE = "carte.json"
MANIFEST_FILE = "manifeste.json"


@dataclass(frozen=True)
class Manifest:
    format: str
    sha256: str
    products: int
    sites: int
    sources: int
    written_at: str


def _rows(conn: Connection, sql: str) -> list[dict[str, Any]]:
    """Rows as objects; a column `x_json` is read back as `x`."""
    found = []
    for row in conn.execute(sql):
        item: dict[str, Any] = {}
        for column in row.keys():  # noqa: SIM118 # a sqlite3.Row iterates over its values
            if column.endswith("_json"):
                item[column.removesuffix("_json")] = json.loads(row[column])
            else:
                item[column] = row[column]
        found.append(item)
    return found


def _tenth(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


def _shares(conn: Connection, keys: list[str]) -> list[dict[str, Any]]:
    """One row per product that has a reference year: the document never depends on the day."""
    rows = []
    for key in keys:
        year = shares.reference_year(conn, key)
        if year is None:
            continue
        share = shares.product_share(conn, key, year)
        found = shares.product_concentration(conn, key, year)
        rows.append({**asdict(share), "placed_pct": _tenth(share.placed_pct),
                     "unplaced_pct": _tenth(share.unplaced_pct), "top_country": found.top_country,
                     "top_country_pct": _tenth(found.top_country_pct), "hhi": found.hhi,
                     "concentration_basis": found.basis})
    return rows


def _notices(publishers: set[str]) -> list[str]:
    """The mentions the licences ask for, wherever their positions are given."""
    return [entry["attribution"] for entry in store.atlas_config()["sources"]
            if "attribution" in entry and entry["publisher"] in publishers]


def _document(conn: Connection) -> dict[str, Any]:
    products = _rows(conn, "SELECT key, cas, names_json, hs_json, family, priority, target_pct, unit, form, "
                           "form_factors_json, main_zone, share_basis, registries_json FROM atlas_products "
                           "ORDER BY key")
    series = _rows(conn, "SELECT product_key, rank, source, series, rhythm, internal FROM atlas_series "
                         "ORDER BY product_key, rank, source, series")
    for product in products:
        product["series"] = [{**{k: v for k, v in s.items() if k != "product_key"}, "internal": bool(s["internal"])}
                             for s in series if s["product_key"] == product["key"]]
    sites = _rows(conn, "SELECT id, kind, name, operator, group_name, legal_names_json, local_names_json, "
                        "country_iso2, city, province, lat, lon, precision, status, start_year, end_year, "
                        "registry_ids_json, confidence FROM atlas_sites "
                        "WHERE check_state = 'ok' AND merged_into IS NULL ORDER BY id")
    links = _rows(conn, "SELECT l.site_id, l.source_id, l.field FROM atlas_site_sources l "
                        "JOIN atlas_sites s ON s.id = l.site_id WHERE s.check_state = 'ok' AND s.merged_into IS NULL "
                        "ORDER BY l.site_id, l.source_id, l.field")
    confirmed = confirmed_sites(conn)
    for site in sites:
        site["confirmed"] = site["id"] in confirmed
        site["sources"] = [{"source_id": x["source_id"], "field": x["field"]}
                           for x in links if x["site_id"] == site["id"]]
    document: dict[str, Any] = {
        "format": EXPORT_FORMAT,
        "products": products,
        "sites": sites,
        "capacities": _rows(conn, "SELECT c.id, c.site_id, c.product_key, c.value, c.value_low, c.value_high, c.unit, "
                                  "c.form, c.year, c.basis, c.process, c.source_id, c.confidence "
                                  "FROM atlas_capacities c JOIN atlas_sites s ON s.id = c.site_id "
                                  "WHERE c.check_state = 'ok' AND s.check_state = 'ok' AND s.merged_into IS NULL "
                                  "ORDER BY c.id"),
        "inputs": _rows(conn, "SELECT product_key, input_key, input_name, process, yield_t_per_t, source_id "
                              "FROM atlas_inputs ORDER BY 1, 2, 3, 4, 5, 6"),
        "substitutes": _rows(conn, "SELECT product_key, name, source_id FROM atlas_substitutes "
                                   "ORDER BY 1, 2, 3"),
        "country_shares": _rows(conn, "SELECT product_key, year, country_iso2, share_pct, source_id "
                                      "FROM atlas_country_shares ORDER BY 1, 2, 3, 4, 5"),
        "world_totals": _rows(conn, "SELECT product_key, year, value, unit, form, basis, source_id "
                                    "FROM atlas_world_totals ORDER BY 1, 2, 3, 4, 5, 6, 7"),
        "lines": _rows(conn, "SELECT id, kind, name, operator, countries_json, geometry_json, capacity, unit, status, "
                             "registry_ids_json, source_id FROM atlas_lines ORDER BY id"),
        "shares": _shares(conn, [product["key"] for product in products]),
        "flows": _rows(conn, "SELECT product_key, hs, year, reporter_iso2, partner_iso2, flow, quantity_t, value, "
                             "currency, source_id FROM atlas_flows ORDER BY product_key, hs, year, reporter_iso2, "
                             "partner_iso2, flow"),
    }
    used = {link["source_id"] for link in links}
    for section in ("capacities", "inputs", "substitutes", "country_shares", "world_totals", "lines", "flows"):
        used |= {row["source_id"] for row in document[section]}
    document["sources"] = [s for s in _rows(conn, "SELECT id, url, publisher, reliability, read_on "
                                                  "FROM atlas_sources ORDER BY id") if s["id"] in used]
    document["notices"] = _notices({s["publisher"] for s in document["sources"]})
    return document


def _check_format(document: Any) -> None:
    schema = json.loads(FORMAT_FILE.read_text(encoding="utf-8"))
    error = next(iter(Draft202012Validator(schema).iter_errors(document)), None)
    if error is not None:
        raise ValueError(f"Export de la carte hors format : champ {error.json_path}, règle « {error.validator} ».")


def _write(path: Path, content: bytes) -> None:
    partial = path.with_suffix(".part")
    partial.write_bytes(content)
    os.replace(partial, path)


def export(conn: Connection, out_dir: Path, now: datetime) -> Manifest:
    document = _document(conn)
    _check_format(document)
    try:
        text = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=1, allow_nan=False)
    except ValueError:
        raise ValueError("Export de la carte refusé : une valeur est infinie ou n'est pas un nombre. Rien n'est "
                         "écrit.") from None
    content = (text + "\n").encode("utf-8")
    manifest = Manifest(format=EXPORT_FORMAT, sha256=hashlib.sha256(content).hexdigest(),
                        products=len(document["products"]), sites=len(document["sites"]),
                        sources=len(document["sources"]),
                        written_at=now.astimezone(UTC).isoformat(timespec="seconds"))
    out_dir.mkdir(parents=True, exist_ok=True)
    _write(out_dir / MAP_FILE, content)
    _write(out_dir / MANIFEST_FILE, (json.dumps(asdict(manifest), indent=1) + "\n").encode("utf-8"))
    return manifest


def load_export(dir: Path) -> dict[str, Any]:
    """The exported map, once its fingerprint and its format are verified."""
    try:
        manifest = json.loads((dir / MANIFEST_FILE).read_text(encoding="utf-8"))
        content = (dir / MAP_FILE).read_bytes()
    except (OSError, json.JSONDecodeError):
        raise ValueError(f"Export de la carte absent ou illisible : {dir}") from None
    if not isinstance(manifest, dict) or manifest.get("format") != EXPORT_FORMAT:
        raise ValueError(f"Export de la carte d'un autre format que {EXPORT_FORMAT}.")
    if manifest.get("sha256") != hashlib.sha256(content).hexdigest():
        raise ValueError("Export de la carte refusé : l'empreinte ne correspond pas.")
    document: dict[str, Any] = json.loads(content)
    _check_format(document)
    return document
