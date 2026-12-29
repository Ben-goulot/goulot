"""How much of the world the map holds and how concentrated each product is: a share is never invented, and one plant
never counts twice. Everything here is fictional or generic."""

from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from goulot.atlas import checks, shares, store
from goulot.atlas import export as atlas_export
from goulot.atlas.shares import Concentration, Share
from goulot.cli import main as cli
from goulot.compliance.concentration import hhi
from goulot.db.connection import Database
from goulot.settings import Settings
from tests.atlas_helpers import FIXTURE, NOW, add_test_capacity, add_test_site, atlas_db, ensure_product

OFFICIAL = "https://www.epa.gov/x"  # reliability 0.9
AGENCY = "https://www.gie.eu/x"  # 0.7
PRESS = "https://www.bbc.com/x"  # not enough for a site
SAME = {"operator": "Example Chemical", "lat": 48.0, "lon": 2.0}


def add(db: Database, value: float | None = None, unit: str = "kt/y", *, name: str = "Usine",
        product: str = "methanol", form: str = "", year: int = 2025, basis: str = "capacity",
        **site: Any) -> int:
    """A site, with a capacity unless `value` is None."""
    with db.transaction() as conn:
        number = add_test_site(conn, name=name, product=product, **site)
        if value is not None:
            add_test_capacity(conn, number, value, unit, product=product, form=form, year=year, basis=basis)
    return number


def cap(db: Database, site_id: int, value: float, unit: str = "kt/y", **more: Any) -> int:
    with db.transaction() as conn:
        return add_test_capacity(conn, site_id, value, unit, **more)


def total(db: Database, value: float, unit: str = "kt/y", year: int = 2025, *, form: str = "",
          product: str = "methanol", basis: str = "capacity", url: str = "https://www.iea.org/x") -> None:
    with db.transaction() as conn:
        ensure_product(conn, product)
        source = store.add_source(conn, url, "IEA", "2026-12-01")
        store.add_world_total(conn, product, year, value, unit, form, basis, source)


def published(db: Database, country: str, pct: float, year: int = 2025, url: str = OFFICIAL,
              product: str = "methanol") -> None:
    with db.transaction() as conn:
        ensure_product(conn, product)
        source = store.add_source(conn, url, "Test", "2026-12-01")
        batch = store.batch_for(conn, kind="manual", origin="file", product_key=product, zone=None,
                                report_sha256=None, now=NOW)
        conn.execute("INSERT INTO atlas_country_shares VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (product, year, country, pct, source, batch, NOW.isoformat()))


def checked(db: Database) -> checks.CheckReport:
    with db.transaction() as conn:
        return checks.run_checks(conn, None, NOW)


def share(db: Database, product: str = "methanol", year: int = 2025) -> Share:
    with db.connect() as conn:
        return shares.product_share(conn, product, year)


def concentration(db: Database, product: str = "methanol", year: int = 2025) -> Concentration:
    with db.connect() as conn:
        return shares.product_concentration(conn, product, year)


def coverage(db: Database, product: str = "methanol", year: int | None = 2025) -> shares.Coverage:
    with db.connect() as conn:
        return next(c for c in shares.coverage_report(conn, year) if c.share.product_key == product)


def sql(db: Database, statement: str, *values: object) -> None:
    with db.transaction() as conn:
        conn.execute(statement, values)


# --- what counts ----------------------------------------------------------------------------------------------
def test_missing_world_total_gives_unknown_share(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100)
    checked(db)
    found = share(db)
    assert (found.placed, found.world, found.placed_pct, found.unplaced_pct) == (100_000, None, None, None)
    assert (found.basis, found.unit, found.sites, found.world_year) == ("capacity", "t/y", 1, None)
    assert concentration(db) == Concentration(None, None, None, "placed")  # never « 100 % »
    total(db, 1000, year=2022)  # three years away: not usable
    assert share(db).placed_pct is None


def test_share_counts_only_checked_operating_sites(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100)
    add(db, 50, name="Press", urls=(PRESS,))
    add(db, 50, name="Project", status="project")
    add(db, 50, name="Closed without year", status="closed")
    later = add(db, 50, name="Later")
    merged = add(db, 50, name="Merged")
    total(db, 1, "Mt/y")
    checked(db)
    sql(db, "UPDATE atlas_sites SET start_year = 2030 WHERE id = ?", later)
    sql(db, "UPDATE atlas_sites SET merged_into = 1 WHERE id = ?", merged)
    add(db, 50, name="Not checked yet")
    found = share(db)
    assert (found.placed, found.world, found.placed_pct, found.sites) == (100_000, 1_000_000, 10, 1)


def test_idled_counts_and_project_never_does(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100, name="Idled", status="idled")
    project = add(db, 50, name="Project", status="project")
    add(db, 30, name="Planned", basis="planned")
    total(db, 1000)
    checked(db)
    sql(db, "UPDATE atlas_sites SET end_year = 2030 WHERE id = ?", project)
    assert (share(db).placed, share(db).sites) == (100_000, 1)


def test_capacity_never_divided_by_world_production(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100)
    total(db, 1000, basis="production")
    checked(db)
    found = share(db)
    assert (found.basis, found.placed, found.world, found.placed_pct) == ("capacity", 100_000, None, None)


def test_production_is_used_when_capacities_have_no_world_total(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db, 100)
    cap(db, number, 80, basis="production")
    total(db, 500, year=2022)  # the capacities' total is too old
    total(db, 1000, basis="production")
    checked(db)
    found = share(db)
    assert (found.basis, found.placed, found.world, found.placed_pct) == ("production", 80_000, 1_000_000, 8)


def test_share_of_a_past_year_uses_sites_of_that_year(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    old = add(db, 10, name="Closed", status="closed", year=2016)
    cap(db, old, 30, year=2018)  # as near to 2017 as 2016: the later one
    new = add(db, 500, name="New")
    sql(db, "UPDATE atlas_sites SET end_year = 2019 WHERE id = ?", old)
    sql(db, "UPDATE atlas_sites SET start_year = 2020 WHERE id = ?", new)
    total(db, 1000, year=2017)
    total(db, 2000, year=2021)
    checked(db)
    sql(db, "INSERT INTO atlas_capacities (site_id, product_key, value, unit, basis, source_id, batch_id, "
            "confidence, check_state, recorded_at) SELECT site_id, product_key, 999, unit, basis, source_id, "
            "batch_id, confidence, 'ok', recorded_at FROM atlas_capacities WHERE site_id = ? LIMIT 1", old)
    assert (share(db, year=2017).placed, share(db, year=2017).world) == (30_000, 1_000_000)  # no year: last
    assert (share(db, year=2021).placed, share(db, year=2021).world) == (500_000, 2_000_000)
    assert share(db, year=2019).world_year == 2021  # two years on both sides: the later one


def test_share_above_100_is_shown_as_is(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 104)
    total(db, 100)
    checked(db)
    assert (share(db).placed_pct, share(db).unplaced_pct) == (104, 0)


def test_duplicate_pair_counted_once(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100, name="A", urls=(AGENCY,), **SAME)
    add(db, 200, name="B", urls=(OFFICIAL,), **{**SAME, "lat": 48.035})
    add(db, 400, name="C", urls=(AGENCY,), **{**SAME, "lat": 48.07})  # a double of B, not of A
    total(db, 1000)
    assert [(a, b) for a, b, _ in checked(db).duplicates] == [(1, 2), (2, 3)]
    assert (share(db).placed, share(db).sites) == (200_000, 1)  # the whole chain: the most reliable source


def test_of_two_twins_the_one_with_a_value_counts(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    better = add(db, name="A", urls=(OFFICIAL,), **SAME)
    sql(db, "INSERT INTO atlas_capacities (site_id, product_key, unit, basis, source_id, batch_id, confidence, "
            "recorded_at) VALUES (?, 'methanol', '', 'capacity', 1, 1, 'low', ?)", better, NOW.isoformat())
    add(db, 100, name="B", urls=(AGENCY,), **SAME)
    total(db, 1000)
    checked(db)
    assert (share(db).placed, share(db).sites) == (100_000, 1)


def test_the_most_reliable_world_total_wins(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    total(db, 1000)
    total(db, 500, url=PRESS)  # recorded later, less reliable
    assert share(db).world == 1_000_000


def test_reference_year_is_read_on_capacity_before_production(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db, 100, year=2024)
    cap(db, number, 80, basis="production", year=2025)
    total(db, 1000, year=2024)
    total(db, 1000, year=2025, basis="production")
    checked(db)
    with db.connect() as conn:
        assert shares.reference_year(conn, "methanol") == 2024


def test_a_site_with_another_usable_value_is_not_set_aside(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db, 100, "b/d")
    cap(db, number, 100)
    total(db, 1000)
    checked(db)
    assert (share(db).placed, share(db).sites, share(db).set_aside) == (100_000, 1, 0)


def test_after_a_merge_shares_and_checks_count_the_same_sites(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100, name="A", urls=(OFFICIAL,), **SAME)
    middle = add(db, 100, name="M", urls=(AGENCY,), **{**SAME, "lat": 48.035})
    add(db, 100, name="B", urls=(AGENCY,), **{**SAME, "lat": 48.07})  # a double of M, not of A
    total(db, 150)
    assert checked(db).over_total == ()  # one plant through M
    sql(db, "UPDATE atlas_sites SET merged_into = 1 WHERE id = ?", middle)
    assert (share(db).placed, share(db).sites) == (200_000, 2)  # even before the next checks
    assert checked(db).over_total == ("methanol",)  # two plants for the checks too
    assert (share(db).placed, share(db).sites) == (200_000, 2)


# --- units, forms and values ----------------------------------------------------------------------------------
def test_mixed_units_not_summed(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100)
    add(db, 100, "b/d", name="Barrels")
    total(db, 1000)
    checked(db)
    found = share(db)
    assert (found.placed, found.placed_pct, found.sites, found.set_aside) == (100_000, 10, 1, 1)


def test_world_total_in_contained_nitrogen_converted(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 50, "Mt/y", product="ammonia")
    total(db, 125, "Mt/y", form="contained_n", product="ammonia")
    checked(db)
    found = share(db, "ammonia")
    assert found.world == pytest.approx(152_000_000)
    assert found.placed_pct is not None and round(found.placed_pct, 1) == 32.9


def test_mixed_xylenes_never_added_to_paraxylene(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100, product="paraxylene")
    add(db, 400, product="paraxylene", name="Mixed", form="mixed_xylenes")
    total(db, 1000, product="paraxylene")
    total(db, 5000, product="paraxylene", form="mixed_xylenes", year=2026)
    checked(db)
    found = share(db, "paraxylene")
    assert (found.placed, found.world, found.set_aside) == (100_000, 1_000_000, 1)


def test_naphtha_share_uses_refining_capacity(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 999, product="naphtha")  # the product's own sites do not enter its share
    sql(db, "UPDATE atlas_products SET share_basis = 'refining' WHERE key = 'naphtha'")
    checked(db)
    assert (share(db, "naphtha").basis, share(db, "naphtha").world, share(db, "naphtha").placed) == ("intake", None, 0)
    add(db, 2, "MMb/d", name="Refinery", product="crude_oil", basis="intake", kind="refinery")
    total(db, 100, "MMb/d", product="crude_oil", basis="intake")
    checked(db)
    found = share(db, "naphtha")
    assert (found.basis, found.unit, found.placed, found.world) == ("intake", "b/d", 2_000_000, 100_000_000)
    assert found.placed_pct == 2 and found.product_key == "naphtha"


def test_checks_and_shares_read_a_site_the_same_way(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    forms = add(db, 100, product="ammonia", name="Two forms")
    cap(db, forms, 100, product="ammonia", form="contained_n")  # the same figure written twice: 121.6
    processes = add(db, 60, product="ammonia", name="Two processes")
    cap(db, processes, 40, product="ammonia")  # added: 100
    ranged = add(db, 0, product="ammonia", name="A range")
    sql(db, "UPDATE atlas_capacities SET value = NULL, value_low = 80, value_high = 120 WHERE site_id = ?", ranged)
    total(db, 280, product="ammonia")
    assert checked(db).over_total == ()  # the checks take the low end: 301.6 is under 110 % of 280
    assert share(db, "ammonia").placed == pytest.approx(321_600)  # the shares take the middle
    sql(db, "UPDATE atlas_world_totals SET value = 270")
    assert checked(db).over_total == ("ammonia",)


def test_no_zero_share_for_want_of_a_conversion(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100, "b/d", product="paraxylene", name="Barrels")
    add(db, 100, "b/d", product="paraxylene", name="More barrels", lat=10.0)
    total(db, 1000, product="paraxylene")
    checked(db)
    found = share(db, "paraxylene")
    assert (found.world, found.placed_pct, found.unplaced_pct) == (1_000_000, None, None)
    assert (found.placed, found.sites, found.set_aside) == (0, 0, 2)
    row = next(r for r in exported(db, tmp_path / "out")["shares"] if r["product_key"] == "paraxylene")
    assert (row["placed_pct"], row["unplaced_pct"], row["set_aside"]) == (None, None, 2)
    add(db, 10, product="paraxylene", name="Readable", lat=20.0)  # one value counted: the share is known again
    checked(db)
    assert (share(db, "paraxylene").placed_pct, share(db, "paraxylene").set_aside) == (1, 2)


def test_zero_is_said_when_nothing_was_set_aside(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    total(db, 1000)
    assert (share(db).placed_pct, share(db).unplaced_pct, share(db).set_aside) == (0, 100, 0)


def test_no_zero_production_share_when_capacities_were_set_aside(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100, "b/d")
    total(db, 1000, basis="production")
    checked(db)
    assert (share(db).placed_pct, share(db).set_aside) == (None, 1)


# --- concentration and coverage -------------------------------------------------------------------------------
def test_hhi_matches_compliance_export(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    for country, value in (("CN", 50), ("US", 30), ("DE", 20)):
        add(db, value, name=country, country=country)
    total(db, 100)
    checked(db)
    assert concentration(db) == Concentration("CN", 50, 3800, "placed")
    for country, pct in (("US", 50), ("CN", 30), ("DE", 20)):
        published(db, country, pct)
    assert concentration(db) == Concentration("US", 50, 3800, "published")
    assert concentration(db).hhi == hhi({"US": 50, "CN": 30, "DE": 20})


def test_two_sources_of_one_country_share_never_add_up(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    published(db, "CN", 80, url=OFFICIAL)
    published(db, "CN", 75, url=PRESS)
    assert concentration(db) == Concentration("CN", 80, 6400, "published")
    published(db, "CN", 72, url=OFFICIAL)  # as reliable: the last recorded
    assert concentration(db).top_country_pct == 72
    published(db, "US", 10, year=2026)  # a year below 70 % is passed over
    assert concentration(db, year=2026).top_country_pct == 72
    assert concentration(db, year=2028).top_country is None


def test_target_reported_with_missing_zone(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 10, name="China", country="CN")
    add(db, 55, name="America", country="US")
    total(db, 100)
    published(db, "CN", 40)
    checked(db)
    sql(db, "UPDATE atlas_products SET main_zone = 'europe' WHERE key = 'methanol'")
    found = coverage(db)
    assert (found.share.placed_pct, found.target_pct, found.missing_zone) == (65, 70, "china")
    sql(db, "DELETE FROM atlas_country_shares")
    assert coverage(db).missing_zone == "europe"
    total(db, 90)  # the last recorded: 72 %, the target is reached
    assert coverage(db).missing_zone is None
    add(db, 1, product="ammonia")
    checked(db)
    assert coverage(db, "ammonia").missing_zone is None  # no target


def test_the_latest_year_covered_enough_gives_the_concentration(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    published(db, "US", 90, year=2025)
    published(db, "CN", 80, year=2024)
    assert concentration(db) == Concentration("US", 90, 8100, "published")


def test_the_latest_published_year_gives_the_missing_zone(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    total(db, 100)
    published(db, "CN", 40, year=2025)
    published(db, "US", 60, year=2024)
    sql(db, "UPDATE atlas_products SET main_zone = 'europe' WHERE key = 'methanol'")
    assert coverage(db).missing_zone == "china"


def test_a_tiny_placed_share_keeps_its_top_country(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 5, country="CN")
    total(db, 1000)
    checked(db)
    assert concentration(db) == Concentration("CN", 0.5, 0, "placed")


@pytest.mark.parametrize("value", [0, -5])
def test_a_world_total_of_nothing_is_no_world_total(tmp_path: Path, value: float) -> None:
    db = atlas_db(tmp_path)
    add(db, 5)
    total(db, value)
    checked(db)
    assert (share(db).world, share(db).placed_pct) == (None, None)
    assert concentration(db) == Concentration(None, None, None, "placed")


# --- export and status ----------------------------------------------------------------------------------------
def exported(db: Database, out: Path, now: Any = NOW) -> dict[str, Any]:
    with db.connect() as conn:
        atlas_export.export(conn, out, now)
    return atlas_export.load_export(out)


def test_notices_only_for_sources_present(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    number = add(db, 100)
    checked(db)
    assert exported(db, tmp_path / "a")["notices"] == []
    npri = store.map_source("npri")
    with db.transaction() as conn:
        source = store.add_source(conn, npri["url"], npri["publisher"], "2026-12-23")
        conn.execute("INSERT INTO atlas_site_sources VALUES (?, ?, '', ?)", (number, source, NOW.isoformat()))
    assert exported(db, tmp_path / "b")["notices"] == [npri["attribution"]]


def test_shares_do_not_depend_on_the_day(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    add(db, 100, country="CN")
    add(db, 50, name="Ammonia", product="ammonia")
    total(db, 300, year=2024)
    checked(db)
    first = exported(db, tmp_path / "a")
    assert first == exported(db, tmp_path / "b", NOW + timedelta(days=1500))
    assert [r["product_key"] for r in first["shares"]] == ["ammonia", "methanol"]
    assert first["shares"][1] == {
        "product_key": "methanol", "year": 2024, "basis": "capacity", "placed": 100_000, "world": 300_000,
        "world_year": 2024, "unit": "t/y", "placed_pct": 33.3, "unplaced_pct": 66.7, "sites": 1, "set_aside": 0,
        "top_country": "CN", "top_country_pct": 33.3, "hhi": 1111, "concentration_basis": "placed"}
    assert (first["shares"][0]["year"], first["shares"][0]["placed_pct"]) == (2025, None)


def test_status_says_what_is_missing(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    settings.atlas_dir.mkdir(parents=True)
    shutil.copy(FIXTURE, settings.atlas_dir / "produits.yaml")
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    db = store.open_db(settings, create=True)
    with db.transaction() as conn:
        for key in ("methanol", "ammonia"):
            ensure_product(conn, key)

    def status() -> list[str]:
        capsys.readouterr()
        cli.main(["atlas", "status"])
        return capsys.readouterr().out.splitlines()

    assert status()[-2:] == ["Méthanol : part inconnue, pas de total mondial utilisable (objectif 70 %)",
                             "1 autre produit : 0 avec une part connue."]
    add(db, 34, year=2024)
    add(db, 50, product="ammonia", name="Ammonia")
    total(db, 100, year=2024)
    total(db, 100, product="ammonia")
    published(db, "DE", 50, year=2024)
    checked(db)
    assert status()[-2:] == [
        "Méthanol : 34 % de la capacité mondiale placée en 2024 (objectif 70 %), il manque surtout l'Europe",
        "1 autre produit : 1 avec une part connue."]
    add(db, 40, name="More", year=2024)
    checked(db)
    assert status()[-2] == "Méthanol : 74 % de la capacité mondiale placée en 2024 (objectif 70 %)"


def test_status_says_how_many_sites_were_set_aside(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    settings.atlas_dir.mkdir(parents=True)
    shutil.copy(FIXTURE, settings.atlas_dir / "produits.yaml")
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    db = store.open_db(settings, create=True)

    def status() -> str:
        capsys.readouterr()
        cli.main(["atlas", "status"])
        return next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Méthanol"))

    add(db, 100, "b/d", name="Barrels", year=2024)
    checked(db)
    assert status() == ("Méthanol : part inconnue, pas de total mondial utilisable (objectif 70 %) ; "
                        "1 usine mise de côté faute de conversion")
    total(db, 100, year=2024)
    assert status() == "Méthanol : part inconnue, 1 usine mise de côté faute de conversion (objectif 70 %)"
    add(db, 100, "b/d", name="More barrels", year=2024, lat=10.0)
    add(db, 34, name="Readable", year=2024, lat=20.0)
    checked(db)
    assert status() == ("Méthanol : 34 % de la capacité mondiale placée en 2024 (objectif 70 %), il manque surtout "
                        "la Chine ; 2 usines mises de côté faute de conversion")


@pytest.mark.parametrize(("placed", "said"), [(69.96, "69,9 %"), (69.99999999999999, "69,9 %"), (34, "34 %"),
                                              (57.3, "57,3 %"), (70, "70 %"), (70.04, "70 %")])
def test_a_share_below_its_target_never_reads_as_the_target(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                            capsys: pytest.CaptureFixture[str], placed: float,
                                                            said: str) -> None:
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    db = store.open_db(settings, create=True)
    add(db, placed)
    total(db, 100)
    checked(db)
    cli.main(["atlas", "status"])
    assert f"\nMéthanol : {said} de la capacité mondiale" in capsys.readouterr().out


OLD_CHECKS = "Contrôles anciens : lancez « ./bin/goulot atlas check » avant de lire les parts."


def test_duplicate_notes_of_older_checks_are_said(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    settings.atlas_dir.mkdir(parents=True)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    db = store.open_db(settings, create=True)
    add(db, 10, name="A", **SAME)
    add(db, 10, name="B", **SAME)
    total(db, 100)
    checked(db)

    def run(action: str) -> str:
        capsys.readouterr()
        cli.main(["atlas", action])
        return capsys.readouterr().out

    assert "Contrôles anciens" not in run("status") + run("export")
    sql(db, "UPDATE atlas_sites SET issues_json = ?",
        '[{"code": "probable_duplicate", "detail": "avec un autre site"}]')  # as written before
    assert run("status").count(OLD_CHECKS) == 1 and run("export").count(OLD_CHECKS) == 1
    assert "Contrôles anciens" not in json.dumps(atlas_export.load_export(settings.atlas_dir / "export"),
                                                ensure_ascii=False)
    checked(db)
    assert "Contrôles anciens" not in run("status")


# --- plants told apart by their numbers add up -----------------------------------------------------------------
def numbered(db: Database, value: float | None, name: str, ids: dict[str, str] | None = None, *,
             country: str = "US", **more: Any) -> int:
    """A site of one company at one place, with its registry numbers."""
    number = add(db, value, name=name, country=country, operator="Example Chemical", lat=29.25, lon=-95.21, **more)
    sql(db, "UPDATE atlas_sites SET registry_ids_json = ? WHERE id = ?", json.dumps(ids or {}), number)
    return number


@pytest.mark.parametrize("registry", ["cdr", "tri"])
def test_plants_told_apart_add_up_beside_their_complex(tmp_path: Path, registry: str) -> None:
    db = atlas_db(tmp_path)
    whole = numbered(db, None, "Complex R", urls=(OFFICIAL,))
    cap(db, whole, 500, basis="capacity")
    numbered(db, 100, "Plant C", {registry: "1"}, basis="production")
    numbered(db, 120, "Plant D", {registry: "2"}, basis="production")
    total(db, 1000, basis="production")
    assert [(a, b) for a, b, _ in checked(db).duplicates] == [(1, 2), (1, 3)]
    assert (share(db).basis, share(db).placed, share(db).sites) == ("production", 220_000, 2)
    assert concentration(db).top_country_pct == 22
    total(db, 1000)  # on capacity, only the complex has a figure: it counts alone
    assert (share(db).basis, share(db).placed, share(db).sites) == ("capacity", 500_000, 1)


def test_four_chained_sites_count_each_numbered_plant(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    numbered(db, 100, "Plant C", {"cdr": "1", "tri": "A"})
    numbered(db, None, "Complex R", urls=(OFFICIAL,))
    numbered(db, 100, "Plant D", {"cdr": "2", "tri": "B"})
    numbered(db, 100, "Plant E", {"cdr": "3"})
    total(db, 250)
    assert checked(db).over_total == ("methanol",)
    assert (share(db).placed, share(db).sites) == (300_000, 3)


def test_sites_without_numbers_still_count_once(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    for name in ("R", "S", "T"):
        numbered(db, 100, name)
    numbered(db, 100, "Numbered", {"cdr": "1"})  # the others may be this very plant
    total(db, 150)
    assert checked(db).over_total == ()
    assert (share(db).placed, share(db).sites) == (100_000, 1)
