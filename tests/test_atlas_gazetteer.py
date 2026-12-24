"""Canadian and Australian registries: a directory of installations that confirms and places sites already on the
map, and never creates one. Invented companies and towns, with the real headers and encodings of the files."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest

from goulot.atlas import export as atlas_export
from goulot.atlas import store
from goulot.atlas.names import distinctive, same_company
from goulot.atlas.registries import ImportReport, RegistryError
from goulot.atlas.registries.gazetteer import (
    GazetteerReport,
    Installation,
    confirm_country,
    confirm_site,
    import_gazetteer,
    match_installation,
)
from goulot.cli import atlas as atlas_cli
from goulot.cli import check_sources
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.settings import Settings
from tests.atlas_helpers import NOW, add_test_capacity, add_test_site, atlas_db, fixture_products
from tests.test_prices import client

FIXTURES = Path(__file__).parent / "fixtures" / "atlas"
NPRI = (FIXTURES / "npri.csv").read_bytes()
NPI = (FIXTURES / "npi.csv").read_bytes()
NEXT_DAY = NOW + timedelta(days=1)
LAT, LON = 45.0, -73.0
KM = 1 / 111.195  # degrees of latitude


class Web:
    """One file behind every address, whatever it holds."""

    def __init__(self, content: bytes = NPRI, status: int = 200) -> None:
        self.content, self.status = content, status
        self.seen: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append(request)
        return httpx2.Response(self.status, content=self.content)


def read(db: Database, content: bytes = NPRI, registry: str = "npri", now: Any = NOW) -> GazetteerReport:
    return import_gazetteer(db, client(Web(content)), registry, now)


def npri(*plants: dict[str, str]) -> bytes:
    """The fixture's header, then these plants; what is not said is a chemical plant of Acme at the test point."""
    header = next(csv.reader(io.StringIO(NPRI.decode("cp1252"))))
    short = [h.split("/")[0].strip() for h in header]
    usual = {"Year of last filed report": "2024", "NPRI ID": "1", "Company Name": "ACME CHEMICALS B.V.",
             "Facility Name": "Acme Works", "NAICS": "325110", "NAICS Code Title (English)": "Petrochemicals",
             "City": "Port-Exemple", "Province": "QC", "Latitude": str(LAT), "Longitude": str(LON)}
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for plant in plants:
        writer.writerow([{**usual, **plant}[column] for column in short])
    return out.getvalue().encode("cp1252")


def north(km: float, number: str = "1", **columns: str) -> dict[str, str]:
    return {"NPRI ID": number, "Latitude": str(LAT + km * KM), **columns}


def site(db: Database, *, precision: str | None = None, operator: str | None = "Acme Chemicals", km: float | None = 0.0,
         country: str = "CA", city: str = "", name: str = "Acme Montreal") -> int:
    with db.transaction() as conn:
        site_id = add_test_site(conn, name=name, operator=operator, country=country, city=city,
                                lat=None if km is None else LAT + km * KM, lon=None if km is None else LON)
        if precision:
            conn.execute("UPDATE atlas_sites SET precision = ? WHERE id = ?", (precision, site_id))
    return site_id


def rows(db: Database, sql: str) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(sql)]


def installations(db: Database) -> dict[str, dict[str, Any]]:
    return {r["registry_id"]: r for r in rows(db, "SELECT * FROM atlas_installations")}


def one_site(db: Database, site_id: int) -> dict[str, Any]:
    return next(r for r in rows(db, "SELECT * FROM atlas_sites") if r["id"] == site_id)


def matched(db: Database, site_id: int) -> str | None:
    with db.connect() as conn:
        found: Installation | None = match_installation(conn, site_id)
    return found.registry_id if found else None


def confirm(db: Database, site_id: int, now: Any = NOW) -> bool:
    with db.transaction() as conn:
        return confirm_site(conn, site_id, now)


def dump(db: Database) -> str:
    with db.connect() as conn:
        return "\n".join(conn.iterdump())


def linked(db: Database, site_id: int) -> list[tuple[str, float]]:
    return [(r["url"], r["reliability"]) for r in rows(
        db, "SELECT l.site_id, s.url, s.reliability FROM atlas_site_sources l JOIN atlas_sources s "
            "ON s.id = l.source_id WHERE l.field = '' ORDER BY s.id") if r["site_id"] == site_id]


# --- the four tests of the brief --------------------------------------------------------------------------
def test_registry_installation_confirms_site_within_5km(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(2.0, "77")))
    plant = site(db)
    assert matched(db, plant) == "77"
    assert confirm(db, plant)
    after = one_site(db, plant)
    assert json.loads(after["registry_ids_json"]) == {"npri": "77"}
    assert (store.map_source("npri")["url"], 0.9) in linked(db, plant)
    assert after["city"] == "Port-Exemple" and after["province"] == "QC"
    assert (after["name"], after["operator"], after["status"]) == ("Acme Montreal", "Acme Chemicals", "operating")


def test_installation_6km_away_not_matched(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(6.0)))
    plant = site(db)
    before = dump(db)
    assert matched(db, plant) is None and not confirm(db, plant)
    assert dump(db) == before


def test_gazetteer_never_creates_product_sites(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    plant = site(db)
    with db.transaction() as conn:
        add_test_capacity(conn, plant, 10.0, "t/y")
    before = rows(db, "SELECT * FROM atlas_sites"), rows(db, "SELECT * FROM atlas_capacities")
    read(db)
    read(db, NPI, "npi")
    assert (rows(db, "SELECT * FROM atlas_sites"), rows(db, "SELECT * FROM atlas_capacities")) == before
    assert installations(db)


@pytest.mark.parametrize(("content", "words"), [
    (b"PK\x03\x04rest of a zip", "archive refusée"),
    (b"\n <!DOCTYPE html><html>Temporary disruption</html>", "page web"),
    (b"", "colonne"),
])
def test_registry_with_archive_only_is_refused(tmp_path: Path, content: bytes, words: str) -> None:
    db = atlas_db(tmp_path)
    before = dump(db)
    with pytest.raises(RegistryError, match=words):
        read(db, content)
    assert dump(db) == before


# --- reading ------------------------------------------------------------------------------------------------
def test_canadian_file_read_by_english_header_in_cp1252(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    web = Web()
    report = import_gazetteer(db, client(web), "npri", NOW)
    assert report == GazetteerReport(read=13, kept=7, unreadable=2)
    assert [str(r.url) for r in web.seen] == [str(httpx2.URL(store.map_source("npri")["url"]))]
    found = installations(db)
    assert set(found) == {"1001", "1002", "1005", "1006", "1007", "1009", "1010"}
    first = found["1001"]
    source = first.pop("source_id")
    assert first == {"registry": "npri", "registry_id": "1001", "name": "Usine Été", "operator": "Borealis Example Inc.",
                     "country_iso2": "CA", "city": "Port-Exemple", "province": "QC", "lat": 46.3, "lon": -72.5,
                     "activity_code": "325110", "activity_label": "Petrochemical manufacturing", "last_year": 2024}
    assert found["1007"]["operator"] == "Lakeside Chemical Company Ltd"  # written twice: the last one wins
    assert found["1010"]["city"] == ""
    [row] = [r for r in rows(db, "SELECT * FROM atlas_sources") if r["id"] == source]
    assert row["url"] == store.map_source("npri")["url"] and row["read_on"] == "2026-12-23"
    assert row["publisher"] == "Environnement et Changement climatique Canada, INRP" and row["reliability"] == 0.9


def test_australian_leading_zero_and_double_year_kept(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    assert read(db, NPI, "npi") == GazetteerReport(read=12, kept=8, unreadable=1)
    found = installations(db)
    assert set(found) == {"EX001", "EX002", "EX003", "EX004", "EX005", "EX006", "EX007", "EX012"}
    assert found["EX001"]["activity_code"] == "0700" and found["EX001"]["last_year"] == 2025
    assert found["EX002"]["last_year"] == 2015
    assert (found["EX001"]["operator"], found["EX001"]["name"]) == ("Southern Example Gas Pty Ltd", "Harbour LNG")
    assert (found["EX001"]["country_iso2"], found["EX001"]["province"]) == ("AU", "QLD")
    assert found["EX001"]["lat"] == -23.8
    without_mark = atlas_db(tmp_path / "other")
    assert read(without_mark, NPI.removeprefix(b"\xef\xbb\xbf"), "npi").kept == 8


def test_wells_and_old_facilities_left_out(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db)
    assert not {"1003", "1004", "1011"} & set(installations(db))  # too old, a well, a food plant
    read(db, NPI, "npi")
    assert not {"EX008", "EX009", "EX010"} & set(installations(db))


def test_missing_column_or_half_the_rows_changes_nothing(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    plants = [north(0, str(n)) for n in range(6)]
    read(db, npri(*plants))
    before = dump(db)
    broken = NPRI.replace(b"NPRI ID /", b"Number /", 1)
    for content, words in ((broken, "NPRI ID"), (npri(), "aucune installation"),
                           (npri(*plants[:2]), "moins de la moitié")):
        with pytest.raises(RegistryError, match=words):
            read(db, content, now=NEXT_DAY)
        assert dump(db) == before
    assert read(db, npri(*plants[:3]), now=NEXT_DAY).kept == 3  # half is enough
    assert len(installations(db)) == 6  # a row gone from the file stays, with its older source
    assert installations(db)["5"]["source_id"] != installations(db)["0"]["source_id"]
    assert read(db, npri(*plants[:2]), now=NEXT_DAY).kept == 2  # compared with the last reading, not the whole table


@pytest.mark.parametrize("failure", [404, 503, httpx2.ConnectError])
def test_one_request_no_second_try(tmp_path: Path, failure: type[Exception] | int) -> None:
    seen: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if isinstance(failure, int):
            return httpx2.Response(failure)
        raise failure("secret words of the server", request=request)

    with pytest.raises(RegistryError) as caught:
        import_gazetteer(atlas_db(tmp_path), client(answer), "npri", NOW)
    assert len(seen) == 1 and "secret" not in str(caught.value)


def test_reading_twice_changes_nothing(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(2.0)))
    plant = site(db)
    confirm(db, plant)
    before = dump(db)
    assert read(db, npri(north(2.0))) == GazetteerReport(read=1, kept=1, unreadable=0)
    assert confirm(db, plant) and dump(db) == before
    read(db, npri(north(2.0)), now=NEXT_DAY)  # another day: the registry's file is linked once all the same
    confirm(db, plant, NEXT_DAY)
    assert [url for url, _ in linked(db, plant)].count(store.map_source("npri")["url"]) == 1


# --- matching -----------------------------------------------------------------------------------------------
def test_registry_number_already_known_wins(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(0.1, "1"), north(200.0, "2", **{"Company Name": "Unrelated"})))
    plant = site(db, precision="city")
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET registry_ids_json = '{\"npri\": \"2\"}' WHERE id = ?", (plant,))
    assert matched(db, plant) == "2"


def test_closest_installation_for_an_exact_site(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(4.0, "1"), north(-1.0, "2")))
    assert matched(db, site(db)) == "2"
    assert matched(db, site(db, country="US")) is None


def test_group_legal_and_facility_names_count(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(1.0, **{"Company Name": "Numbered 123 Holdings", "Facility Name": "Borealis Works"})))
    plant = site(db, operator="Somebody Else")
    assert matched(db, plant) is None
    for column, value in (("group_name", "Borealis"), ("legal_names_json", '["Borealis Ltd"]')):
        with db.transaction() as conn:
            conn.execute("UPDATE atlas_sites SET group_name = NULL, legal_names_json = '[]' WHERE id = ?", (plant,))
            conn.execute(f"UPDATE atlas_sites SET {column} = ? WHERE id = ?",  # noqa: S608 - names of this test
                         (value, plant))
        assert matched(db, plant) == "1"


def test_city_level_site_matched_only_when_alone(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(20.0, "1")))
    plant = site(db, precision="city")
    assert matched(db, plant) == "1"
    assert confirm(db, plant)
    after = one_site(db, plant)
    assert (after["precision"], after["lat"], after["lon"]) == ("exact", LAT + 20 * KM, LON)
    read(db, npri(north(20.0, "1"), north(-10.0, "2")))
    other = site(db, precision="city")
    assert matched(db, other) is None
    far = atlas_db(tmp_path / "far")
    read(far, npri(north(31.0)))
    assert matched(far, site(far, precision="city")) is None


def test_site_without_coordinates_matched_by_town_and_company(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(0, "1", City="Trois-Rivières"), north(0, "2", City="Elsewhere")))
    plant = site(db, km=None, city="TROIS-RIVIERES")
    assert matched(db, plant) == "1"
    assert confirm(db, plant)
    after = one_site(db, plant)
    assert (after["precision"], after["lat"], after["lon"]) == ("exact", LAT, LON)
    assert after["city"] == "TROIS-RIVIERES" and after["province"] == "QC"  # only empty fields are filled
    assert matched(db, site(db, km=None, city="")) is None
    read(db, npri(north(0, "1", City="Trois-Rivières"), north(0, "3", City="Trois-Rivières")))
    assert matched(db, site(db, km=None, city="Trois-Rivières")) is None


def test_exact_site_keeps_its_own_coordinates(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(2.0)))
    plant = site(db, city="Kept Town")
    assert confirm(db, plant)
    after = one_site(db, plant)
    assert (after["lat"], after["lon"], after["precision"], after["city"]) == (LAT, LON, "exact", "Kept Town")


def test_merged_site_is_skipped(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(0)))
    kept, gone = site(db), site(db)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET merged_into = ? WHERE id = ?", (kept, gone))
    before = dump(db)
    assert not confirm(db, gone) and dump(db) == before


def test_value_filled_on_a_later_reading_links_that_days_file(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    plant = site(db)

    def read_on() -> list[str]:
        return [r["read_on"] for r in rows(
            db, "SELECT s.url, s.read_on FROM atlas_site_sources l JOIN atlas_sources s ON s.id = l.source_id "
                "ORDER BY s.id") if r["url"] == store.map_source("npri")["url"]]

    for day, town in ((0, ""), (1, "Port-Exemple"), (2, "Port-Exemple")):  # the third reading changes nothing
        read(db, npri(north(1.0, City=town)), now=NOW + timedelta(days=day))
        assert confirm(db, plant, NOW + timedelta(days=day))
    assert one_site(db, plant)["city"] == "Port-Exemple"
    assert read_on() == ["2026-12-23", "2026-12-24"]


# --- one installation, one site -----------------------------------------------------------------------------
def confirm_all(db: Database) -> int:
    with db.transaction() as conn:
        return confirm_country(conn, "npri", NOW).confirmed


def numbers(db: Database) -> dict[str, str | None]:
    return {r["name"]: json.loads(r["registry_ids_json"]).get("npri")
            for r in rows(db, "SELECT name, registry_ids_json FROM atlas_sites")}


@pytest.mark.parametrize("order", [1, -1])
def test_one_installation_is_never_given_to_two_sites(tmp_path: Path, order: int) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(0, "1")))
    for name, km in [("South", -20.0), ("North", 20.0)][::order]:
        site(db, name=name, precision="city", km=km)
    assert confirm_all(db) == 0 and numbers(db) == {"South": None, "North": None}
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET registry_ids_json = '{\"npri\": \"1\"}' WHERE name = 'South'")
    assert confirm_all(db) == 1 and numbers(db) == {"South": "1", "North": None}

    # North has two installations around it and takes the one of its town: South is then alone with the other.
    two = atlas_db(tmp_path / "two")
    read(two, npri(north(0, "1"), north(20.0, "2", City="Two Town")))
    for name, km, town in [("South", -15.0, ""), ("North", 10.0, "Two Town")][::order]:
        site(two, name=name, precision="city", km=km, city=town)
    assert confirm_all(two) == 2 and numbers(two) == {"South": "1", "North": "2"}


@pytest.mark.parametrize("order", [1, -1])
def test_exact_site_comes_before_a_city_level_one(tmp_path: Path, order: int) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(0, "1")))
    for name, km, precision in [("Point", 1.0, "exact"), ("Town", 10.0, "city")][::order]:
        site(db, name=name, km=km, precision=precision)
    assert confirm_all(db) == 1 and numbers(db) == {"Point": "1", "Town": None}


@pytest.mark.parametrize("order", [1, -1])
def test_neighbouring_plants_of_one_company_each_keep_their_own(tmp_path: Path, order: int) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(0.5, "1"), north(2.5, "2")))
    for name, km in [("South", 0.0), ("North", 3.0)][::order]:
        site(db, name=name, km=km)
    assert confirm_all(db) == 2 and numbers(db) == {"South": "1", "North": "2"}

    towns = atlas_db(tmp_path / "towns")
    read(towns, npri(north(0, "1", City="One Town"), north(10.0, "2", City="Two Town")))
    for name, km, town in [("South", 1.0, "One Town"), ("North", 9.0, "Two Town")][::order]:
        site(towns, name=name, precision="city", km=km, city=town)
    assert confirm_all(towns) == 2 and numbers(towns) == {"South": "1", "North": "2"}


def test_operator_comes_before_the_name_of_the_facility(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    other = north(1.0, "2", **{"Company Name": "Somebody Else", "Facility Name": "Acme"})
    read(db, npri(north(4.0, "1"), other))
    assert matched(db, site(db)) == "1"
    alone = atlas_db(tmp_path / "alone")
    read(alone, npri(other))
    assert matched(alone, site(alone)) == "2"


def test_facility_named_after_its_town_says_no_company(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(1.0, City="Exampleton",
                        **{"Company Name": "Unrelated", "Facility Name": "Exampleton Refinery"})))
    assert matched(db, site(db, operator="Exampleton Ltd")) is None


def test_only_one_in_the_same_town_is_chosen_among_several(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(5.0, "1", City="Near Town"), north(10.0, "2", City="Other Town")))
    assert matched(db, site(db, precision="city", city="Other Town")) == "2"
    assert matched(db, site(db, precision="city", city="Third Town")) is None
    read(db, npri(north(5.0, "1", City="Other Town"), north(10.0, "2", City="Other Town")))
    assert matched(db, site(db, precision="city", city="Other Town")) is None


def test_registry_number_missing_from_the_table_is_never_replaced(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(0.5, "1")))
    plant = site(db, precision="city")
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET registry_ids_json = '{\"npri\": \"999\"}' WHERE id = ?", (plant,))
    before = dump(db)
    assert matched(db, plant) is None and not confirm(db, plant)
    assert dump(db) == before


# --- names --------------------------------------------------------------------------------------------------
def test_same_company_needs_every_word_of_the_shorter_name() -> None:
    assert same_company("Nova", "NOVA Chemicals Corporation (OBPS)", "CA")
    assert same_company("Acme Chemicals", "ACME CHEMICALS B.V.")
    assert not same_company("Canadian Fertilizers", "Canadian Natural Resources", "CA")
    assert not same_company(None, "Nova") and not same_company("Nova", "")
    assert distinctive("Zorblax Kemi Oy ASA Pte Sdn Bhd KK ULC JSC PJSC OJSC Tbk") == {"zorblax", "kemi"}


def test_one_ordinary_word_in_common_is_not_the_same_company() -> None:
    assert not same_company("Regal Oil", "Regal Metals Corporation", "CA")
    assert not same_company("Exampleton Chemicals", "Exampleton Refining Company", "CA")
    assert not same_company("Compagnie des Mines", "Mines de Cobalt", "CA")
    assert same_company("Acme Chemical", "ACME Chemicals Corporation (OBPS)", "CA")
    assert same_company("Zorblax Polymers", "Zorblax Polymer Inc")
    assert distinctive("Zorblax Coal Operations Australasia") == {"zorblax"}
    assert distinctive("Glass Metal") == {"glass"}  # « ss » stays; « Metal » as « Metals »


def test_country_name_alone_never_makes_a_match() -> None:
    assert not same_company("Canada Inc.", "Canada Ltd", "CA")
    assert distinctive("Acme Australia Pty Ltd", "AU") == {"acme"}
    assert distinctive("Acme Australie", "AU") == {"acme"}
    assert not same_company("Australia Gas", "Australia Minerals", "AU")


# --- what stays private, what is capped ---------------------------------------------------------------------
def test_installations_never_enter_the_export(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    read(db, npri(north(2.0, "77", **{"Facility Name": "Registry Only Name"}), north(900.0, "88")))
    plant = site(db)
    confirm(db, plant)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET check_state = 'ok'")
        atlas_export.export(conn, tmp_path / "out", NOW)
    text = (tmp_path / "out" / atlas_export.MAP_FILE).read_text(encoding="utf-8")
    assert "Registry Only Name" not in text and "installation" not in text and '"88"' not in text
    assert atlas_export.load_export(tmp_path / "out")["sites"][0]["registry_ids"] == {"npri": "77"}


def _large(build: Callable[..., bytes]) -> bytes:
    return build(*[north(0, str(n), **{"Facility Name": "x" * 60_000}) for n in range(200)])  # about 12 MB


def test_large_cap_only_for_the_registries_command(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Path) -> None:
    assert read(atlas_db(tmp_path), _large(npri)).kept == 200
    header, _, _ = NPI.partition(b"\r\n")
    big = header + b"\r\n" + b"".join(b'E%d,A,"%s",1,T,SA,-30,130,0700,Gas,2024/2025\r\n' % (n, b"x" * 60_000)
                                      for n in range(200))
    with pytest.raises(RegistryError, match="trop gros"):
        read(atlas_db(tmp_path / "au"), big, "npi")

    transports: list[Any] = []

    def built(allowlist: Any, transport: Any = None) -> httpx2.Client:
        transports.append(transport)
        return client(Web(NPI if len(transports) == 2 else NPRI))

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(atlas_cli, "build_client", built)
    monkeypatch.setattr(atlas_cli.us_epa, "import_us", lambda *_: ImportReport())
    with store.open_db(settings, create=True).transaction() as conn:
        store.sync_products(conn, fixture_products(), NOW)
    for country in ("ca", "au", "us"):
        cli.main(["atlas", "registries", "--country", country])
    assert [t and t.max_bytes for t in transports] == [25 * 1024 * 1024, 10 * 1024 * 1024, None]


# --- the command and the settings ---------------------------------------------------------------------------
def test_config_addresses_are_the_probed_ones() -> None:
    probed = dict(check_sources.map_targets())
    assert store.map_source("npri")["url"] == probed["carte_inrp_positions"]
    assert store.map_source("npi")["url"] == probed["carte_npi_installations"]


def test_command_confirms_the_sites_of_the_country(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    web = Web()
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(atlas_cli, "build_client", lambda allowlist, **_: client(web))
    cli.main(["atlas", "registries", "--country", "eu"])
    assert "Le portail européen est en panne : à réessayer plus tard." in capsys.readouterr().out
    assert web.seen == []
    with pytest.raises(SystemExit, match="Pas encore de carte sur ce Mac"):
        cli.main(["atlas", "registries", "--country", "ca"])
    db = store.open_db(settings, create=True)
    cli.main(["atlas", "registries", "--country", "ca"])
    last = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Canada"))
    assert last.startswith("Canada : 7 installations retenues sur 13 ; aucun site") and "prête" in last
    assert last.endswith("2 lignes illisibles.")
    with db.transaction() as conn:
        add_test_site(conn, name="Borealis", operator="Borealis Example", country="CA", lat=46.301, lon=-72.5)
        add_test_site(conn, name="Northfield", operator="Northfield Refining", country="CA", city="Sarnia Example")
        add_test_site(conn, name="Unknown", operator="Nobody Known", country="CA", lat=46.3, lon=-72.5)
        add_test_site(conn, name="Elsewhere", operator="Borealis Example", country="US", lat=46.3, lon=-72.5)
    cli.main(["atlas", "registries", "--country", "ca"])
    last = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Canada"))
    assert last == ("Canada : 7 installations retenues sur 13 ; 2 sites confirmés, 1 position précisée ; "
                    "2 lignes illisibles.")
    assert json.loads(rows(db, "SELECT registry_ids_json FROM atlas_sites WHERE name = 'Elsewhere'")[0]
                      ["registry_ids_json"]) == {}
    web.content = b"PK"
    with pytest.raises(SystemExit, match="archive refusée"):
        cli.main(["atlas", "registries", "--country", "ca"])
