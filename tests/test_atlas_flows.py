"""Trade flows between countries from customs figures, and the straits on their way: a flow is never invented.
Everything here is made up; only the shape of the answers is the services' own."""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import replace
from datetime import date
from pathlib import Path
from sqlite3 import Connection
from typing import Any

import httpx2
import pytest

from goulot.atlas import export as atlas_export
from goulot.atlas import flows, store
from goulot.atlas.products import AtlasProduct
from goulot.atlas.zones import is_country
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.prices import sources
from goulot.settings import Settings
from tests.atlas_helpers import FIXTURE, NOW, atlas_db, fixture_products
from tests.test_prices import census_page, client

YEAR = 2025
CENSUS_KEY = "c" * 40
REPORTERS = "AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK".split()  # noqa: SIM905
# (reporter, partner) -> (euros, hundreds of kilograms); None: the position is absent from the answer
Figures = dict[tuple[str, str], tuple[float | None, float | None]]
# (country code, country name, ten-digit code, description, unit, value, quantity)
Line = tuple[str, str, str, str, str, float, float]

NAMED = "METHANOL (METHYL ALCOHOL)"


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "CENSUS_RETRY_PAUSE_S", 0.0)


@pytest.fixture
def census_key(fake_keyring: Any) -> None:
    fake_keyring.set_password("goulot", "census", CENSUS_KEY)


def methanol(**more: Any) -> AtlasProduct:
    return replace(next(p for p in fixture_products() if p.key == "methanol"), **more)


def base(tmp_path: Path) -> Database:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        store.sync_products(conn, fixture_products(), NOW)
    return db


def comext(request: httpx2.Request, figures: Figures) -> dict[str, Any]:
    """The JSON-stat 2.0 answer: values at flat positions, row by row, the missing ones absent."""
    asked = request.url.params
    reporters = list(dict.fromkeys(r for r, _ in figures))
    partners = list(dict.fromkeys(p for _, p in figures))
    indicators = ["VALUE_IN_EUROS", "QUANTITY_IN_100KG", "SUPPLEMENTARY_QUANTITY"]
    categories = {"freq": ["A"], "reporter": reporters, "partner": partners, "product": [asked["product"]],
                  "flow": [asked["flow"]], "indicators": indicators, "time": [asked["time"]]}
    value = {}
    for (reporter, partner), amounts in figures.items():
        for indicator, amount in enumerate(amounts):
            if amount is not None:
                at = (reporters.index(reporter) * len(partners) + partners.index(partner)) * 3 + indicator
                value[str(at)] = amount
    return {"version": "2.0", "class": "dataset", "id": list(categories), "size": [len(c) for c in categories.values()],
            "dimension": {name: {"category": {"index": {code: i for i, code in enumerate(codes)}}}
                          for name, codes in categories.items()},
            "value": value}


def census(request: httpx2.Request, lines: list[Line]) -> httpx2.Response:
    if not lines:
        return httpx2.Response(204)
    imports = "/imports/" in request.url.path
    value, quantity, code, desc = (("GEN_VAL_YR", "GEN_QY1_YR", "I_COMMODITY", "I_COMMODITY_LDESC") if imports
                                   else ("ALL_VAL_YR", "QTY_1_YR", "E_COMMODITY", "E_COMMODITY_LDESC"))
    head = [value, quantity, "UNIT_QY1", "CTY_CODE", "CTY_NAME", code, desc, "COMM_LVL", "time"]
    return httpx2.Response(200, json=[head] + [[str(v), str(q), unit, number, name, hs10, text, "HS10", "2025-12"]
                                               for number, name, hs10, text, unit, v, q in lines])


def service(*, eu_in: Figures | None = None, eu_out: Figures | None = None, us_in: list[Line] | None = None,
            us_out: list[Line] | None = None) -> Any:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "ec.europa.eu":
            figures = (eu_in if request.url.params["flow"] == "1" else eu_out) or {}
            if not figures:
                return httpx2.Response(200, json={"id": [], "size": [], "dimension": {}, "value": {}})
            return httpx2.Response(200, json=comext(request, figures))
        assert request.url.host == "api.census.gov", request.url.host
        return census(request, (us_in if "/imports/" in request.url.path else us_out) or [])

    return handler


def run(db: Database, handler: Any, product: AtlasProduct | None = None, seen: list[httpx2.Request] | None = None,
        missing: list[str] | None = None) -> int:
    with db.connect() as conn:
        return flows.import_flows(conn, client(handler, seen), product or methanol(), YEAR, missing=missing)


def stored(db: Database) -> dict[tuple[str, str, str], tuple[float | None, float | None, str]]:
    """(reporter, partner, flow) -> (tonnes, value, currency)."""
    with db.connect() as conn:
        return {(r["reporter_iso2"], r["partner_iso2"], r["flow"]): (r["quantity_t"], r["value"], r["currency"])
                for r in conn.execute("SELECT * FROM atlas_flows")}


def everything(conn: Connection) -> dict[str, list[tuple[Any, ...]]]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")]  # noqa: S608
            for t in tables if t != "schema_migrations"}


def ten(code: str, name: str, value: float, quantity: float, unit: str = "KG", hs10: str = "9999010000",
        desc: str = NAMED) -> Line:
    return (code, name, hs10, desc, unit, value, quantity)


# --- the straits ------------------------------------------------------------------------------------------------
def test_straits_between_china_and_germany() -> None:
    way = flows.straits_between("CN", "DE")
    assert way == ["malacca", "bab_el_mandeb", "suez"]
    back = flows.straits_between("DE", "CN")
    assert back is not None and set(back) == set(way)
    way.append("changed")  # the caller's own list, never the table's
    assert flows.straits_between("CN", "DE") == ["malacca", "bab_el_mandeb", "suez"]
    # Only the reversed pair is in the table: its list, read backwards.
    assert flows.straits_between("CN", "IT") == ["malacca", "bab_el_mandeb", "suez"]
    assert flows.straits_between("FR", "DE") == []


def test_unknown_route_is_none() -> None:
    assert flows.straits_between("RU", "DE") is None  # a country with no region
    assert flows.straits_between("RU", "RU") is None
    assert flows.straits_between("CN", "JP") == []
    assert flows.straits_between("CL", "AU") is None  # two regions without a route
    assert flows.straits_between("US", "DE") is None


# The table writes the Mediterranean as a destination with the name of the delivery zone, `europe_med`.
@pytest.mark.parametrize(("origin", "destination", "way"), [
    ("US", "IT", ["gibraltar"]), ("SA", "IT", ["hormuz", "bab_el_mandeb", "suez"]),
    ("IT", "SA", ["suez", "bab_el_mandeb", "hormuz"]), ("CL", "IT", ["panama", "gibraltar"]),
    ("IT", "CL", ["gibraltar", "panama"]), ("IT", "CN", ["suez", "bab_el_mandeb", "malacca"]),
    ("DE", "IT", ["gibraltar"]), ("IT", "DE", ["gibraltar"]), ("IT", "GR", [])])
def test_the_mediterranean_is_looked_for_under_both_names(origin: str, destination: str, way: list[str]) -> None:
    assert flows.straits_between(origin, destination) == way


# --- Eurostat ---------------------------------------------------------------------------------------------------
def test_comext_positions_read_from_flat_indices(tmp_path: Path) -> None:
    def real(request: httpx2.Request) -> httpx2.Response:
        if request.url.host != "ec.europa.eu":
            return httpx2.Response(204)
        if request.url.params["flow"] == "2":
            return httpx2.Response(200, json={"id": [], "size": [], "dimension": {}, "value": {}})
        answer = comext(request, {("DE", "SA"): (11964, 6.40)})
        assert answer["size"] == [1, 1, 1, 1, 1, 3, 1] and answer["value"] == {"0": 11964, "1": 6.40}
        answer["value"] = {"1": 6.40, "0": 11964}  # as the service writes it
        return httpx2.Response(200, json=answer)

    db = base(tmp_path)
    assert run(db, real) == 1
    assert stored(db) == {("DE", "SA", "import"): (0.64, 11964, "EUR")}

    figures: Figures = {("DE", "SA"): (100, None), ("DE", "CN"): (None, 50), ("FR", "SA"): (None, None),
                        ("FR", "CN"): (700, 30)}
    db = base(tmp_path / "two")
    assert run(db, service(eu_out=figures)) == 3
    assert stored(db) == {("DE", "SA", "export"): (None, 100, "EUR"),  # no quantity: null, never 0
                          ("DE", "CN", "export"): (5.0, None, "EUR"),
                          ("FR", "CN", "export"): (3.0, 700, "EUR")}


def test_partner_aggregates_never_become_countries(tmp_path: Path, census_key: None) -> None:
    eu: Figures = {("DE", partner): (100, 10) for partner in
                   ("EU27_2020", "EXT_EU27_2020", "WORLD", "QP", "ZZ", "SA", "EL", "XS")}
    eu |= {(reporter, "SA"): (100, 10) for reporter in ("CH", "LI", "EU27_2020", "EL")}
    us = [ten(code, name, 500, 1000) for code, name in (
        ("-", "TOTAL FOR ALL COUNTRIES"), ("0003", "EUROPEAN UNION"), ("0020", "OPEC"), ("4XXX", "EUROPE"),
        ("5700", "CHINA"))]
    db = base(tmp_path)
    run(db, service(eu_in=eu, us_in=us))
    assert sorted(stored(db)) == [("DE", "GR", "import"), ("DE", "RS", "import"), ("DE", "SA", "import"),
                                  ("GR", "SA", "import"), ("US", "CN", "import")]


def test_swiss_and_liechtenstein_declarations_left_out(tmp_path: Path) -> None:
    seen: list[httpx2.Request] = []
    db = base(tmp_path)
    run(db, service(eu_in={("CH", "SA"): (1, 1), ("LI", "SA"): (1, 1), ("AT", "SA"): (1, 1)}), seen=seen)
    assert [r.url.params["flow"] for r in seen] == ["1", "2"]
    for request in seen:
        assert str(request.url).startswith(
            "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data/DS-045409?")
        assert sorted(request.url.params.get_list("reporter")) == REPORTERS  # Austria included
        assert dict(request.url.params) | {"reporter": ""} == {
            "format": "JSON", "lang": "EN", "freq": "A", "reporter": "", "product": "999901",
            "flow": request.url.params["flow"], "time": "2025"}
    assert list(stored(db)) == [("AT", "SA", "import")]


@pytest.mark.parametrize("code", ["99990100", "9999010000", "9999", "99990a"])
def test_a_code_that_is_not_six_digits_is_refused_before_any_request(tmp_path: Path, census_key: None,
                                                                     code: str) -> None:
    seen: list[httpx2.Request] = []
    with pytest.raises(ValueError, match="6 chiffres"):
        run(base(tmp_path), service(), methanol(hs=("999901", code)), seen)
    assert seen == []


# --- US customs -------------------------------------------------------------------------------------------------
def test_census_without_key_makes_no_request(tmp_path: Path) -> None:
    seen: list[httpx2.Request] = []
    missing: list[str] = []
    db = base(tmp_path)
    assert run(db, service(eu_in={("DE", "SA"): (100, 10)}), seen=seen, missing=missing) == 1
    assert {r.url.host for r in seen} == {"ec.europa.eu"}
    assert missing == ["douanes américaines : clé absente (« ./bin/goulot setup »)"]


def test_census_asks_the_year_to_date_of_december_at_ten_digits(tmp_path: Path, census_key: None) -> None:
    seen: list[httpx2.Request] = []
    run(base(tmp_path), service(), seen=seen)
    asked = {r.url.path: dict(r.url.params) for r in seen if r.url.host == "api.census.gov"}
    assert asked == {
        "/data/timeseries/intltrade/imports/hs": {
            "get": "GEN_VAL_YR,GEN_QY1_YR,UNIT_QY1,CTY_CODE,CTY_NAME,I_COMMODITY,I_COMMODITY_LDESC",
            "COMM_LVL": "HS10", "I_COMMODITY": "999901*", "time": "2025-12", "key": CENSUS_KEY},
        "/data/timeseries/intltrade/exports/hs": {
            "get": "ALL_VAL_YR,QTY_1_YR,UNIT_QY1,CTY_CODE,CTY_NAME,E_COMMODITY,E_COMMODITY_LDESC",
            "COMM_LVL": "HS10", "E_COMMODITY": "999901*", "time": "2025-12", "key": CENSUS_KEY}}


def test_census_adds_the_codes_that_name_the_product(tmp_path: Path, census_key: None) -> None:
    lines = [
        ten("5700", "CHINA", 100, 4000, hs10="9999010000"),
        ten("5700", "CHINA", 50, 1.5, "T", hs10="9999010050", desc="Methanol, refined"),
        ten("5700", "CHINA", 9000, 9000, hs10="9999019000", desc="BIOMETHANOLIC MIXTURES"),  # names something else
        ten("5800", "KOREA, SOUTH", 30, 1000, hs10="9999010000"),
        ten("5800", "KOREA, SOUTH", 70, 20, "L", hs10="9999010050", desc="Methanol, refined"),  # another unit
        ten("5820", "HONG KONG", 10, 0, "-"),  # no quantity published
        ten("5660", "MACAU", 10, 0),  # a quantity of 0 for goods worth money says nothing
        ten("4280", "GERMANY", 0, 0),  # no trade at all
    ]
    db = base(tmp_path)
    assert run(db, service(us_out=lines)) == 4
    assert stored(db) == {("US", "CN", "export"): (5.5, 150, "USD"), ("US", "KR", "export"): (None, 100, "USD"),
                          ("US", "HK", "export"): (None, 10, "USD"), ("US", "MO", "export"): (None, 10, "USD")}


def test_other_goods_never_stand_for_a_named_code_without_trade(tmp_path: Path, census_key: None) -> None:
    lines = [ten("1220", "CANADA", 0, 0), ten("1220", "CANADA", 5, 500, hs10="9999019000", desc="OTHER GOODS")]
    db = base(tmp_path)
    run(db, service(us_in=lines))
    assert stored(db) == {}


def test_census_keeps_every_code_when_none_names_the_product(tmp_path: Path, census_key: None) -> None:
    lines = [ten("1220", "CANADA", 10, 1000, desc="ALCOHOLS, NESOI"),
             ten("1220", "CANADA", 5, 500, hs10="9999019000", desc="OTHER")]
    db = base(tmp_path)
    run(db, service(us_in=lines))
    assert stored(db) == {("US", "CA", "import"): (1.5, 15, "USD")}


# The names are the official list's, as the service writes them: only the code decides.
@pytest.mark.parametrize(("number", "name", "iso2"), [
    ("4099", "DENMARK, EXCEPT GREENLAND", "DK"), ("7630", "CONGO, REPUBLIC OF THE CONGO", "CG"),
    ("7660", "CONGO, DEMOCRATIC REPUBLIC OF THE CONGO (FORMERLY ZA", "CD"), ("5800", "KOREA, SOUTH", "KR"),
    ("5660", "MACAO", "MO"), ("2488", "SAINT VINCENT AND THE GRENADINES", "VC"), ("4803", "KOSOVO", "XK"),
    ("5082", "GAZA STRIP ADMINISTERED BY ISRAEL", "PS"), ("5083", "WEST BANK ADMINISTERED BY ISRAEL", "PS"),
    ("2831", "GUADELOUPE", "FR"), ("2839", "MARTINIQUE", "FR"), ("3170", "FRENCH GUIANA", "FR"),
    ("7904", "REUNION", "FR"), ("7881", "MAYOTTE", "FR"), ("4031", "SVALBARD AND JAN MAYEN", "NO"),
    ("6023", "COCOS (KEELING) ISLANDS", "AU"), ("6024", "CHRISTMAS ISLAND (IN THE INDIAN OCEAN)", "AU"),
    ("6143", "TOKELAU", "NZ"),
    ("4280", "A NAME NOBODY WROTE", "DE")])
def test_a_country_is_told_by_its_census_code(tmp_path: Path, census_key: None, number: str, name: str,
                                              iso2: str) -> None:
    missing: list[str] = []
    db = base(tmp_path)
    run(db, service(us_in=[ten(number, name, 10, 1000)]), missing=missing)
    assert list(stored(db)) == [("US", iso2, "import")] and missing == []


def test_two_census_codes_of_one_country_add_up(tmp_path: Path, census_key: None) -> None:
    imports = [ten("4279", "FRANCE", 100, 2000), ten("2831", "GUADELOUPE", 10, 500)]
    exports = [ten("4279", "FRANCE", 100, 2000), ten("7904", "REUNION", 10, 0)]  # a part missing: no sum
    db = base(tmp_path)
    assert run(db, service(us_in=imports, us_out=exports)) == 2
    assert stored(db) == {("US", "FR", "import"): (2.5, 110, "USD"), ("US", "FR", "export"): (None, 110, "USD")}


# American goods coming back: as with Eurostat's lines where the partner is the reporter, no trade between two countries.
def test_the_united_states_is_never_its_own_partner(tmp_path: Path, census_key: None) -> None:
    lines = [ten("1000", "UNITED STATES OF AMERICA", 40, 400),
             ten("9800", "UNITED STATES MINOR OUTLYING ISLANDS", 5, 50), ten("5700", "CHINA", 10, 1000)]
    missing: list[str] = []
    db = base(tmp_path)
    assert run(db, service(us_in=lines, us_out=lines), missing=missing) == 2
    assert sorted(stored(db)) == [("US", "CN", "export"), ("US", "CN", "import")] and missing == []


def test_a_code_missing_from_the_list_or_the_borders_is_said_and_never_stored(tmp_path: Path,
                                                                             census_key: None) -> None:
    missing: list[str] = []
    db = base(tmp_path)
    run(db, service(us_in=[ten("9999", "ATLANTIS", 10, 10), ten("4720", "GIBRALTAR", 10, 10),
                           ten("8888", "CHINA", 10, 10)]), missing=missing)
    assert stored(db) == {}
    assert missing == ["douanes américaines : pays non reconnus, laissés de côté (ATLANTIS, CHINA, GIBRALTAR)"]


def test_the_census_country_list_matches_the_embedded_borders() -> None:
    path = Path(flows.__file__).resolve().parents[1] / "data" / "census_countries.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["source"] == "https://www.census.gov/foreign-trade/schedules/c/country.txt"
    assert data["read_on"] == "2026-12-27"
    countries = data["countries"]
    assert len(countries) == 241 and all(len(code) == 4 and code.isdecimal() for code in countries)
    assert {iso2 for iso2 in countries.values() if not is_country(iso2)} == {"GI"}


def test_no_trade_under_a_code_is_no_flow_and_no_failure(tmp_path: Path, census_key: None) -> None:
    missing: list[str] = []
    assert run(base(tmp_path), service(), missing=missing) == 0
    assert missing == []


# --- failures ---------------------------------------------------------------------------------------------------
def test_a_source_that_fails_keeps_the_other_and_never_shows_the_key(
        tmp_path: Path, census_key: None, caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "ec.europa.eu":
            return httpx2.Response(503, text=f"down {request.url}")
        if "/exports/" in request.url.path:
            raise httpx2.ConnectError(f"no route to {request.url}")
        return census(request, [ten("5700", "CHINA", 10, 1000)])

    missing: list[str] = []
    db = base(tmp_path)
    assert run(db, handler, missing=missing) == 1
    assert missing == ["Eurostat : refus du service (HTTP 503)", "douanes américaines : service injoignable"]
    assert CENSUS_KEY not in " ".join(missing) + caplog.text
    with db.connect() as conn:
        assert CENSUS_KEY not in str(everything(conn))


@pytest.mark.parametrize("answer", [
    census_page("Missing Key"),
    census_page("Invalid Key"),
    httpx2.Response(200, json=[["SURPRISE"], ["1"]]),
    httpx2.Response(200, json={"warning": "too large"}),
])
def test_an_unreadable_answer_adds_nothing(tmp_path: Path, census_key: None, answer: httpx2.Response) -> None:
    missing: list[str] = []
    db = base(tmp_path)
    assert run(db, lambda request: answer, missing=missing) == 0
    assert stored(db) == {} and [m.split(" : ")[0] for m in missing] == ["Eurostat", "douanes américaines"]


def test_eurostat_answer_about_another_code_is_refused(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        answer = comext(request, {("DE", "SA"): (100, 10)})
        answer["dimension"]["product"]["category"]["index"] = {"111111": 0}
        return httpx2.Response(200, json=answer)

    missing: list[str] = []
    assert run(base(tmp_path), handler, missing=missing) == 0
    assert missing[0] == "Eurostat : réponse illisible"


# --- writing ----------------------------------------------------------------------------------------------------
def test_flows_import_twice_changes_nothing(tmp_path: Path, census_key: None) -> None:
    both = service(eu_in={("DE", "SA"): (100, None)}, us_in=[ten("5700", "CHINA", 10, 1000)])
    db = base(tmp_path)
    assert run(db, both) == 2
    with db.connect() as conn:
        first = everything(conn)
    assert run(db, both) == 2
    with db.connect() as conn:
        assert everything(conn) == first
    run(db, service(eu_in={("DE", "SA"): (120, None)}))  # a revised figure replaces the former one
    assert stored(db)[("DE", "SA", "import")] == (None, 120, "EUR") and len(stored(db)) == 2


def test_a_revision_removes_the_lines_a_reporter_no_longer_gives(tmp_path: Path, census_key: None) -> None:
    db = base(tmp_path)
    first = service(eu_in={("DE", "SA"): (100, 10), ("DE", "CN"): (50, 5), ("FR", "SA"): (30, 3)},
                    eu_out={("DE", "CN"): (20, 2)},
                    us_in=[ten("5700", "CHINA", 10, 1000), ten("1220", "CANADA", 10, 1000)])
    assert run(db, first) == 6
    other_year = ("DE", "BR", "import")
    with db.transaction() as conn:  # the same reporter and direction, another year and another code: not revised
        for hs, year in (("999901", YEAR - 1), ("888801", YEAR)):
            conn.execute("INSERT INTO atlas_flows SELECT product_key, ?, ?, reporter_iso2, ?, flow, quantity_t, value, "
                         "currency, source_id, recorded_at FROM atlas_flows WHERE reporter_iso2 = 'DE' AND "
                         "partner_iso2 = 'SA' AND hs = '999901' AND year = ?", (hs, year, other_year[1], YEAR))
    assert run(db, service(eu_in={("DE", "SA"): (100, 10)}, us_in=[ten("5700", "CHINA", 10, 1000)])) == 2
    with db.connect() as conn:
        kept = sorted((r["hs"], r["year"], r["reporter_iso2"], r["partner_iso2"], r["flow"])
                      for r in conn.execute("SELECT * FROM atlas_flows"))
    assert kept == [("888801", YEAR, "DE", "BR", "import"), ("999901", YEAR - 1, "DE", "BR", "import"),
                    ("999901", YEAR, "DE", "CN", "export"),  # nothing answered for the exports
                    ("999901", YEAR, "DE", "SA", "import"),
                    ("999901", YEAR, "FR", "SA", "import"),  # this reporter is absent from the answer
                    ("999901", YEAR, "US", "CN", "import")]


@pytest.mark.parametrize("answer", ["another reporter", "empty", "refusal"])
def test_nothing_is_removed_without_a_line_of_the_reporter(tmp_path: Path, census_key: None, answer: str) -> None:
    db = base(tmp_path)
    run(db, service(eu_in={("DE", "SA"): (100, 10)}, us_in=[ten("5700", "CHINA", 10, 1000)]))
    before = stored(db)
    later = {"another reporter": service(eu_in={("FR", "CN"): (1, 1)}), "empty": service(),
             "refusal": lambda request: httpx2.Response(503)}[answer]
    run(db, later)
    assert {at: figures for at, figures in stored(db).items() if at[0] != "FR"} == before


def test_a_refused_census_key_is_said_as_such(tmp_path: Path, census_key: None,
                                              caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "ec.europa.eu":
            return httpx2.Response(200, json={"id": [], "size": [], "dimension": {}, "value": {}})
        if request.url.path == "/data/invalid_key.html":
            return census_page("Invalid Key")
        return httpx2.Response(302, headers={"Location": "https://api.census.gov/data/invalid_key.html"})

    missing: list[str] = []
    assert run(base(tmp_path), handler, missing=missing) == 0
    assert missing == ["douanes américaines : clé refusée (« ./bin/goulot setup »)"]
    assert CENSUS_KEY not in " ".join(missing) + caplog.text


def test_each_flow_keeps_its_source_and_never_the_key(tmp_path: Path, census_key: None) -> None:
    db = base(tmp_path)
    run(db, service(eu_in={("DE", "SA"): (100, 10)}, us_out=[ten("5700", "CHINA", 10, 1000)]))
    with db.connect() as conn:
        found = {r["reporter_iso2"]: (r["publisher"], r["url"], r["hs"], r["year"]) for r in conn.execute(
            "SELECT f.*, s.url, s.publisher FROM atlas_flows f JOIN atlas_sources s ON s.id = f.source_id")}
    assert found["DE"][0] == "Eurostat, Comext" and "DS-045409" in found["DE"][1] and found["DE"][2:] == ("999901", 2025)
    assert found["US"][0] == "US Census Bureau" and "exports/hs" in found["US"][1]
    assert CENSUS_KEY not in found["US"][1] and "key=" not in found["US"][1]


def test_flows_never_ask_comtrade(tmp_path: Path, census_key: None) -> None:
    refused = ("comtrade.un.org", "comtradeapi.un.org", "comtradeplus.un.org", "wits.worldbank.org")
    config = store.atlas_config()
    assert set(refused) <= set(config["excluded_domains"])
    allowed = store.map_allowlist()
    assert not any(allowed.allows(host) for host in refused)
    assert allowed.allows("ec.europa.eu") and allowed.allows("api.census.gov")
    seen: list[httpx2.Request] = []
    run(base(tmp_path), service(), seen=seen)
    assert {r.url.host for r in seen} == {"ec.europa.eu", "api.census.gov"}


def test_flows_migration_applies_to_a_base_already_at_0008(tmp_path: Path) -> None:
    older = tmp_path / "older"
    older.mkdir()
    for script in store.MIGRATIONS_DIR.glob("*.sql"):
        if not script.name.startswith("0004_"):
            shutil.copy(script, older)
    db = Database(tmp_path / "carte.sqlite")
    assert db.migrate(older) == [1, 2, 3, 5, 8]
    with db.transaction() as conn:
        store.sync_products(conn, fixture_products(), NOW)
        before = everything(conn)
    assert db.migrate(store.MIGRATIONS_DIR) == [4]
    with db.connect() as conn:
        after = everything(conn)
    assert after.pop("atlas_flows") == [] and after == before


def test_two_eurostat_codes_of_one_country_add_up(tmp_path: Path) -> None:
    both: Figures = {("DE", "XS"): (100, 10), ("DE", "RS"): (50, 5)}
    part: Figures = {("DE", "XS"): (100, None), ("DE", "RS"): (50, 5)}  # a part missing: no sum
    db = base(tmp_path)
    assert run(db, service(eu_in=both, eu_out=part)) == 2
    assert stored(db) == {("DE", "RS", "import"): (1.5, 150, "EUR"), ("DE", "RS", "export"): (None, 150, "EUR")}


def test_a_reporter_is_never_its_own_partner_in_eurostat(tmp_path: Path) -> None:
    db = base(tmp_path)
    assert run(db, service(eu_in={("DE", "DE"): (100, 10), ("DE", "SA"): (100, 10)})) == 1
    assert list(stored(db)) == [("DE", "SA", "import")]


def test_an_american_line_cut_short_makes_the_answer_unreadable(tmp_path: Path, census_key: None) -> None:
    whole = service(us_in=[ten("5700", "CHINA", 10, 1000), ten("1220", "CANADA", 10, 1000)],
                    us_out=[ten("5700", "CHINA", 10, 1000)])

    def cut(request: httpx2.Request) -> httpx2.Response:
        answer: httpx2.Response = whole(request)
        if "/imports/" not in request.url.path:
            return answer
        rows = answer.json()
        rows[-1] = rows[-1][:3]
        return httpx2.Response(200, json=rows)

    missing: list[str] = []
    db = base(tmp_path)
    assert run(db, cut, missing=missing) == 1
    assert list(stored(db)) == [("US", "CN", "export")]
    assert missing == ["douanes américaines : réponse illisible"]


def test_a_writing_that_fails_leaves_nothing_behind(tmp_path: Path, census_key: None) -> None:
    db = base(tmp_path)
    with db.transaction() as conn:
        conn.execute("CREATE TRIGGER stop BEFORE INSERT ON atlas_flows WHEN NEW.reporter_iso2 = 'US' "
                     "BEGIN SELECT RAISE(ABORT, 'stop'); END")
    handler = service(eu_in={("DE", "SA"): (100, 10)}, us_in=[ten("5700", "CHINA", 10, 1000)])
    with db.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            flows.import_flows(conn, client(handler), methanol(), YEAR)
        assert conn.execute("SELECT COUNT(*) FROM atlas_flows").fetchone()[0] == 0


def test_a_revised_figure_takes_its_new_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = base(tmp_path)
    for day, value in (("2026-05-01", 100), ("2026-06-01", 120)):
        monkeypatch.setattr(flows, "utcnow", lambda day=day: f"{day}T00:00:00Z")
        run(db, service(eu_in={("DE", "SA"): (value, 10)}))
    with db.connect() as conn:
        assert conn.execute("SELECT f.value, s.read_on FROM atlas_flows f JOIN atlas_sources s ON s.id = f.source_id"
                            ).fetchall()[0][:] == (120, "2026-06-01")


def test_a_pause_is_made_before_each_request(tmp_path: Path, census_key: None,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[str] = []
    monkeypatch.setattr(sources, "pause", lambda: done.append("pause"))
    answer = service()

    def noted(request: httpx2.Request) -> Any:
        done.append(request.url.host)
        return answer(request)

    run(base(tmp_path), noted)
    assert done == ["pause", "ec.europa.eu", "pause", "api.census.gov"] * 2


# --- export -----------------------------------------------------------------------------------------------------
def test_export_gives_the_flows_with_their_sources_and_mentions(tmp_path: Path, census_key: None) -> None:
    db = base(tmp_path)
    run(db, service(eu_in={("DE", "SA"): (100, 10), ("BE", "CN"): (5, None)}, us_out=[ten("5700", "CHINA", 10, 1000)]))
    with db.connect() as conn:
        atlas_export.export(conn, tmp_path / "out", NOW)
    data = atlas_export.load_export(tmp_path / "out")
    assert [(f["reporter_iso2"], f["partner_iso2"], f["flow"]) for f in data["flows"]] == [
        ("BE", "CN", "import"), ("DE", "SA", "import"), ("US", "CN", "export")]
    assert {k: v for k, v in data["flows"][1].items() if k != "source_id"} == {
        "product_key": "methanol", "hs": "999901", "year": 2025, "reporter_iso2": "DE", "partner_iso2": "SA",
        "flow": "import", "quantity_t": 1.0, "value": 100, "currency": "EUR"}
    assert {f["source_id"] for f in data["flows"]} <= {s["id"] for s in data["sources"]}
    assert data["notices"] == [store.map_source("eurostat_comext")["attribution"],
                               store.map_source("us_census_trade")["attribution"]]
    assert all("calculées" in notice for notice in data["notices"])


# --- the command ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("today", "year"), [(date(2026, 4, 1), 2025), (date(2026, 3, 31), 2024),
                                             (date(2026, 12, 23), 2025), (date(2027, 1, 2), 2025)])
def test_latest_complete_year(today: date, year: int) -> None:
    assert flows.latest_complete_year(today) == year


def test_flows_command_asks_each_product_and_says_what_is_missing(
        settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    settings.atlas_dir.mkdir(parents=True)
    shutil.copy(FIXTURE, settings.atlas_dir / "produits.yaml")
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    db = store.open_db(settings, create=True)
    with db.transaction() as conn:
        store.sync_products(conn, fixture_products(), NOW)
    listed = settings.atlas_dir / "produits.yaml"
    listed.write_text(listed.read_text(encoding="utf-8") + "  - {key: argon, cas: null, names: {fr: argon, en: argon}, "
                      "family: base, priority: 3, unit: t/y, main_zone: europe}\n", encoding="utf-8")
    seen: list[httpx2.Request] = []
    allowed: list[bool] = []

    def simulated(allowlist: Any) -> httpx2.Client:
        allowed.append(allowlist.allows("api.census.gov") and not allowlist.allows("comtradeapi.un.org"))
        return client(service(eu_in={("DE", "SA"): (100, 10)}), seen)

    monkeypatch.setattr(atlas_cli, "build_client", simulated)
    monkeypatch.setattr(flows, "latest_complete_year", lambda today: YEAR)  # whatever the day of the test
    cli.main(["atlas", "flows"])
    out = capsys.readouterr().out
    assert allowed == [True] and {r.url.params["time"] for r in seen} == {str(YEAR)}
    assert f"méthanol : 1 flux en {YEAR}" in out
    assert "douanes américaines : clé absente (« ./bin/goulot setup »)" in out
    assert "Pas encore sur la carte (lancez « ./bin/goulot atlas sync-products ») : argon." in out
    without = [p.key for p in fixture_products() if not p.hs]
    assert without and f"Sans code douanier, non demandés : {len(without)} produit" in out
    assert json.loads(json.dumps(stored(db)[("DE", "SA", "import")])) == [1.0, 100, "EUR"]
