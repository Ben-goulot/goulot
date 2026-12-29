"""The volumes American plants declare to the EPA (CDR), read from a file the user unpacked. Invented companies and
towns, with the real column names and ways of writing of the file."""

from __future__ import annotations

import csv
import json
import re
import socket
from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx2
import pytest

from goulot.atlas import checks, shares, store
from goulot.atlas.registries import RegistryError, us_cdr, us_epa
from goulot.atlas.registries.us_cdr import CdrReport, import_cdr, read_cdr
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.settings import Settings
from tests.atlas_helpers import NOW, add_test_capacity, add_test_site, atlas_db, fixture_products
from tests.test_atlas_us_registries import capacities, content, dump, links, rows, sites
from tests.test_prices import client

URL = "https://www.epa.gov/chemical-data-reporting/access-cdr-data"
METHANOL, AMMONIA = "67-56-1", "7664-41-7"
FILE_NAME = "2024 CDR Example Manufacture-Import Information.csv"
YEAR_COLUMN = "2023 DOMESTIC PV"
COLUMNS = ("CHEMICAL ID", "STANDARDIZED PARENT COMPANY NAME", "DOMESTIC PARENT COMPANY NAME", "SITE NAME",
           "SITE ADDRESS LINE1", "SITE CITY", "SITE STATE", "SITE LATITUDE", "SITE LONGITUDE", "EPA-TSCA PROGRAM ID",
           "EPA FACILITY REGISTRY ID", "ACTIVITY", "SITE DUN AND BRADSTREET NUMBER", YEAR_COLUMN)
SECRET_SITE = {column: "CBI" for column in (
    "STANDARDIZED PARENT COMPANY NAME", "DOMESTIC PARENT COMPANY NAME", "SITE NAME", "SITE CITY", "SITE STATE",
    "SITE LATITUDE", "SITE LONGITUDE", "EPA-TSCA PROGRAM ID", "EPA FACILITY REGISTRY ID")}
LATER = NOW + timedelta(days=3)


def line(pid: str = "1001", volume: str = "1,000,000", cas: str = METHANOL, **columns: str) -> dict[str, str]:
    return {
        "CHEMICAL ID": cas, "STANDARDIZED PARENT COMPANY NAME": "Example Holding Corp",
        "DOMESTIC PARENT COMPANY NAME": "Example Holding Corp", "SITE NAME": "Example Chemicals North Plant",
        "SITE ADDRESS LINE1": "CANARY-STREET", "SITE CITY": "PORT EXAMPLE", "SITE STATE": "TX",
        "SITE LATITUDE": "29.25012", "SITE LONGITUDE": "-95.21034", "EPA-TSCA PROGRAM ID": pid,
        "EPA FACILITY REGISTRY ID": f"11000000{pid}", "ACTIVITY": "Manufacture",
        "SITE DUN AND BRADSTREET NUMBER": "CANARY-DUNS", YEAR_COLUMN: volume, **columns}


def write(atlas_dir: Path, lines: Sequence[dict[str, str]], *, folder: str = "cdr-2024",
          header: Sequence[str] = COLUMNS, name: str = FILE_NAME) -> Path:
    path = atlas_dir / "sources" / folder
    path.mkdir(parents=True, exist_ok=True)
    with (path / name).open("w", encoding="cp1252", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(header)
        out.writerows([row.get(column, "") for column in header] for row in lines)
    return path


def base(tmp_path: Path, **products: str) -> Database:
    """A map whose products named here are followed by the CDR."""
    products = products or {"methanol": METHANOL}
    db = atlas_db(tmp_path)
    listed = [replace(p, registries={"cdr": products[p.key]} if p.key in products else {}) for p in fixture_products()]
    with db.transaction() as conn:
        store.sync_products(conn, listed, NOW)
    return db


def run(db: Database, tmp_path: Path, *lines: dict[str, str]) -> CdrReport:
    if lines:
        write(tmp_path, lines)
    return import_cdr(db, tmp_path, NOW)


def known(db: Database, *, name: str, operator: str | None = None, ids: dict[str, str] | None = None,
          lat: float | None = None, lon: float | None = None) -> int:
    with db.transaction() as conn:
        site_id = add_test_site(conn, name=name, operator=operator, country="US", lat=lat, lon=lon)
        conn.execute("UPDATE atlas_sites SET registry_ids_json = ? WHERE id = ?", (json.dumps(ids or {}), site_id))
    return site_id


def numbers(site: dict[str, Any]) -> dict[str, str]:
    found: dict[str, str] = json.loads(site["registry_ids_json"])
    return found


# --- the file ---------------------------------------------------------------------------------------------------
def test_cdr_figure_converted_from_pounds(tmp_path: Path) -> None:
    db = base(tmp_path)
    assert run(db, tmp_path, line()) == CdrReport(folder=2024, year=2023, products=1, plants=1, published=1, created=1)
    [site] = sites(db)
    assert (site["kind"], site["status"], site["confidence"]) == ("plant", "operating", "high")
    assert (site["name"], site["operator"], site["group_name"]) == (
        "Example Chemicals North Plant", "Example Holding Corp", "Example Holding Corp")
    assert (site["country_iso2"], site["city"], site["province"]) == ("US", "Port Example", "TX")
    assert (site["lat"], site["lon"], site["precision"]) == (29.25012, -95.21034, "exact")
    assert numbers(site) == {"cdr": "1001", "frs": "110000001001"}
    [row] = capacities(db)
    assert (row["value"], row["value_low"], row["value_high"]) == (453.6, None, None)
    assert (row["unit"], row["form"], row["basis"], row["year"], row["confidence"]) == (
        "t/y", "", "production", 2023, "high")
    [source] = rows(db, "SELECT * FROM atlas_sources")
    assert (source["url"], source["publisher"], source["reliability"], source["read_on"]) == (
        URL, "US EPA, Chemical Data Reporting", 0.9, "2026-12-23")
    assert links(db, site["id"]) == [(URL, "2026-12-23")]
    [batch] = rows(db, "SELECT * FROM atlas_batches")
    assert (batch["kind"], batch["origin"], batch["product_key"], batch["zone"]) == (
        "registry", "registry", "methanol", "americas")
    assert "CANARY" not in dump(db)


def test_cdr_importer_is_no_maker(tmp_path: Path) -> None:
    db = base(tmp_path)
    report = run(db, tmp_path,
                 line("1", "", ACTIVITY="Import"), line("2", "CBI", ACTIVITY="Import"), line("3", "0"),
                 line("4", "", ACTIVITY="Manufacture"), line("5", "CBI", ACTIVITY=""))
    assert report == CdrReport(folder=2024, year=2023) and sites(db) == []
    # a figure above zero is a production whatever the activity says; a secret one needs to be manufactured
    report = run(db, tmp_path, line("6", "25,000", ACTIVITY="Import"), line("7", "CBI", ACTIVITY="BOTH"),
                 line("8", "cbi", ACTIVITY="manufacture"))
    assert (report.plants, report.published) == (3, 1)


def test_cdr_secret_plant_is_counted_never_placed(tmp_path: Path) -> None:
    db = base(tmp_path)
    secret = line(**SECRET_SITE)
    report = run(db, tmp_path, secret, secret, line("2", **{"SITE STATE": "CBI"}), line("3", **{"SITE NAME": "CBI"}),
                 line("CBI"), line(volume="CBI", ACTIVITY="Import", **SECRET_SITE),
                 line(cas="999-99-9", **SECRET_SITE))
    assert report == CdrReport(folder=2024, year=2023, secret=5)
    assert sites(db) == [] and capacities(db) == []


def test_cdr_parents_and_city_kept_secret_are_left_out(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, tmp_path, line(**{"STANDARDIZED PARENT COMPANY NAME": "CBI", "DOMESTIC PARENT COMPANY NAME": "NA",
                              "SITE CITY": "CBI", "EPA FACILITY REGISTRY ID": "CBI", "SITE LATITUDE": "CBI"}))
    [site] = sites(db)
    assert (site["operator"], site["group_name"], site["city"]) == (site["name"], None, "")
    assert (site["lat"], site["precision"], numbers(site)) == (None, "region", {"cdr": "1001"})


def test_cdr_two_parents(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, tmp_path, line(**{"STANDARDIZED PARENT COMPANY NAME": "Example Foreign SA",
                              "DOMESTIC PARENT COMPANY NAME": "Example America Inc"}))
    [site] = sites(db)
    assert (site["operator"], site["group_name"]) == ("Example America Inc", "Example Foreign SA")


def test_cdr_rows_of_one_plant_add_up_and_unreadable_ones_are_counted(tmp_path: Path) -> None:
    db = base(tmp_path)
    report = run(db, tmp_path, line(volume="2,000,000"), line(volume="1000000"), line("2", "about 5"),
                 line("3", "-5"), line("4", "1.5"), line("5", "1,00"), line("6", "9" * 40))
    assert (report.plants, report.unreadable) == (1, 5)
    assert [c["value"] for c in capacities(db)] == [1360.8]


def test_cdr_secret_part_makes_a_minimum(tmp_path: Path) -> None:
    db = base(tmp_path)
    report = run(db, tmp_path, line(), line(volume="CBI"))
    assert (report.plants, report.published) == (1, 1)
    [row] = capacities(db)
    assert (row["value"], row["value_low"], row["value_high"], row["confidence"]) == (None, 453.6, None, "high")
    assert sites(db)[0]["confidence"] == "high"


def test_cdr_masked_volume_keeps_site_without_capacity(tmp_path: Path) -> None:
    db = base(tmp_path)
    report = run(db, tmp_path, line(volume="CBI"))
    assert report == CdrReport(folder=2024, year=2023, products=1, plants=1, created=1)
    [site] = sites(db)
    [row] = capacities(db)
    assert site["confidence"] == "medium"
    assert (row["value"], row["value_low"], row["value_high"]) == (None, None, None)
    assert (row["basis"], row["year"], row["confidence"]) == ("production", 2023, "medium")
    # a site that already makes the product gains nothing; one that only plans to does
    other = base(tmp_path / "other")
    making = known(other, name="Making", ids={"cdr": "1001"})
    planning = known(other, name="Planning", ids={"cdr": "1002"})
    with other.transaction() as conn:
        add_test_capacity(conn, making, 5, "kt/y")
        add_test_capacity(conn, planning, 5, "kt/y", basis="planned")
    run(other, tmp_path, line(volume="CBI"), line("1002", "CBI"))
    assert [(c["site_id"], c["basis"]) for c in capacities(other)][2:] == [(planning, "production")]


def test_cdr_position_zero_is_unknown(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, tmp_path, line(**{"SITE LATITUDE": "0.0", "SITE LONGITUDE": "0.0"}))
    [site] = sites(db)
    assert (site["lat"], site["lon"], site["precision"], site["issues_json"]) == (None, None, "region", "[]")


@pytest.mark.parametrize(("lat", "lon", "expected"), [
    ("29.250", "-95.210", (29.25, -95.21, "exact")),
    ("29.25", "-95.21034", (29.25, -95.21034, "city")),
    ("29.25012", "95.21034", (29.25012, -95.21034, "exact")),  # written without its western sign, as in the TRI
    ("129.25012", "-95.21034", (None, None, "region")),
    ("CBI", "CBI", (None, None, "region")),
])
def test_cdr_position_and_its_precision(tmp_path: Path, lat: str, lon: str, expected: tuple[object, ...]) -> None:
    db = base(tmp_path)
    run(db, tmp_path, line(**{"SITE LATITUDE": lat, "SITE LONGITUDE": lon}))
    [site] = sites(db)
    assert (site["lat"], site["lon"], site["precision"]) == expected


def test_cdr_position_outside_the_country_is_not_kept(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, tmp_path, line(**{"SITE LATITUDE": "46.60000", "SITE LONGITUDE": "-2.40000", "SITE STATE": "PR"}))
    [site] = sites(db)
    assert (site["country_iso2"], site["lat"], site["lon"], site["precision"]) == ("PR", None, None, "region")
    assert [note["code"] for note in json.loads(site["issues_json"])] == ["position"]


# --- finding the plant among the known sites -----------------------------------------------------------------------
def test_cdr_site_found_by_its_facility_number(tmp_path: Path) -> None:
    db = base(tmp_path)
    site_id = known(db, name="Known by the TRI", ids={"tri": "X", "frs": "110000001001"})
    report = run(db, tmp_path, line())
    assert (report.created, report.plants) == (0, 1)
    [site] = sites(db)
    assert site["name"] == "Known by the TRI" and numbers(site) == {"tri": "X", "frs": "110000001001", "cdr": "1001"}
    assert (site["city"], site["lat"], site["precision"]) == ("Port Example", 29.25012, "exact")
    assert (URL, "2026-12-23") in links(db, site_id)
    assert [(c["site_id"], c["value"]) for c in capacities(db)] == [(site_id, 453.6)]


def test_cdr_two_companies_under_one_facility_number_are_two_sites(tmp_path: Path) -> None:
    db = base(tmp_path)
    frs = {"EPA FACILITY REGISTRY ID": "110000000077"}
    theirs = known(db, name="Sample Works", operator="Sample Industries", ids={"tri": "X", "frs": "110000000077"})
    other = {**frs, "SITE NAME": "Sample Works", "STANDARDIZED PARENT COMPANY NAME": "Sample Industries",
             "DOMESTIC PARENT COMPANY NAME": "Sample Industries"}
    report = run(db, tmp_path, line("1", "2,000,000", **frs), line("2", **other))  # the other company comes first
    assert (report.plants, report.created) == (2, 1)
    first, second = sites(db)
    assert (first["id"], numbers(first)["cdr"]) == (theirs, "2")
    assert (second["operator"], numbers(second)) == ("Example Holding Corp", {"cdr": "1", "frs": "110000000077"})
    assert {c["site_id"]: c["value"] for c in capacities(db)} == {theirs: 453.6, second["id"]: 907.2}


def test_cdr_facility_number_of_several_sites(tmp_path: Path) -> None:
    db = base(tmp_path)
    frs = {"frs": "110000001001"}
    known(db, name="First", operator="Nobody Alike", ids=frs)
    mine = known(db, name="Second", operator="Example Holding Corp", ids=frs)
    run(db, tmp_path, line())
    assert [numbers(s).get("cdr") for s in sites(db)] == [None, "1001"] and sites(db)[1]["id"] == mine
    other = base(tmp_path / "other")
    lowest = known(other, name="First", operator="Nobody Alike", ids=frs)
    known(other, name="Second", operator="Another Stranger", ids=frs)
    run(other, tmp_path, line())
    assert [s["id"] for s in sites(other) if "cdr" in numbers(s)] == [lowest]


def test_cdr_facility_number_shared_by_strangers_is_given_to_neither(tmp_path: Path) -> None:
    db = base(tmp_path)
    frs = {"EPA FACILITY REGISTRY ID": "110000000077"}
    known(db, name="Somebody Else", operator="Unrelated Partners", ids={"frs": "110000000077"})
    second = {**frs, "SITE NAME": "Sample Works", "STANDARDIZED PARENT COMPANY NAME": "Sample Industries",
              "DOMESTIC PARENT COMPANY NAME": "Sample Industries"}
    report = run(db, tmp_path, line("1", **frs), line("2", **second))
    assert report.created == 2 and "cdr" not in numbers(sites(db)[0])


def test_cdr_near_site_of_the_same_company_is_the_same_plant(tmp_path: Path) -> None:
    db = base(tmp_path)
    near = known(db, name="Holding works", operator="Example Holding", lat=29.26, lon=-95.21)
    report = run(db, tmp_path, line())
    assert report.created == 0 and numbers(sites(db)[0]) == {"cdr": "1001", "frs": "110000001001"}
    assert capacities(db)[0]["site_id"] == near
    for name, others in (("far", [(30.5, "Example Holding")]), ("stranger", [(29.26, "Unrelated Partners")]),
                         ("two", [(29.26, "Example Holding"), (29.24, "Example Holding")])):
        other = base(tmp_path / name)
        for lat, operator in others:
            known(other, name="Works", operator=operator, lat=lat, lon=-95.21)
        assert run(other, tmp_path).created == 1, name


def test_cdr_known_site_takes_one_program_number_only(tmp_path: Path) -> None:
    db = base(tmp_path)
    known(db, name="Holding works", operator="Example Holding", lat=29.25, lon=-95.21)
    report = run(db, tmp_path, line("1"), line("2"))
    assert (report.plants, report.created) == (2, 1)
    assert [numbers(s)["cdr"] for s in sites(db)] == ["1", "2"]
    assert run(db, tmp_path).created == 0 and len(sites(db)) == 2


def test_cdr_merged_sites_add_their_figures_on_the_one_kept(tmp_path: Path) -> None:
    db = base(tmp_path)
    kept = known(db, name="Kept", ids={"cdr": "1"})
    twin = known(db, name="Twin", ids={"cdr": "2"})
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET merged_into = ? WHERE id = ?", (kept, twin))
    run(db, tmp_path, line("1"), line("2", "2,000,000"))
    assert [(c["site_id"], c["value"]) for c in capacities(db)] == [(kept, 1360.8)]
    before = content(db)
    run(db, tmp_path)
    assert content(db) == before


# --- never twice --------------------------------------------------------------------------------------------------
def test_cdr_same_file_twice_changes_nothing(tmp_path: Path) -> None:
    db = base(tmp_path, methanol=METHANOL, ammonia=AMMONIA)
    lines = (line(), line(cas=AMMONIA), line("2", "CBI"))
    first = run(db, tmp_path, *lines)
    assert (first.products, first.plants, first.published, first.created) == (2, 2, 1, 2)
    before = content(db)
    again = import_cdr(db, tmp_path, LATER)
    assert again == replace(first, created=0) and content(db) == before


def test_cdr_corrected_figure_replaces_the_old_one(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, tmp_path, line(), line("2", "CBI"))
    write(tmp_path, [line(volume="3,000,000"), line("2")])
    import_cdr(db, tmp_path, LATER)
    first, second = capacities(db)
    assert (first["value"], second["value"], second["confidence"]) == (1360.8, 453.6, "high")
    dates = {r["id"]: r["read_on"] for r in rows(db, "SELECT * FROM atlas_sources")}
    assert dates[first["source_id"]] == "2026-12-26"
    # a figure that turns secret is not another figure; a minimum is
    write(tmp_path, [line(volume="CBI"), line("2"), line("2", "CBI")])
    import_cdr(db, tmp_path, LATER)
    first, second = capacities(db)
    assert (first["value"], second["value"], second["value_low"]) == (1360.8, None, 453.6)


def test_cdr_figure_of_another_source_stays_alone(tmp_path: Path) -> None:
    db = base(tmp_path)
    site_id = known(db, name="Known", ids={"cdr": "1001"})
    with db.transaction() as conn:
        add_test_capacity(conn, site_id, 5, "kt/y", year=2023, basis="production")
    before = capacities(db)
    report = run(db, tmp_path, line())
    assert (report.other_source, report.plants) == (1, 1) and capacities(db) == before
    # another year, or a row of another source that says no figure: ours is added beside
    other = base(tmp_path / "other")
    site_id = known(other, name="Known", ids={"cdr": "1001"})
    with other.transaction() as conn:
        add_test_capacity(conn, site_id, 5, "kt/y", year=2022, basis="production")
        add_test_capacity(conn, site_id, 5, "kt/y", year=2023, basis="production")
        conn.execute("UPDATE atlas_capacities SET value = NULL WHERE year = 2023")
    assert run(other, tmp_path).other_source == 0
    assert [c["value"] for c in capacities(other)] == [5, None, 453.6]


def test_cdr_volume_counts_once_in_the_share(tmp_path: Path) -> None:
    db = base(tmp_path)
    site_id = known(db, name="Known by the TRI", ids={"tri": "X", "frs": "110000001001"})
    with db.transaction() as conn:
        add_test_capacity(conn, site_id, 0, "t/y")
        conn.execute("UPDATE atlas_capacities SET value = NULL")  # the TRI's row: no figure
        source = store.add_source(conn, "https://www.usgs.gov/x", "Test", "2026-12-23")
        store.add_world_total(conn, "methanol", 2023, 1000, "t/y", "", "production", source)
    run(db, tmp_path, line())
    run(db, tmp_path)
    with db.transaction() as conn:
        checks.run_checks(conn, None, NOW)
        share = shares.product_share(conn, "methanol", 2023)
    assert (share.basis, share.placed, share.sites) == ("production", 453.6, 1)
    assert share.placed_pct == pytest.approx(45.36)


def test_cdr_figure_takes_the_form_that_is_a_substance_of_its_own(tmp_path: Path) -> None:
    db = base(tmp_path)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_products SET unit = 'b/d', form_factors_json = '{\"h3po4\": 0.724}' "
                     "WHERE key = 'methanol'")
    run(db, tmp_path, line())
    assert [(c["form"], c["unit"], c["value"]) for c in capacities(db)] == [("h3po4", "t/y", 453.6)]


# --- the folder and its file -----------------------------------------------------------------------------------------
def test_cdr_file_in_cp1252_is_read(tmp_path: Path) -> None:
    folder = write(tmp_path, [line(**{"SITE NAME": "Example – Société Works"})])
    assert b"\x96" in (folder / FILE_NAME).read_bytes()
    found = read_cdr(folder, [METHANOL])
    [volume] = found.volumes[METHANOL]
    assert (volume.name, volume.pounds, volume.year, volume.masked) == (
        "Example – Société Works", 1_000_000, 2023, False)
    assert found.year == 2023


def test_cdr_only_the_manufacture_file_of_the_newest_folder_is_read(tmp_path: Path) -> None:
    write(tmp_path, [line("old")], folder="cdr-2020")
    write(tmp_path, [line("total")], name="2024 CDR Example National Totals.csv")
    write(tmp_path, [line("2001")], folder="cdr-2024/2024-cdr-example-data")  # as a double-click leaves it
    (tmp_path / "sources" / "cdr-2024" / "example.zip").write_bytes(b"PK")  # the archive may stay beside
    db = base(tmp_path)
    run(db, tmp_path)
    assert [numbers(s)["cdr"] for s in sites(db)] == ["2001"]


def test_cdr_folder_absent_is_said_and_import_goes_on(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RegistryError, match="dossier « sources/cdr-2024 » absent, l'import continue sans eux"):
        import_cdr(base(settings.atlas_dir.parent / "apart"), settings.atlas_dir, NOW)
    out = command(settings, monkeypatch, capsys)
    assert "Volumes américains : dossier « sources/cdr-2024 » absent, l'import continue sans eux." in out
    assert "Contrôles :" in out


def test_cdr_archive_left_zipped_is_refused(tmp_path: Path) -> None:
    db = base(tmp_path)
    for folder in ("sources", "sources/cdr-2024"):
        place = tmp_path / folder
        place.mkdir(parents=True, exist_ok=True)
        (place / "2024-cdr-example.zip").write_bytes(b"PK\x03\x04 never opened")
        with pytest.raises(RegistryError, match="double-cliquez l'archive pour la décompresser"):
            run(db, tmp_path)
        (place / "2024-cdr-example.zip").unlink()
    assert sites(db) == []


@pytest.mark.parametrize("header", [
    [c for c in COLUMNS if c != "SITE STATE"],
    [c for c in COLUMNS if c != YEAR_COLUMN],
    [*COLUMNS, "2019 DOMESTIC PV"],
    [*COLUMNS, "SITE NAME"],
])
def test_cdr_unknown_columns_are_said(tmp_path: Path, header: list[str]) -> None:
    db = base(tmp_path)
    write(tmp_path, [line()], header=header)
    with pytest.raises(RegistryError, match=r"fichier non reconnu.*l'import continue sans eux"):
        run(db, tmp_path)
    assert sites(db) == []


def test_cdr_file_missing_double_or_too_large_is_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = base(tmp_path)
    (tmp_path / "sources" / "cdr-2024").mkdir(parents=True)
    with pytest.raises(RegistryError, match=r"Manufacture-Import Information\.csv » absent"):
        run(db, tmp_path)
    write(tmp_path, [line()])
    write(tmp_path, [line()], name=f"copy {FILE_NAME}")
    with pytest.raises(RegistryError, match="plusieurs fichiers"):
        run(db, tmp_path)
    (tmp_path / "sources" / "cdr-2024" / f"copy {FILE_NAME}").unlink()
    monkeypatch.setattr(us_cdr, "MAX_FILE_BYTES", 100)

    def never(*args: object, **kwargs: object) -> None:
        raise AssertionError("opened")

    monkeypatch.setattr(Path, "open", never)
    with pytest.raises(RegistryError, match="trop gros"):
        read_cdr(tmp_path / "sources" / "cdr-2024", [METHANOL])


def test_cdr_broken_text_is_said(tmp_path: Path) -> None:
    folder = write(tmp_path, [])
    with (folder / FILE_NAME).open("a", encoding="cp1252") as handle:
        handle.write('"' + "x" * 200_000)
    with pytest.raises(RegistryError, match="fichier non reconnu"):
        read_cdr(folder, [METHANOL])


# --- the command and the network ------------------------------------------------------------------------------------
def refusing(status: int, request: httpx2.Request) -> httpx2.Response:
    assert request.url.host == "data.epa.gov", request.url
    return httpx2.Response(status)


def command(settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
            status: int = 403, followed: tuple[str, ...] = ("methanol",)) -> str:
    """`atlas registries --country us` with a TRI that answers `status` for every product it follows."""
    settings.atlas_dir.mkdir(parents=True, exist_ok=True)
    with store.open_db(settings, create=True).transaction() as conn:
        listed = [replace(p, registries={**({"tri": "0000001"} if p.key in followed else {}),
                                         **({"cdr": METHANOL} if p.key == "methanol" else {})})
                  for p in fixture_products()]
        store.sync_products(conn, listed, NOW)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(atlas_cli, "build_client", lambda allowlist: client(partial(refusing, status)))
    cli.main(["atlas", "registries", "--country", "us"])
    return capsys.readouterr().out


def test_cdr_command_says_what_it_read_after_a_failed_tri(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                          capsys: pytest.CaptureFixture[str]) -> None:
    write(settings.atlas_dir, [line(), line("2", "CBI"), line(**SECRET_SITE), line("3", "?")])
    out = command(settings, monkeypatch, capsys)
    assert "Erreurs :" in out
    assert ("Volumes américains (CDR 2024, année 2023) : 1 produit, 2 usines dont 1 avec un volume publié ; "
            "2 nouvelles.\nMis de côté : 1 déclaration sans usine nommée, 1 volume illisible.") in out
    assert out.index("Erreurs :") < out.index("Volumes américains") < out.index("Contrôles :")
    out = command(settings, monkeypatch, capsys)
    assert "0 nouvelle." in out and not re.search("déjà donné", out)


def test_cdr_opens_no_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*args: object, **kwargs: object) -> None:
        raise AssertionError("a connection was opened")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "getaddrinfo", refused)
    assert run(base(tmp_path), tmp_path, line()).created == 1
    assert not store.map_allowlist().allows("www.epa.gov")
    assert store.map_source("epa_cdr")["hosts"] == []
    assert store.map_source("epa_cdr")["licence"] == "domaine public (États-Unis)"


# --- two numbers, two towns: two plants -------------------------------------------------------------------------
def shares_of(db: Database) -> tuple[list[tuple[int, int, str]], float, int]:
    """(probable duplicates, amount placed, sites counted)."""
    with db.transaction() as conn:
        report = checks.run_checks(conn, None, NOW)
        share = shares.product_share(conn, "methanol", 2023)
    return list(report.duplicates), share.placed, share.sites


@pytest.mark.parametrize("registry", ["cdr", "tri"])
def test_cdr_two_plants_of_one_company_both_count(tmp_path: Path, registry: str) -> None:
    db = base(tmp_path)
    frs = "110000000077"
    ids = [{registry: number, "frs": frs} for number in ("1001", "1002")]
    first = known(db, name="North", operator="Sample Industries", ids=ids[0], lat=29.25, lon=-95.21)
    second = known(db, name="South", operator="Sample Industries", ids=ids[1], lat=29.26, lon=-95.21)
    with db.transaction() as conn:
        for site_id in (first, second):
            add_test_capacity(conn, site_id, 453.6, "t/y", year=2023, basis="production")
    assert shares_of(db) == ([], 907.2, 2)


def test_cdr_plant_without_position_keeps_off_the_site_of_another_town(tmp_path: Path) -> None:
    db = base(tmp_path)
    far = known(db, name="Holding works", operator="Example Holding")
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET city = 'Other Town' WHERE id = ?", (far,))
        add_test_capacity(conn, far, 1, "t/y")
    nowhere = {"SITE LATITUDE": "0.0", "SITE LONGITUDE": "0.0"}
    assert run(db, tmp_path, line(**nowhere)).created == 1
    assert "cdr" not in numbers(sites(db)[0]) and shares_of(db)[0] == []
    other = base(tmp_path / "same")
    near = known(other, name="Holding works", operator="Example Holding")
    with other.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET city = 'PortExample' WHERE id = ?", (near,))
        add_test_capacity(conn, near, 1, "t/y")
    assert run(other, tmp_path).created == 0


# --- placed at its town -------------------------------------------------------------------------------------------
NOWHERE = {"SITE LATITUDE": "0.0", "SITE LONGITUDE": "0.0"}


def neighbour(pid: str, lat: str, lon: str = "-95.00000", **columns: str) -> dict[str, str]:
    """A plant of the same town that makes a substance the map does not follow."""
    return line(pid, cas="999-99-9", **{"SITE LATITUDE": lat, "SITE LONGITUDE": lon, **columns})


def placed(tmp_path: Path, *others: dict[str, str]) -> tuple[object, ...]:
    db = base(tmp_path)
    run(db, tmp_path, line("1", **NOWHERE), *others)
    [site] = sites(db)
    return site["lat"], site["lon"], site["precision"]


def test_cdr_plant_without_position_is_placed_at_its_town(tmp_path: Path) -> None:
    three = [neighbour("2", "29.00000"), neighbour("3", "29.02000"), neighbour("4", "29.10000"),
             neighbour("2", "31.00000"),  # one position per program number
             neighbour("5", "33.00000", **{"SITE CITY": "Another Town"}),
             neighbour("6", "33.00000", **{"SITE STATE": "LA"})]
    assert placed(tmp_path / "three", *three) == (29.02, -95.0, "city")
    assert placed(tmp_path / "spelled", neighbour("2", "29.0", **{"SITE CITY": "PortExample"})) == (
        29.0, -95.0, "city")
    far = [neighbour("2", "29.00000"), neighbour("3", "29.00000"), neighbour("4", "29.36000")]
    assert placed(tmp_path / "far", *far) == (None, None, "region")
    assert placed(tmp_path / "alone") == (None, None, "region")
    assert placed(tmp_path / "outside", neighbour("2", "46.60000", "-2.40000")) == (None, None, "region")


def test_cdr_town_placement_moves_nothing_the_second_time(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, tmp_path, line("1", **NOWHERE), neighbour("2", "29.00000"))
    before = content(db)
    write(tmp_path, [line("1", **NOWHERE), neighbour("2", "29.01000")])
    import_cdr(db, tmp_path, LATER)
    assert content(db) == before


# --- the nearest, another archive, a TRI that stops --------------------------------------------------------------
def test_cdr_nearest_program_number_takes_the_site(tmp_path: Path) -> None:
    db = base(tmp_path)
    near = known(db, name="Holding works", operator="Example Holding", lat=29.25, lon=-95.21)
    further = {"SITE LATITUDE": "29.28000", "SITE LONGITUDE": "-95.21000"}
    nearer = {"SITE LATITUDE": "29.25010", "SITE LONGITUDE": "-95.21000"}
    report = run(db, tmp_path, line("1", "2,000,000", **further), line("2", **nearer))
    assert (report.plants, report.created) == (2, 1)
    assert [numbers(s)["cdr"] for s in sites(db)] == ["2", "1"]
    assert {c["site_id"]: c["value"] for c in capacities(db)} == {near: 453.6, sites(db)[1]["id"]: 907.2}


def test_cdr_unknown_distance_comes_after_a_known_one(tmp_path: Path) -> None:
    db = base(tmp_path)
    known(db, name="Holding works", operator="Example Holding", lat=29.25, lon=-95.21)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET city = 'Port Example'")
        add_test_capacity(conn, 1, 1, "t/y")
    nowhere = {"SITE LATITUDE": "0.0", "SITE LONGITUDE": "0.0", "SITE CITY": "Port Example"}
    elsewhere = {"SITE CITY": "Far Town", "SITE LATITUDE": "29.28000"}
    run(db, tmp_path, line("1", **nowhere), line("2", **elsewhere))
    assert [numbers(s)["cdr"] for s in sites(db)] == ["2", "1"]


@pytest.mark.parametrize(("folder", "words"), [
    ("sources", "dossier « sources/cdr-2024 » absent"),
    ("sources/cdr-2024", r"Manufacture-Import Information\.csv » absent"),
])
def test_cdr_another_archive_is_nobodys_business(tmp_path: Path, folder: str, words: str) -> None:
    db = base(tmp_path)
    (tmp_path / folder).mkdir(parents=True)
    (tmp_path / folder / "holiday-pictures.zip").write_bytes(b"PK")
    with pytest.raises(RegistryError, match=words):
        run(db, tmp_path)
    (tmp_path / folder / "2024-CDR-Example.ZIP").write_bytes(b"PK")
    with pytest.raises(RegistryError, match="double-cliquez"):
        run(db, tmp_path)


def test_cdr_is_read_after_a_tri_that_stops(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(us_epa, "PAUSE_S", 0.0)
    monkeypatch.setattr(us_epa, "RETRY_WAIT_S", 0.0)
    write(settings.atlas_dir, [line()])
    out = command(settings, monkeypatch, capsys, status=503, followed=("methanol", "ammonia", "caustic_soda"))
    assert us_epa.SILENT in out
    assert out.index(us_epa.SILENT) < out.index("Volumes américains (CDR 2024")


# --- the two plant names ------------------------------------------------------------------------------------------
def named_site(tmp_path: Path, *, lat: float = 29.2546, product: str = "methanol") -> tuple[Database, CdrReport]:
    """A known site with the plant's name, written under another owner, then the import."""
    db = base(tmp_path)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Sample Harbor Works", operator="Unrelated Partners", country="US",
                                lat=lat, lon=-95.21034, product=product)
        add_test_capacity(conn, site_id, 1, "t/y", product=product)
    return db, run(db, tmp_path, line(**{"SITE NAME": "Sample Harbor Works"}))


def test_cdr_plant_name_finds_the_site_of_another_owner(tmp_path: Path) -> None:
    db, report = named_site(tmp_path / "near")
    assert (report.created, numbers(sites(db)[0])["cdr"]) == (0, "1001")
    for name, far in (("far", {"lat": 29.3045}), ("other", {"product": "ammonia"})):
        db, report = named_site(tmp_path / name, **far)  # type: ignore[arg-type]
        assert (report.created, len(sites(db))) == (1, 2), name


def test_checks_do_not_read_the_plant_names() -> None:
    a, b = (checks.SiteView(id=n, name="Sample Harbor Works", operator=owner, country_iso2="US", lat=29.25, lon=-95.21,
                            products=frozenset({"methanol"}))
            for n, owner in enumerate(("Unrelated Partners", "Example Holding"), 1))
    assert checks.find_duplicates([a, b]) == []
