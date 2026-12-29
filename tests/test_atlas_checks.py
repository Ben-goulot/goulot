"""The checks of the map: a site without a serious source or at a wrong place never reaches the export, and the same
plant is never counted twice in silence. Everything here is fictional or generic."""

from __future__ import annotations

import json
import random
import sqlite3
import time
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from goulot.atlas import checks, research_import, store
from goulot.atlas import export as atlas_export
from goulot.atlas.checks import SiteView
from goulot.atlas.registries import ImportReport, us_epa
from goulot.atlas.research import ReportSource
from goulot.chain import geo
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.llm.batch import ReplayBatchBackend
from goulot.settings import Settings
from tests.atlas_helpers import NOW, add_test_capacity, add_test_site, atlas_db, ensure_product
from tests.test_atlas_research import import_, one, output, prepare, rows, run_next, site

BORDERS = geo.load_borders()
OFFICIAL = "https://www.epa.gov/x"
PRESS = "https://www.bbc.com/x"
AGENCY = "https://www.gie.eu/x"


def view(number: int = 1, **more: Any) -> SiteView:
    return SiteView(id=number, **{"name": f"Usine {number}", "products": frozenset({"methanol"}), **more})


def codes(site_: SiteView, *urls: str) -> list[str]:
    return [i.code for i in checks.check_site(site_, list(urls or (OFFICIAL,)), BORDERS)]


def at(lat: float, lon: float, iso2: str, kind: str = "plant") -> list[str]:
    return codes(view(lat=lat, lon=lon, country_iso2=iso2, kind=kind))


def north_of(lat: float, km: float) -> float:
    return lat + km / 111.195


def pair(km: float = 3, **more: Any) -> list[tuple[int, int, str]]:
    """Two sites `km` apart; `more` may hold `a` and `b`, the fields of each."""
    a = view(1, **{"lat": 48.0, "lon": 2.0, **more.get("a", {})})
    b = view(2, **{"lat": north_of(48.0, km), "lon": 2.0, **more.get("b", {})})
    return checks.find_duplicates([a, b])


SAME = {"a": {"operator": "Example Chemical"}, "b": {"operator": "Example Chemical"}}


def run(db: Database) -> checks.CheckReport:
    with db.transaction() as conn:
        return checks.run_checks(conn, BORDERS, NOW)


def issues(db: Database, table: str, row_id: int) -> list[dict[str, Any]]:
    return json.loads(one(db, f"SELECT issues_json FROM {table} WHERE id = ?", row_id))  # noqa: S608


def add(db: Database, name: str = "Usine", **more: Any) -> int:
    with db.transaction() as conn:
        return add_test_site(conn, name=name, **more)


def add_cap(db: Database, site_id: int, value: float, unit: str = "kt/y", **more: Any) -> int:
    with db.transaction() as conn:
        return add_test_capacity(conn, site_id, value, unit, **more)


def add_total(db: Database, value: float, unit: str = "kt/y", year: int = 2025, form: str = "",
              product: str = "methanol", basis: str = "capacity") -> None:
    with db.transaction() as conn:
        ensure_product(conn, product)
        source = store.add_source(conn, "https://www.iea.org/x", "IEA", "2026-12-01")
        store.add_world_total(conn, product, year, value, unit, form, basis, source)


# --- sources ------------------------------------------------------------------------------------------------
def test_site_needs_one_source_at_0_7() -> None:
    assert codes(view(), PRESS) == ["no_reliable_source"]
    assert codes(view(), PRESS, AGENCY) == []


def test_company_own_domain_counts_0_7_for_its_site() -> None:
    assert checks.OWN_DOMAIN_RELIABILITY == 0.7
    assert checks.site_reliability(["https://www.basf.com/a"], "BASF SE", None) == 0.7
    assert checks.site_reliability(["https://news.basf.com/a"], "Other Works", "BASF") == 0.7
    assert checks.site_reliability(["https://www.ineos.com/a"], "INEOS", None) == 0.7
    assert checks.site_reliability(["https://www.sabic.com.sa/a"], "SABIC", None) == 0.7
    assert codes(view(operator="BASF"), "https://www.basf.com/a") == []


def test_lookalike_domain_does_not_get_own_fact_reliability() -> None:
    assert checks.site_reliability(["https://www.basf-plants.com/a"], "BASF", None) == 0.3
    assert checks.site_reliability(["https://basf.example.net/a"], "BASF", None) == 0.3
    assert checks.site_reliability(["https://www.mcc.co.jp/a"], "MCC", None) == 0.3  # three letters say too little
    assert checks.site_reliability(["https://www.chemical.com/a"], "Example Chemical", None) == 0.3


@pytest.mark.parametrize(("operator", "host"), [
    ("China National Petroleum", "china.org.cn"), ("China National Petroleum", "petroleum.com"),
    ("Lantern Petroleum", "petroleum.com"), ("American Fertilizer", "american.com"),
    ("United Global Industries", "united.com"), ("Pacific Refining Resources", "pacific.com"),
    ("Saudi Mining Energy", "saudi.com"), ("Turkey Petrochemicals", "turkey.com"), ("Europe Fertilizers", "europe.com"),
])
def test_countries_and_trade_words_are_nobodys_domain(operator: str, host: str) -> None:
    assert checks.site_reliability([f"https://{host}/a"], operator, operator) == 0.3


def test_the_word_that_tells_a_company_apart_is_still_its_domain() -> None:
    assert checks.site_reliability(["https://lantern.com/a"], "Lantern Petroleum", None) == 0.7


def test_product_names_never_own_a_domain(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    ensure = {"methanol": "https://methanol.com/a", "zorglonium": "https://zorglonium.com/a"}
    numbers = {word: add(db, f"Quorvex {word}", operator=f"Quorvex {word.title()}", urls=(url,))
               for word, url in ensure.items()}
    own = add(db, "Quorvex own", operator="Quorvex Zorglonium", urls=("https://quorvex.com/a",))
    with db.transaction() as conn:  # the words come from the base, in every language, not from a list in the code
        conn.execute("UPDATE atlas_products SET names_json = json_set(names_json, '$.de', 'Zorglonium')")
    run(db)
    states = {n: one(db, "SELECT check_state FROM atlas_sites WHERE id = ?", n) for n in (*numbers.values(), own)}
    assert states == {numbers["methanol"]: "failed", numbers["zorglonium"]: "failed", own: "ok"}
    source = ReportSource("src1", "https://methanol.com/a", "Example", date(2026, 12, 20))
    said = site("Imported", operator="Quorvex Methanol")
    with db.transaction() as conn:
        research_import.import_structured(conn, output(said), [source], "methanol", "china", "ab" * 32, NOW)
    assert one(db, "SELECT confidence FROM atlas_sites WHERE name = 'Imported'") == "low"


@pytest.mark.parametrize(("host", "label"), [
    ("www.basf.com", "basf"), ("sabic.com.sa", "sabic"), ("www.mcc.co.jp", "mcc"), ("a.b.example.de", "example"),
    ("localhost", ""), ("com.sa", ""),
])
def test_registrable_label(host: str, label: str) -> None:
    assert checks.registrable_label(host) == label


@pytest.mark.parametrize(("urls", "expected"), [
    ([OFFICIAL], "high"), ([AGENCY], "medium"),
    ([AGENCY, "https://www.basf.com/a"], "high"),
    (["https://www.basf.com/a", "https://basf.com/b"], "medium"), ([PRESS], "low"),
])
def test_confidence_rule_is_shared(urls: list[str], expected: str) -> None:
    assert checks.confidence(urls, "BASF", None) == expected


def test_import_counts_the_company_own_domain(settings: Settings) -> None:
    db = prepare(settings)
    from goulot.atlas import research, research_import

    text = ("A [src1].\n\n| réf | adresse | éditeur | lu le |\n|---|---|---|---|\n"
            "| src1 | https://www.basf.com/a | BASF | 2026-12-20 |\n")
    found = research.read_session_report(text, NOW.date())[1]
    with db.transaction() as conn:
        research_import.import_structured(conn, output(site(operator="BASF")), found, "methanol", "china",
                                          "cd" * 32, NOW)
    assert one(db, "SELECT confidence FROM atlas_sites") == "medium"
    assert one(db, "SELECT confidence FROM atlas_capacities") == "medium"


# --- position -----------------------------------------------------------------------------------------------
def test_coordinates_in_wrong_country_flagged() -> None:
    assert at(31.23, 121.47, "IN") == ["wrong_country"]
    assert at(31.23, 121.47, "CN") == []


def test_point_near_border_tolerated() -> None:
    lat, lon = 50.49, 3.62
    assert geo.country_at(lat, lon, BORDERS) == "BE" and geo.near_country(lat, lon, "FR", BORDERS)
    assert at(lat, lon, "FR") == []
    assert at(lat, lon, "DE") == ["wrong_country"]  # the tolerance is for the declared country's border only


def test_offshore_site_near_its_country_passes() -> None:
    assert BORDERS
    assert round(checks.coast_km(60.64, 3.72, "NO", BORDERS)) == 71
    assert at(60.64, 3.72, "NO", "field") == []


def test_offshore_site_far_from_country_fails() -> None:
    assert at(60.64, 3.72, "QA", "field") == ["far_offshore"]


def test_refinery_on_reclaimed_land_passes() -> None:
    assert BORDERS
    assert geo.country_at(1.266, 103.699, BORDERS) is None
    assert at(1.266, 103.699, "SG", "refinery") == []
    assert round(checks.coast_km(30.31, 121.95, "CN", BORDERS)) == 19
    assert at(30.31, 121.95, "CN", "refinery") == []


def test_onshore_kind_far_at_sea_fails() -> None:
    assert at(60.64, 3.72, "NO", "refinery") == ["far_offshore"]


def test_country_with_several_outlines() -> None:
    assert BORDERS
    assert len([c for c in BORDERS if c["iso2"] == "AU"]) == 3
    assert round(checks.coast_km(-13.79, 123.32, "AU", BORDERS)) == 153
    assert at(-13.79, 123.32, "AU", "liquefaction") == []


def test_coast_distance_ignores_the_far_side_of_the_world() -> None:
    square = [{"iso2": "XX", "bbox": [-180, 0, 180, 1],
               "polygons": [[[-179.0, 0.0], [179.0, 0.0], [179.0, 1.0], [-179.0, 1.0]]]}]
    # the two ends of a side are 2 degrees apart across the antimeridian, not 358 through the point
    assert checks.coast_km(0.0, 0.0, "XX", square) > 19_000


def test_no_position_no_position_check() -> None:
    assert codes(view(country_iso2="IN")) == []
    placed = view(lat=31.23, lon=121.47, country_iso2="IN")
    assert checks.check_site(placed, [OFFICIAL], None) == [] and codes(placed) == ["wrong_country"]


@pytest.mark.parametrize(("lat", "lon", "iso2"), [
    (14.65, -61.0, "MQ"), (4.9, -52.3, "GF"), (78.2, 15.6, "SJ"), (-10.49, 105.63, "CX"), (12.2, -68.27, "BQ"),
    (-9.35, -171.19, "TK"),
])
def test_overseas_territory_is_held_by_its_countrys_outline(lat: float, lon: float, iso2: str) -> None:
    assert at(lat, lon, iso2) == []
    assert at(40.4, -3.7, iso2) == ["wrong_country"]  # in Spain


@pytest.mark.parametrize(("lat", "lon", "iso2"), [(36.14, -5.35, "GI"), (-12.17, 96.83, "CC")])
def test_country_without_any_outline_has_no_position_check(lat: float, lon: float, iso2: str) -> None:
    assert at(lat, lon, iso2) == []


# --- duplicates ---------------------------------------------------------------------------------------------
def test_joint_venture_and_parent_names_within_5km_flagged() -> None:
    found = pair(a={"operator": "Sinopec-SK (Wuhan) Petrochemical", "country_iso2": "CN"},
                 b={"group": "Sinopec", "country_iso2": "CN"})
    assert found == [(1, 2, "group")]
    assert pair(a={"group": "Example Holding"}, b={"group": "Example Holding"}) == [(1, 2, "group")]


def test_chinese_local_name_duplicate_flagged() -> None:
    named = {"local_names": ("中韩(武汉)石油化工有限公司",), "country_iso2": "CN"}
    assert pair(a=named, b=named) == [(1, 2, "local_name")]


def test_same_operator_6km_not_flagged() -> None:
    assert pair(km=4.9, **SAME) == [(1, 2, "operator")]
    assert pair(km=6, **SAME) == []


def test_city_level_position_uses_30km() -> None:
    town = {"a": {"operator": "Example Chemical", "precision": "city"}, "b": SAME["b"]}
    assert pair(km=29, **town) == [(1, 2, "operator")]
    assert pair(km=31, **town) == []


def test_same_registry_number_at_any_distance_comes_first() -> None:
    ids = {"operator": "Example Chemical", "registry_ids": {"tri": "X1"}}
    assert pair(km=800, a=ids, b=ids) == [(1, 2, "registry_id")]
    assert pair(a=ids, b={**ids, "registry_ids": {"npri": "X1"}}) == [(1, 2, "operator")]


def test_only_the_same_country_and_comparable_kinds() -> None:
    assert pair(a=SAME["a"], b={**SAME["b"], "country_iso2": "BE"}) == []
    assert pair(a={**SAME["a"], "kind": "field"}, b=SAME["b"]) == []
    assert pair(a={**SAME["a"], "kind": "refinery"}, b=SAME["b"]) == [(1, 2, "operator")]
    assert pair(a={"name": "Alpha"}, b={"name": "Beta"}) == []  # a shared town alone is no duplicate


def test_without_coordinates_operator_and_product_suffice() -> None:
    nowhere = {"lat": None, "lon": None, "operator": "Example Chemical"}
    assert pair(a=nowhere, b=SAME["b"]) == [(1, 2, "operator")]
    assert pair(a=nowhere, b=nowhere) == [(1, 2, "operator")]
    assert pair(a=nowhere, b={**SAME["b"], "products": frozenset({"ammonia"})}) == []


def test_without_coordinates_the_same_local_name_and_product_suffice() -> None:
    named = {"local_names": ("示例化工有限公司",), "country_iso2": "CN"}
    nowhere = {**named, "lat": None, "lon": None, "operator": "Lantern"}
    other = {**named, "operator": "Another Spelling"}
    assert pair(a=nowhere, b=other) == [(1, 2, "local_name")]
    assert pair(a=nowhere, b={**nowhere, "operator": None}) == [(1, 2, "local_name")]
    assert pair(a=nowhere, b={**other, "products": frozenset({"ammonia"})}) == []


def test_duplicates_are_flagged_never_merged(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    first = add(db, "Alpha", operator="Example Chemical", lat=48.0, lon=2.0)
    second = add(db, "Beta", operator="Example Chemical", lat=48.01, lon=2.0)
    report = run(db)
    assert report.duplicates == ((first, second, "operator"),) and report.ok == 2 and report.failed == ()
    assert rows(db, "SELECT COUNT(*) AS n, COUNT(merged_into) AS merged FROM atlas_sites") == [{"n": 2, "merged": 0}]
    for row_id, other in ((first, second), (second, first)):
        [note] = issues(db, "atlas_sites", row_id)
        assert note["code"] == "probable_duplicate" and f"site {other} " in note["detail"]


def test_merged_site_is_never_read(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    first = add(db, "Alpha", operator="Example Chemical", lat=48.0, lon=2.0)
    second = add(db, "Beta", operator="Example Chemical", lat=48.0, lon=2.0, urls=(PRESS,))
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET merged_into = ? WHERE id = ?", (first, second))
    report = run(db)
    assert (report.ok, report.failed, report.duplicates) == (1, (), ())
    assert one(db, "SELECT check_state FROM atlas_sites WHERE id = ?", second) == "pending"


# --- totals -------------------------------------------------------------------------------------------------
def test_placed_capacity_above_110_percent_of_world_flagged(tmp_path: Path) -> None:
    assert checks.check_totals(111, 100) == "over_world_total"
    assert checks.check_totals(110, 100) is None and checks.check_totals(500, None) is None
    db = atlas_db(tmp_path)
    number = add(db)
    add_cap(db, number, 100)
    add_total(db, 90, year=2020)
    add_total(db, 0.2, "Mt/y")  # the latest year counts
    assert run(db).over_total == ()
    add_cap(db, add(db, "Autre"), 130)
    assert run(db).over_total == ("methanol",)


def test_totals_compare_the_same_basis_and_form(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db, product="ammonia")
    add_cap(db, number, 120, product="ammonia")
    add_cap(db, number, 900, product="ammonia", basis="production")
    add_total(db, 100, product="ammonia", form="contained_n")  # 121.6 kt of ammonia
    assert run(db).over_total == ()
    add_total(db, 500, product="ammonia", basis="production")
    assert run(db).over_total == ("ammonia",)


def test_a_chain_of_duplicates_counts_once_in_the_totals(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    # A is 3 km from B and B 3 km from C: A and C, 6 km apart, are no pair, yet the three are one plant.
    for index in range(3):
        add_cap(db, add(db, f"Usine {index}", operator="Example Chemical", lat=north_of(48.0, 3 * index), lon=2.0),
                100)
    add_total(db, 150)
    report = run(db)
    assert len(report.duplicates) == 2 and report.over_total == ()


@pytest.mark.parametrize("left_out", ["failed", "planned", "project", "closed", "duplicate", "older year"])
def test_placed_sum_leaves_out_what_must_not_count(tmp_path: Path, left_out: str) -> None:
    db = atlas_db(tmp_path)
    first = add(db, "Alpha", operator="Example Chemical", lat=48.0, lon=2.0)
    add_cap(db, first, 100)
    add_total(db, 100)
    if left_out == "older year":
        add_cap(db, first, 95, year=2020)
    else:
        more: dict[str, Any] = {"failed": {"urls": (PRESS,)}, "project": {"status": "project"},
                                "closed": {"status": "closed"}}.get(left_out, {})
        if left_out == "duplicate":
            more = {"operator": "Example Chemical", "lat": 48.0, "lon": 2.0}
        other = add(db, "Beta", **more)
        add_cap(db, other, 100, basis="planned" if left_out == "planned" else "capacity")
    assert run(db).over_total == ()
    add_cap(db, add(db, "Gamma"), 11)  # one counted site more, and the total is passed
    assert run(db).over_total == ("methanol",)


def test_a_newer_row_without_figure_keeps_the_older_figure(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db)
    add_cap(db, number, 200, year=2024)
    with db.transaction() as conn:
        conn.execute("INSERT INTO atlas_capacities (site_id, product_key, value_high, unit, year, basis, source_id, "
                     "batch_id, confidence, recorded_at) SELECT site_id, product_key, 500, unit, 2025, basis, "
                     "source_id, batch_id, confidence, recorded_at FROM atlas_capacities")
    add_total(db, 100)
    assert run(db).over_total == ("methanol",)


def test_duplicate_of_a_site_without_that_product_is_still_counted(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, "Alpha", operator="Example Chemical", lat=48.0, lon=2.0, product="ammonia")
    second = add(db, "Beta", operator="Example Chemical", lat=48.0, lon=2.0)
    add_cap(db, second, 200)
    add_total(db, 100)
    assert run(db).over_total == ("methanol",)


# --- states ---------------------------------------------------------------------------------------------------
def test_failed_site_excluded_from_export_but_kept(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    good = add(db, "Alpha")
    bad = add(db, "Beta", urls=(PRESS,))
    add_cap(db, good, 100)
    add_cap(db, bad, 100)
    report = run(db)
    assert report.ok == 1 and [(f.code, f.site_id) for f in report.failed] == [("no_reliable_source", bad)]
    assert rows(db, "SELECT check_state, confidence FROM atlas_sites ORDER BY id") == [
        {"check_state": "ok", "confidence": "high"}, {"check_state": "failed", "confidence": "low"}]
    with db.connect() as conn:
        atlas_export.export(conn, tmp_path / "out", NOW)
    data = atlas_export.load_export(tmp_path / "out")
    assert [s["id"] for s in data["sites"]] == [good] and [c["site_id"] for c in data["capacities"]] == [good]
    assert one(db, "SELECT COUNT(*) FROM atlas_sites") == 2 and one(db, "SELECT COUNT(*) FROM atlas_capacities") == 2


def test_unknown_unit_excludes_capacity_not_site(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db)
    wrong_unit = add_cap(db, number, 100, "b/d")
    wrong_form = add_cap(db, number, 100, form="mixed_xylenes")
    good = add_cap(db, number, 100)
    with db.transaction() as conn:
        source = conn.execute("SELECT source_id FROM atlas_capacities").fetchone()[0]
        batch = conn.execute("SELECT batch_id FROM atlas_sites").fetchone()[0]
        empty = store.add_capacity(conn, store.CapacityIn(site_id=number, product_key="methanol", unit="",
                                                          basis="capacity", source_id=source,
                                                          confidence="medium"), batch, NOW)
    report = run(db)
    assert report.ok == 1 and [f.code for f in report.failed] == ["unit_unknown", "unit_unknown"]
    states = {r["id"]: (r["check_state"], r["confidence"])
              for r in rows(db, "SELECT id, check_state, confidence FROM atlas_capacities")}
    assert states == {wrong_unit: ("failed", "low"), wrong_form: ("failed", "low"), good: ("ok", "medium"),
                      empty: ("ok", "medium")}
    assert one(db, "SELECT check_state FROM atlas_sites") == "ok"


def test_checks_run_again_give_the_same_result_and_keep_the_other_notes(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db, urls=(PRESS,))
    cap_id = add_cap(db, number, 100, "b/d")
    note = {"code": "contradiction", "detail": "value : 1 / 2", "batch_id": 1}
    with db.transaction() as conn:
        for table in ("atlas_sites", "atlas_capacities"):
            conn.execute(f"UPDATE {table} SET issues_json = ?", (json.dumps([note]),))  # noqa: S608
    first = run(db)
    seen = [issues(db, "atlas_sites", number), issues(db, "atlas_capacities", cap_id)]
    assert run(db) == first and [issues(db, "atlas_sites", number), issues(db, "atlas_capacities", cap_id)] == seen
    assert [[i["code"] for i in found] for found in seen] == [["contradiction", "no_reliable_source"],
                                                              ["contradiction", "unit_unknown"]]
    assert seen[1][1]["was"] == "medium" and first.contradictions == 1


def test_state_and_confidence_come_back_when_the_cause_disappears(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db, urls=(PRESS,))
    cap_id = add_cap(db, number, 100, "b/d")
    run(db)
    with db.transaction() as conn:
        source = store.add_source(conn, OFFICIAL, "EPA", "2026-12-23")
        conn.execute("INSERT INTO atlas_site_sources (site_id, source_id, recorded_at) VALUES (?, ?, ?)",
                     (number, source, NOW.isoformat()))
        conn.execute("UPDATE atlas_capacities SET unit = 'kt/y'")
    assert run(db).failed == ()
    assert rows(db, "SELECT check_state, confidence, issues_json FROM atlas_sites") == [
        {"check_state": "ok", "confidence": "high", "issues_json": "[]"}]
    assert rows(db, "SELECT check_state, confidence, issues_json FROM atlas_capacities WHERE id = ?", cap_id) == [
        {"check_state": "ok", "confidence": "medium", "issues_json": "[]"}]


def test_without_borders_no_position_check_and_the_report_says_so(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, lat=31.23, lon=121.47, country="IN")
    with db.transaction() as conn:
        report = checks.run_checks(conn, None, NOW)
    assert (report.ok, report.failed, report.positions_checked) == (1, (), False)


def test_full_check_of_5000_sites_is_fast(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    draw = random.Random(8)
    places = [("CN", 30.0, 114.0), ("US", 39.0, -95.0), ("IN", 23.0, 78.0), ("DE", 51.0, 10.0), ("RU", 56.0, 45.0)]
    with db.transaction() as conn:
        for i in range(5000):
            country, lat, lon = places[i % len(places)]
            add_test_site(conn, name=f"Usine {i}", operator=f"Operator{i % 700} Holding", country=country,
                          lat=lat + draw.uniform(-2, 2), lon=lon + draw.uniform(-2, 2))
    started = time.monotonic()
    assert run(db).ok == 5000
    assert time.monotonic() - started < 30


# --- the command ------------------------------------------------------------------------------------------------
def checked_cli(settings: Settings) -> None:
    atlas_cli.cmd_atlas(settings, cli.build_parser().parse_args(["atlas", "check"]))


def test_atlas_check_says_the_summary_and_the_failures(settings: Settings,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    add(db, "Alpha", operator="Example Chemical", lat=48.0, lon=2.0)
    add(db, "Beta", operator="Example Chemical", lat=48.0, lon=2.0)
    for i in range(23):
        add(db, f"Sans source {i}", urls=(PRESS,))
    import_(db, output(site(status="", country_iso2="FR", operator="Nobody")), zone="europe")
    add_total(db, 1)
    add_cap(db, 1, 100)
    checked_cli(settings)
    out = capsys.readouterr().out
    assert ("Contrôles : 3 sites validés, 23 en échec, 1 doublon probable, 1 produit au-dessus du total mondial "
            "(méthanol).") in out
    assert "1 site à l'état non précisé" in out
    shown = [line for line in out.splitlines() if "aucune source fiable" in line]
    assert len(shown) == 20 and "et 3 autres" in out


def test_capacities_set_aside_are_counted_and_named_in_french(settings: Settings,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    number = add(db)
    add_cap(db, number, 100)
    checked_cli(settings)
    assert "capacité" not in capsys.readouterr().out.split("Contrôles : ")[1]
    add_cap(db, number, 100, "b/d")
    checked_cli(settings)
    out = capsys.readouterr().out
    assert "1 site validé, 0 en échec, 1 capacité écartée, " in out and "méthanol : unité b/d" in out
    add_cap(db, number, 200, "b/d")
    checked_cli(settings)
    assert "2 capacités écartées" in capsys.readouterr().out


def test_next_and_registries_end_with_the_checks(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    add(db, urls=(PRESS,))
    run_next(settings, monkeypatch, ReplayBatchBackend())
    assert "Contrôles : 0 site validé, 1 en échec" in capsys.readouterr().out
    assert one(db, "SELECT check_state FROM atlas_sites") == "failed"
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET check_state = 'pending'")
    monkeypatch.setattr(us_epa, "import_us", lambda *a, **k: ImportReport())
    atlas_cli.cmd_atlas(settings, cli.build_parser().parse_args(["atlas", "registries", "--country", "us"]))
    assert "Contrôles : 0 site validé, 1 en échec" in capsys.readouterr().out


def test_a_base_that_refuses_the_checks_is_said(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    prepare(settings)

    def locked(*args: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(checks, "run_checks", locked)
    checked_cli(settings)
    assert "n'a pas pu enregistrer les contrôles (database is locked)" in capsys.readouterr().out


@pytest.mark.parametrize("registry", ["cdr", "tri"])
def test_two_numbers_of_one_registry_are_two_plants(registry: str) -> None:
    shared = {"frs": "110000000077"}
    two = [{**shared, registry: "1"}, {**shared, registry: "2"}]
    a, b = (view(n, operator="Sample Industries", lat=29.25, lon=-95.21, country_iso2="US", registry_ids=ids,
                 local_names=("Sample Works",)) for n, ids in enumerate(two, 1))
    assert checks.find_duplicates([a, b]) == []
    # whatever else is shared, another number of another registry included
    other = "tri" if registry == "cdr" else "cdr"
    assert checks.duplicate_reason(replace(a, registry_ids={**two[0], other: "9"}),
                                   replace(b, registry_ids={**two[1], other: "9"})) is None


def test_one_facility_number_across_two_registries_is_still_one_plant() -> None:
    a, b = (view(n, country_iso2="US", registry_ids={registry: "1", "frs": "110000000077"})
            for n, registry in enumerate(("tri", "cdr"), 1))
    assert checks.find_duplicates([a, b]) == [(1, 2, "registry_id")]


@pytest.mark.parametrize(("first", "second", "found"), [
    ("La Porte", "Port Example", False),
    ("La Porte", "LaPorte", True),
    ("Saint-Éloi", "saint eloi", True),
    ("La Porte", "", True),
    ("", "", True),
])
def test_without_a_distance_two_towns_are_two_plants(first: str, second: str, found: bool) -> None:
    a, b = (view(n, operator="Sample Industries", country_iso2="US", city=town)
            for n, town in enumerate((first, second), 1))
    assert checks.find_duplicates([a, b]) == ([(1, 2, "operator")] if found else [])
    # the rule on local names does not look at the town
    named = [replace(s, local_names=("Sample Works",)) for s in (a, b)]
    assert checks.find_duplicates(named) == [(1, 2, "local_name")]


def test_checks_read_the_town(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    for town in ("La Porte", "Port Example"):
        add(db, operator="Sample Industries", city=town)
    with db.transaction() as conn:
        assert [s.city for s, _ in checks.read_sites(conn)] == ["La Porte", "Port Example"]
