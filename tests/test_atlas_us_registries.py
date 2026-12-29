"""American plants placed from the EPA's Toxics Release Inventory, without any AI. Invented companies and towns,
with the real columns and types of the registry's answers."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest

from goulot.atlas import checks, store
from goulot.atlas import export as atlas_export
from goulot.atlas.products import load_products
from goulot.atlas.registries import ImportReport, RegistryError, us_epa
from goulot.atlas.registries.us_epa import fetch_facility, fetch_tri_producers, import_us
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.net.transport import OutboundBlocked, ResponseTooLarge
from goulot.settings import Settings
from tests.atlas_helpers import FIXTURE, NOW, add_test_capacity, add_test_site, atlas_db, fixture_products
from tests.test_prices import client

EPA = Path(__file__).parent / "fixtures" / "atlas" / "epa"
FORM: dict[str, Any] = json.loads((EPA / "tri_forms.json").read_text(encoding="utf-8"))[0]
FACILITY: dict[str, Any] = json.loads((EPA / "tri_facility.json").read_text(encoding="utf-8"))[0]
METHANOL, AMMONIA = "0000001", "0000002"
ONE, TWO = "00000EXMPL00001", "00000EXMPL00002"
YEAR = 2025  # the last complete year in December 2026
LATER = NOW + timedelta(days=3)


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(us_epa, "PAUSE_S", 0.0)
    monkeypatch.setattr(us_epa, "RETRY_WAIT_S", 0.0)


def form(facility: str = ONE, doc: str | None = None, **columns: Any) -> dict[str, Any]:
    return {**FORM, "tri_facility_id": facility, "doc_ctrl_num": doc or f"doc-{facility}", **columns}


def record(facility: str = ONE, **columns: Any) -> dict[str, Any]:
    return {**FACILITY, "tri_facility_id": facility, **columns}


class Epa:
    """The two addresses of the registry, answered from memory."""

    def __init__(self, forms: dict[tuple[str, int], list[dict[str, Any]]] | None = None,
                 facilities: list[dict[str, Any]] | None = None) -> None:
        self.forms = forms or {}
        self.facilities = {f["tri_facility_id"]: f for f in facilities or [record()]}
        self.broken: dict[str, httpx2.Response] = {}  # part of a path → what the registry answers instead
        self.seen: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append(request)
        assert request.url.host == "data.epa.gov" and request.url.scheme == "https"
        path = request.url.path
        for part, answer in self.broken.items():
            if part in path:
                return answer
        found = re.fullmatch(r"/dmapservice/tri\.tri_reporting_form/tri_chem_id/equals/(\w+)/and/reporting_year/"
                             r"equals/(\d{4})/join/tri\.tri_chem_activity/(\d+):(\d+)/json", path)
        if found:
            rows = self.forms.get((found[1], int(found[2])), [])
            return httpx2.Response(200, json=rows[int(found[3]) - 1:int(found[4])])
        found = re.fullmatch(r"/efservice/tri_facility/tri_facility_id/(\w+)/JSON", path)
        assert found, path
        row = self.facilities.get(found[1])
        return httpx2.Response(200, json=[row] if row else [])

    def paths(self, part: str) -> list[str]:
        return [r.url.path for r in self.seen if part in r.url.path]


def one_plant(**columns: Any) -> Epa:
    return Epa({(METHANOL, YEAR): [form()]}, [record(**columns)])


def base(tmp_path: Path, **tri: str) -> Database:
    """A map whose products named here are followed by the American registry."""
    tri = tri or {"methanol": METHANOL}
    db = atlas_db(tmp_path)
    products = [replace(p, registries={"tri": tri[p.key]} if p.key in tri else {}) for p in fixture_products()]
    with db.transaction() as conn:
        store.sync_products(conn, products, NOW)
    return db


def run(db: Database, epa: Epa, now: datetime = NOW, lines: list[str] | None = None) -> ImportReport:
    said: Callable[[str], None] = (lines.append if lines is not None else lambda line: None)
    return import_us(db, client(epa), now, said)


def rows(db: Database, sql: str) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(sql)]


def sites(db: Database) -> list[dict[str, Any]]:
    return rows(db, "SELECT * FROM atlas_sites ORDER BY id")


def capacities(db: Database) -> list[dict[str, Any]]:
    return rows(db, "SELECT * FROM atlas_capacities ORDER BY id")


def dump(db: Database) -> str:
    with db.connect() as conn:
        return "\n".join(conn.iterdump())


def links(db: Database, site_id: int) -> list[tuple[str, str]]:
    """(address, day of reading) of the sources of a site."""
    with db.connect() as conn:
        found = conn.execute("SELECT s.url, s.read_on FROM atlas_site_sources l JOIN atlas_sources s "
                             "ON s.id = l.source_id WHERE l.site_id = ? AND l.field = '' ORDER BY s.id", (site_id,))
        return [(r["url"], r["read_on"]) for r in found]


def record_url(facility: str = ONE) -> str:
    return f"https://data.epa.gov/efservice/tri_facility/tri_facility_id/{facility}/JSON"


def content(db: Database) -> list[str]:
    return [line for line in dump(db).splitlines() if line.startswith("INSERT")]


# --- who is a producer ------------------------------------------------------------------------------------
def test_tri_producer_becomes_site_with_epa_source(tmp_path: Path) -> None:
    db = base(tmp_path)
    report = run(db, one_plant())
    assert report == ImportReport(created=1, capacities=1)
    [site] = sites(db)
    assert site["kind"] == "plant" and site["name"] == "EXAMPLE CHEMICALS LLC NORTH PLANT"
    assert site["operator"] == "EXAMPLE HOLDING CORP" and site["group_name"] == "EXAMPLE HOLDING CORP"
    assert json.loads(site["legal_names_json"]) == ["EXAMPLE CHEMICALS LLC NORTH PLANT"]
    assert (site["country_iso2"], site["city"], site["province"]) == ("US", "Port Example", "TX")
    assert (site["lat"], site["lon"], site["precision"]) == (29.25, -95.21, "exact")
    assert site["status"] == "operating" and site["confidence"] == "high" and site["issues_json"] == "[]"
    assert json.loads(site["registry_ids_json"]) == {"tri": ONE, "frs": "110000000001"}
    [capacity] = capacities(db)
    assert capacity["site_id"] == site["id"] and capacity["product_key"] == "methanol"
    assert capacity["value"] is None and capacity["value_low"] is None and capacity["value_high"] is None
    assert (capacity["basis"], capacity["unit"], capacity["form"], capacity["year"]) == ("capacity", "t/y", "", YEAR)
    assert capacity["confidence"] == "high" and capacity["batch_id"] == site["batch_id"]
    [batch] = rows(db, "SELECT * FROM atlas_batches")
    assert (batch["kind"], batch["origin"], batch["product_key"], batch["zone"], batch["report_sha256"]) == (
        "registry", "registry", "methanol", "americas", None)
    sources = {r["id"]: r for r in rows(db, "SELECT * FROM atlas_sources")}
    [link] = rows(db, "SELECT * FROM atlas_site_sources")
    assert sources[link["source_id"]]["url"] == record_url()
    assert sources[capacity["source_id"]]["url"] == (
        "https://data.epa.gov/dmapservice/tri.tri_reporting_form/tri_chem_id/equals/0000001/and/reporting_year/"
        "equals/2025/join/tri.tri_chem_activity/1:300/json")
    for source in sources.values():
        assert source["publisher"] == "US EPA, Toxics Release Inventory" and source["reliability"] == 0.9


def test_tri_facility_that_only_processes_is_ignored(tmp_path: Path) -> None:
    db = base(tmp_path)
    epa = Epa({(METHANOL, YEAR): [form(produce="0", used_processed="1"),
                                  form(TWO, active_status="0"),
                                  form(TWO, doc="x", produce=None)]})
    assert run(db, epa) == ImportReport()
    assert sites(db) == [] and epa.paths("tri_facility_id") == []


def test_tri_byproduct_or_impurity_only_is_not_a_producer(tmp_path: Path) -> None:
    db = base(tmp_path)
    nothing = {"used_processed": "0", "sale_distribution": "0"}
    epa = Epa({(METHANOL, YEAR): [form(byproduct="1", **nothing), form(TWO, manufacture_impurity="1", **nothing)]})
    assert run(db, epa) == ImportReport()
    assert sites(db) == []


def test_flags_are_read_as_text(tmp_path: Path) -> None:
    epa = Epa({(METHANOL, YEAR): [form(produce="0"), form(TWO, sale_distribution="0", used_processed="0")]})
    answer = fetch_tri_producers(client(epa), METHANOL, YEAR)
    assert (answer.year, answer.forms, answer.producers, answer.incomplete) == (YEAR, 2, (), False)
    db = base(tmp_path)
    run(db, one_plant(fac_closed_ind="0"))
    assert sites(db)[0]["status"] == "operating"
    other = base(tmp_path / "closed")
    run(other, one_plant(fac_closed_ind="1"))
    assert sites(other)[0]["status"] == "closed"


def test_made_for_own_use_is_a_producer_of_medium_confidence(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, Epa({(METHANOL, YEAR): [form(sale_distribution="0", used_processed="1")]}))
    assert sites(db)[0]["confidence"] == "medium" and capacities(db)[0]["confidence"] == "medium"
    epa = Epa({(METHANOL, YEAR): [form(sale_distribution="0", used_processed="1"), form(doc="second")]})
    [producer] = fetch_tri_producers(client(epa), METHANOL, YEAR).producers
    assert producer.registry_id == ONE and producer.for_sale


def test_contacts_of_the_registry_never_reach_the_base(tmp_path: Path) -> None:
    assert all(f"CANARY-{name}" in {*FORM.values(), *FACILITY.values()} for name in (
        "certif_name", "certif_signature", "technical_contact_email", "asgn_public_phone", "mail_street_address",
        "street_address"))
    db = base(tmp_path)
    lines: list[str] = []
    report = run(db, one_plant(), lines=lines)
    assert report.created == 1
    assert "CANARY" not in dump(db) + "".join(lines) + repr(report)
    epa = one_plant()
    assert "CANARY" not in repr(fetch_tri_producers(client(epa), METHANOL, YEAR))
    assert "CANARY" not in repr(fetch_facility(client(epa), ONE))


# --- where it is ------------------------------------------------------------------------------------------
def placed(**columns: Any) -> tuple[float | None, float | None, str, float | None]:
    facility = fetch_facility(client(one_plant(**columns)), ONE)
    return facility.lat, facility.lon, facility.precision, facility.gap_km


def test_western_longitude_is_negated_guam_is_not(tmp_path: Path) -> None:
    nowhere = {"fac_latitude": None, "fac_longitude": None}
    assert placed(**nowhere)[1] == -95.21
    assert placed(pref_longitude=-95.21, **nowhere)[1] == -95.21
    assert placed(state_abbr="GU", pref_latitude=13.4, pref_longitude=144.7, **nowhere)[:2] == (13.4, 144.7)
    assert placed(state_abbr="MP", pref_latitude=15.2, pref_longitude=145.7, **nowhere)[1] == 145.7
    db = base(tmp_path)
    run(db, one_plant(state_abbr="GU", pref_latitude=13.4, pref_longitude=144.7, **nowhere))
    assert sites(db)[0]["country_iso2"] == "GU"
    assert rows(db, "SELECT zone FROM atlas_batches")[0]["zone"] == "rest_of_world"
    # out of range: as if the registry said nothing
    assert placed(pref_latitude=129.0, **nowhere) == (None, None, "region", None)


def test_position_accuracy_sets_the_precision() -> None:
    assert placed(pref_accuracy=1000)[2] == "exact"
    assert placed(pref_accuracy=1001)[2] == "city"
    assert placed(pref_accuracy=None)[2] == "city"


def test_position_in_degrees_minutes_seconds_used_when_alone() -> None:
    assert placed(pref_latitude=None, pref_longitude=None, pref_accuracy=None,
                  fac_latitude=291521, fac_longitude=951236) == (29.2558, -95.21, "exact", None)
    assert placed(pref_latitude=None, fac_latitude=0, fac_longitude=0) == (None, None, "region", None)


def test_two_positions_far_apart_lower_the_precision(tmp_path: Path) -> None:
    lat, lon, precision, gap = placed(fac_latitude=292500)
    assert (lat, lon, precision) == (29.25, -95.21, "city") and gap is not None and 18 < gap < 19
    db = base(tmp_path)
    run(db, one_plant(fac_latitude=292500))
    [site] = sites(db)
    assert site["precision"] == "city"
    assert json.loads(site["issues_json"]) == [
        {"code": "position", "detail": "19 km entre les deux positions du registre"}]


def test_facility_without_position_is_never_placed_by_town_name(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, one_plant(city_name="FREEPORT", pref_latitude=None, pref_longitude=None, pref_accuracy=None,
                      fac_latitude=None, fac_longitude=None))
    [site] = sites(db)
    assert (site["city"], site["lat"], site["lon"], site["precision"]) == ("Freeport", None, None, "region")


def test_names_of_the_parent_company(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, one_plant(standardized_parent_company="NA", standardized_foreign_parent_company="EXAMPLE FOREIGN SA"))
    [site] = sites(db)
    assert site["operator"] == site["name"] and site["group_name"] == "EXAMPLE FOREIGN SA"
    other = base(tmp_path / "none")
    run(other, one_plant(standardized_parent_company=None, standardized_foreign_parent_company="NA",
                         epa_registry_id=None))
    [site] = sites(other)
    assert site["operator"] == site["name"] and site["group_name"] is None
    assert json.loads(site["registry_ids_json"]) == {"tri": ONE}


# --- years, pages and errors ------------------------------------------------------------------------------
def test_empty_newest_year_falls_back_to_the_year_before(tmp_path: Path) -> None:
    db = base(tmp_path)
    epa = Epa({(METHANOL, YEAR - 2): [form(reporting_year=str(YEAR - 2))]})
    assert run(db, epa).created == 1
    assert capacities(db)[0]["year"] == YEAR - 2
    assert [re.findall(r"reporting_year/equals/(\d+)", p)[0] for p in epa.paths("tri_chem_id")] == [
        "2025", "2024", "2023"]
    october = Epa({(METHANOL, 2024): [form()]})
    run(base(tmp_path / "october"), october, now=datetime(2026, 10, 31, tzinfo=UTC))
    assert "/reporting_year/equals/2024/" in october.paths("tri_chem_id")[0]
    november = Epa({(METHANOL, 2025): [form()]})
    run(base(tmp_path / "november"), november, now=datetime(2026, 11, 1, tzinfo=UTC))
    assert "/reporting_year/equals/2025/" in november.paths("tri_chem_id")[0]


def test_empty_registry_answer_keeps_previous_sites_and_reports_error(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, one_plant())
    before = content(db)
    empty = Epa({})
    report = run(db, empty, now=LATER)
    assert report == ImportReport(errors=report.errors)  # never "zero sites": nothing is counted as gone
    [error] = report.errors
    assert error.startswith("Méthanol : ") and "aucune déclaration" in error
    assert len(empty.paths("tri_chem_id")) == 1  # the year the base already holds: no older one is asked
    assert content(db) == before
    never = Epa({})
    [error] = run(base(tmp_path / "never"), never).errors
    assert "aucune déclaration pour les années 2023 à 2025" in error and len(never.paths("tri_chem_id")) == 3


def test_second_page_is_read_and_overlap_is_said(tmp_path: Path) -> None:
    users = [form(TWO, doc=f"user-{i}", produce="0") for i in range(300)]
    db = base(tmp_path)
    epa = Epa({(METHANOL, YEAR): [*users, form()]})
    report = run(db, epa)
    assert report == ImportReport(created=1, capacities=1)
    assert [p.split("/")[-2] for p in epa.paths("tri_chem_id")] == ["1:300", "301:600"]
    assert rows(db, "SELECT url FROM atlas_sources WHERE url LIKE '%301:600%'")
    lines: list[str] = []
    overlap = Epa({(METHANOL, YEAR): [*users, users[0], form()]})
    report = run(base(tmp_path / "overlap"), overlap, lines=lines)
    assert report.created == 1
    assert report.errors == ("Méthanol : liste peut-être incomplète (des pages du registre se recouvrent ou manquent).",)
    assert any("301 déclarations" in line for line in lines)
    assert fetch_tri_producers(client(overlap), METHANOL, YEAR).incomplete
    endless = Epa({(METHANOL, YEAR): [form(doc=f"d{i}", produce="0") for i in range(6001)]})
    with pytest.raises(RegistryError, match="trop de pages"):
        fetch_tri_producers(client(endless), METHANOL, YEAR)


@pytest.mark.parametrize(("answer", "words"), [
    (httpx2.Response(500, text="CANARY"), "HTTP 500"),
    (httpx2.Response(200, text="<html>CANARY"), "illisible"),
    (httpx2.Response(200, json={"error": "CANARY"}), "illisible"),
    (httpx2.Response(200, json=[{"CANARY": "1"}]), "illisible"),
    (httpx2.Response(200, content=b"PK\x03\x04CANARY", headers={"content-type": "application/json"}), "archive"),
])
def test_bad_answer_is_an_error_never_zero_sites(answer: httpx2.Response, words: str) -> None:
    epa = one_plant()
    epa.broken = {"tri_chem_id": answer}
    with pytest.raises(RegistryError, match=words) as caught:
        fetch_tri_producers(client(epa), METHANOL, YEAR)
    assert "CANARY" not in str(caught.value)


def test_one_product_in_error_leaves_the_others_imported(tmp_path: Path) -> None:
    db = base(tmp_path, methanol=METHANOL, ammonia=AMMONIA)
    epa = Epa({(METHANOL, YEAR): [form()], (AMMONIA, YEAR): [form(TWO)]}, [record(), record(TWO)])

    def unreachable(request: httpx2.Request) -> httpx2.Response:
        if f"/{METHANOL}/" in request.url.path:
            raise httpx2.ConnectError("CANARY")
        return epa(request)

    report = import_us(db, client(unreachable), NOW)
    assert report.created == 1 and [c["product_key"] for c in capacities(db)] == ["ammonia"]
    [error] = report.errors
    assert error.startswith("Méthanol : ") and "ConnectError" in error and "CANARY" not in error


def test_facility_unknown_to_the_registry_is_rejected(tmp_path: Path) -> None:
    db = base(tmp_path)
    epa = Epa({(METHANOL, YEAR): [form(), form(TWO)]})
    report = run(db, epa)
    assert (report.created, report.rejected) == (1, 1)
    [error] = report.errors
    assert error.startswith("Méthanol : ") and TWO in error


# --- running again ----------------------------------------------------------------------------------------
def test_facility_asked_once_for_two_products(tmp_path: Path) -> None:
    db = base(tmp_path, methanol=METHANOL, ammonia=AMMONIA)
    epa = Epa({(METHANOL, YEAR): [form()], (AMMONIA, YEAR): [form()]})
    run(db, epa)
    assert len(epa.paths("tri_facility_id")) == 1


def test_facility_making_two_products_is_one_site(tmp_path: Path) -> None:
    db = base(tmp_path, methanol=METHANOL, ammonia=AMMONIA)
    report = run(db, Epa({(METHANOL, YEAR): [form()], (AMMONIA, YEAR): [form()]}))
    assert report == ImportReport(created=1, capacities=2)
    [site] = sites(db)
    assert [(c["site_id"], c["product_key"], c["form"]) for c in capacities(db)] == [
        (site["id"], "methanol", ""), (site["id"], "ammonia", "ammoniac (NH3)")]


def test_registry_import_is_idempotent(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, one_plant())
    before = content(db)
    assert run(db, one_plant()) == ImportReport(unchanged=1)
    assert content(db) == before


def test_second_run_another_day_adds_nothing(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, one_plant())
    before = content(db)
    assert run(db, one_plant(facility_name="RENAMED", fac_closed_ind="1"), now=LATER) == ImportReport(unchanged=1)
    assert content(db) == before


def test_newer_year_adds_its_source_once(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, one_plant())
    next_year = Epa({(METHANOL, YEAR + 1): [form()]})
    report = run(db, next_year, now=datetime(2027, 11, 5, tzinfo=UTC))
    assert report == ImportReport(completed=1)
    assert len(rows(db, "SELECT * FROM atlas_site_sources")) == 2 and len(capacities(db)) == 1
    before = content(db)
    assert run(db, next_year, now=datetime(2027, 11, 9, tzinfo=UTC)) == ImportReport(unchanged=1)
    assert content(db) == before


def test_known_site_only_has_its_empty_fields_filled(tmp_path: Path) -> None:
    db = base(tmp_path)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Known", operator="Operator kept", country="US")
        conn.execute("UPDATE atlas_sites SET registry_ids_json = ? WHERE id = ?", (json.dumps({"tri": ONE}), site_id))
    report = run(db, one_plant())
    assert report == ImportReport(completed=1, capacities=1)
    [site] = sites(db)
    assert (site["name"], site["operator"], site["group_name"]) == ("Known", "Operator kept", "EXAMPLE HOLDING CORP")
    assert (site["city"], site["province"], site["lat"], site["lon"], site["precision"]) == (
        "Port Example", "TX", 29.25, -95.21, "exact")
    assert json.loads(site["registry_ids_json"]) == {"tri": ONE, "frs": "110000000001"}
    assert (record_url(), "2026-12-23") in links(db, site["id"])


def test_facility_gone_from_the_registry_is_counted_not_changed(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, Epa({(METHANOL, YEAR): [form(), form(TWO)]}, [record(), record(TWO)]))
    before = content(db)
    report = run(db, one_plant(), now=LATER)
    assert report == ImportReport(unchanged=1, gone=1)
    assert content(db) == before


def test_merged_site_receives_nothing_the_kept_one_does(tmp_path: Path) -> None:
    db = base(tmp_path, methanol=METHANOL, ammonia=AMMONIA)
    run(db, one_plant())
    with db.transaction() as conn:
        kept = add_test_site(conn, name="Kept", country="US")
        twin = conn.execute("SELECT MIN(id) FROM atlas_sites").fetchone()[0]
        conn.execute("UPDATE atlas_sites SET merged_into = ? WHERE id = ?", (kept, twin))
        conn.execute("UPDATE atlas_capacities SET site_id = ? WHERE site_id = ?", (kept, twin))
    merged = sites(db)[0]
    report = run(db, Epa({(METHANOL, YEAR): [form()], (AMMONIA, YEAR): [form()]}), now=LATER)
    assert report == ImportReport(completed=1, capacities=1)
    assert sites(db)[0] == merged and len(sites(db)) == 2
    assert [(c["site_id"], c["product_key"]) for c in capacities(db)] == [(kept, "methanol"), (kept, "ammonia")]
    assert json.loads(sites(db)[1]["registry_ids_json"])["tri"] == ONE
    assert (record_url(), "2026-12-26") in links(db, kept)


# --- the command and the formats ---------------------------------------------------------------------------
def test_command_says_what_it_does(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    epa = Epa({(METHANOL, year): [form()] for year in range(2024, 2100)})  # the command reads today's date
    monkeypatch.setattr(atlas_cli, "build_client", lambda allowlist: client(epa))
    with pytest.raises(SystemExit, match="Pas encore de carte sur ce Mac"):
        cli.main(["atlas", "registries", "--country", "us"])
    with store.open_db(settings, create=True).transaction() as conn:
        pass
    with pytest.raises(SystemExit, match="aucun produit"):
        cli.main(["atlas", "registries", "--country", "us"])
    with store.open_db(settings).transaction() as conn:
        store.sync_products(conn, fixture_products(), NOW)
    cli.main(["atlas", "registries", "--country", "us"])
    out = capsys.readouterr().out
    assert "comptez de cinq à quinze minutes" in out
    assert re.search(r"Méthanol : 1 déclaration, 1 usine qui en fabrique \(20\d\d\)", out)
    assert "Sites : 1 créé, 0 complété, 0 inchangé, 0 qui ne déclare plus son produit" in out
    with pytest.raises(SystemExit):
        cli.main(["atlas", "registries"])


def test_only_known_registry_keys_enter_the_formats(tmp_path: Path) -> None:
    listed = FIXTURE.read_text(encoding="utf-8").replace('{tri: "0000001"}', '{other: "1"}')
    (tmp_path / "produits.yaml").write_text(listed, encoding="utf-8")
    with pytest.raises(ValueError, match="clé non prévue « other »"):
        load_products(tmp_path / "produits.yaml")
    db = base(tmp_path)
    run(db, one_plant())
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET check_state = 'ok'")
        atlas_export.export(conn, tmp_path / "out", NOW)
        conn.execute("UPDATE atlas_sites SET registry_ids_json = '{\"other\": \"1\"}'")
        with pytest.raises(ValueError, match="hors format"):
            atlas_export.export(conn, tmp_path / "out", NOW)


# --- every value keeps its source ----------------------------------------------------------------------------
def test_completing_a_known_site_links_the_registry_record(tmp_path: Path) -> None:
    db = base(tmp_path)
    nowhere = {"pref_latitude": None, "pref_longitude": None, "fac_latitude": None, "fac_longitude": None}
    run(db, one_plant(**nowhere))
    [site] = sites(db)
    first = links(db, site["id"])
    assert run(db, one_plant(**nowhere), now=LATER) == ImportReport(unchanged=1)
    assert links(db, site["id"]) == first  # nothing changed, nothing linked
    assert run(db, one_plant(), now=NOW + timedelta(days=90)) == ImportReport(completed=1)
    assert sites(db)[0]["lat"] == 29.25
    assert links(db, site["id"]) == [*first, (record_url(), "2027-03-23")]
    merged = base(tmp_path / "merged")
    with merged.transaction() as conn:
        kept = add_test_site(conn, name="Kept", country="US")
        twin = add_test_site(conn, name="Twin", country="US")
        conn.execute("UPDATE atlas_sites SET registry_ids_json = ?, merged_into = ? WHERE id = ?",
                     (json.dumps({"tri": ONE}), kept, twin))
    run(merged, one_plant())
    assert (record_url(), "2026-12-23") in links(merged, kept)
    assert links(merged, twin) == [("https://www.epa.gov/x", "2026-12-23")]


# --- a registry that does not answer ---------------------------------------------------------------------------
class Flaky:
    """An `Epa` whose chosen addresses fail, always or the first times only."""

    def __init__(self, epa: Epa, part: str, failure: type[Exception] | int, times: int = 1_000_000) -> None:
        self.epa, self.part, self.failure, self.times = epa, part, failure, times
        self.asked: list[str] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.asked.append(request.url.path)
        if self.part in request.url.path and self.times > 0:
            self.times -= 1
            if isinstance(self.failure, int):
                return httpx2.Response(self.failure)
            raise self.failure("CANARY")
        return self.epa(request)


@pytest.mark.parametrize("failure", [httpx2.ReadTimeout, httpx2.ConnectError, 429, 503])
def test_second_try_after_a_timeout(tmp_path: Path, failure: type[Exception] | int,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(us_epa, "RETRY_WAIT_S", 5.0)
    monkeypatch.setattr(us_epa.time, "sleep", waits.append)
    for name, part in (("forms", "tri_chem_id"), ("record", "tri_facility_id")):
        flaky = Flaky(one_plant(), part, failure, times=1)
        db = base(tmp_path / name)
        assert import_us(db, client(flaky), NOW) == ImportReport(created=1, capacities=1)
        assert len([p for p in flaky.asked if part in p]) == 2
    assert waits.count(5.0) == 2


@pytest.mark.parametrize("failure", [404, 403, OutboundBlocked, ResponseTooLarge])
def test_no_second_try_for_a_refusal(tmp_path: Path, failure: type[Exception] | int) -> None:
    flaky = Flaky(one_plant(), "tri_facility_id", failure)
    report = import_us(base(tmp_path), client(flaky), NOW)
    assert (report.created, report.rejected) == (0, 1)
    assert len([p for p in flaky.asked if "tri_facility_id" in p]) == 1


def test_one_unanswered_record_is_left_aside_alone(tmp_path: Path) -> None:
    db = base(tmp_path, methanol=METHANOL, ammonia=AMMONIA)
    both = [form(), form(TWO)]
    flaky = Flaky(Epa({(METHANOL, YEAR): both, (AMMONIA, YEAR): both}, [record(), record(TWO)]),
                  f"tri_facility_id/{TWO}", 503)
    report = import_us(db, client(flaky), NOW)
    assert (report.created, report.capacities, report.rejected) == (1, 2, 1)
    assert [e.split(" : ")[0] for e in report.errors] == ["Méthanol", "Ammoniac"]
    assert all(TWO in e and "HTTP 503" in e and e.endswith("usine laissée de côté.") for e in report.errors)
    assert len([p for p in flaky.asked if TWO in p]) == 2  # one try and its second, once a run


def test_three_failures_in_a_row_stop_the_import(tmp_path: Path) -> None:
    stop = "Le registre américain ne répond plus : relancez la commande plus tard."
    three, crude = "00000EXMPL00003", "0000003"
    plants = [form(), form(TWO), form(three)]
    fourth = "00000EXMPL00004"
    epa = Epa({(crude, YEAR): [form(fourth)], (METHANOL, YEAR): plants, (AMMONIA, YEAR): plants},
              [record(fourth)])
    db = base(tmp_path, crude_oil=crude, methanol=METHANOL, ammonia=AMMONIA)  # in this order of priority
    flaky = Flaky(epa, "tri_facility_id", 503, times=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if f"/{METHANOL}/" in request.url.path:
            flaky.times = 1_000_000  # the registry falls silent after the first product
        return flaky(request)

    lines: list[str] = []
    report = import_us(db, client(handler), NOW, lines.append)
    assert report.errors[-1] == stop and lines[-1] == stop
    assert report.created == 1 and [c["product_key"] for c in capacities(db)] == ["crude_oil"]
    assert len(flaky.asked) == 2 + 1 + 3 * 2 and not any(AMMONIA in p for p in flaky.asked)
    silent = Flaky(Epa(), "tri_chem_id", httpx2.ConnectError)
    report = import_us(base(tmp_path / "silent", crude_oil=crude, methanol=METHANOL, ammonia=AMMONIA),
                       client(silent), NOW)
    assert report.errors[-1] == stop and len(report.errors) == 3 and len(silent.asked) == 6
    assert "CANARY" not in "".join(report.errors)


def test_an_answer_between_failures_starts_the_count_again(tmp_path: Path) -> None:
    plants = [form(), form(TWO), form("00000EXMPL00003")]
    epa = Epa({(METHANOL, YEAR): plants}, [record(TWO)])
    epa.broken = {f"tri_facility_id/{ONE}": httpx2.Response(503),
                  "tri_facility_id/00000EXMPL00003": httpx2.Response(503)}
    epa.facilities["00000EXMPL00004"] = record("00000EXMPL00004")
    epa.forms[(METHANOL, YEAR)].append(form("00000EXMPL00004"))
    report = run(base(tmp_path), epa)
    assert (report.created, report.rejected) == (2, 2) and "ne répond plus" not in "".join(report.errors)


def test_missing_page_after_a_full_one_ends_the_list(tmp_path: Path) -> None:
    users = [form(TWO, doc=f"user-{i}", produce="0") for i in range(299)]
    flaky = Flaky(Epa({(METHANOL, YEAR): [*users, form()]}), "301:600", 404)
    report = import_us(base(tmp_path), client(flaky), NOW)
    assert report.created == 1
    [error] = report.errors
    assert error.startswith("Méthanol : liste peut-être incomplète")
    first = Flaky(Epa({(METHANOL, YEAR - 1): [form()]}), f"equals/{YEAR}/", 404)  # first page: an empty year
    answer = fetch_tri_producers(client(first), METHANOL, YEAR)
    assert (answer.forms, answer.incomplete) == (0, False)
    assert import_us(base(tmp_path / "first"), client(first), NOW) == ImportReport(created=1, capacities=1)


# --- what the base already holds -----------------------------------------------------------------------------
def test_year_already_read_is_never_replaced_by_an_older_one(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, one_plant())
    before = content(db)
    older = Epa({(METHANOL, YEAR - 1): [form(TWO)]}, [record(TWO)])
    report = run(db, older, now=LATER)
    [error] = report.errors
    assert error.startswith(f"Méthanol : aucune déclaration pour {YEAR}, année déjà lue")
    assert report == ImportReport(errors=report.errors) and content(db) == before
    assert len(older.paths("tri_chem_id")) == 1


def test_planned_row_hides_neither_the_plant_nor_the_newer_year(tmp_path: Path) -> None:
    db = base(tmp_path)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Known", country="US")
        conn.execute("UPDATE atlas_sites SET registry_ids_json = ? WHERE id = ?", (json.dumps({"tri": ONE}), site_id))
        add_test_capacity(conn, site_id, 5, "kt/y", year=2030, basis="planned")
    assert run(db, one_plant()) == ImportReport(completed=1, capacities=1)
    assert [(c["basis"], c["year"]) for c in capacities(db)] == [("planned", 2030), ("capacity", YEAR)]
    with db.transaction() as conn:
        add_test_capacity(conn, site_id, 7, "kt/y", year=2031)  # another source's year says nothing of the registry's
    next_year = Epa({(METHANOL, YEAR + 1): [form()]})
    assert run(db, next_year, now=datetime(2027, 11, 5, tzinfo=UTC)) == ImportReport(completed=1)
    assert any(f"/equals/{YEAR + 1}/" in url for url, _ in links(db, site_id))


@pytest.mark.parametrize("column", ["fac_closed_ind", "pref_latitude", "pref_accuracy", "fac_longitude",
                                    "epa_registry_id", "standardized_parent_company", "city_name"])
def test_record_without_a_column_is_unusable(tmp_path: Path, column: str) -> None:
    cut = record()
    del cut[column]
    db = base(tmp_path)
    report = run(db, Epa({(METHANOL, YEAR): [form()]}, [cut]))
    assert (report.created, report.rejected) == (0, 1) and sites(db) == []
    assert run(db, one_plant(**{column: None})) == ImportReport(created=1, capacities=1)  # null is not missing


def test_american_samoa_lies_south_of_the_equator() -> None:
    nowhere = {"fac_latitude": None, "fac_longitude": None}
    for latitude in (14.3, -14.3):
        assert placed(state_abbr="AS", pref_latitude=latitude, pref_longitude=170.7, **nowhere)[:2] == (-14.3, -170.7)


def test_position_note_joins_the_others(tmp_path: Path) -> None:
    other, position = {"code": "other", "detail": "x"}, {"code": "position", "detail": "old"}
    new = {"code": "position", "detail": "19 km entre les deux positions du registre"}
    for name, before, after in (("joins", [other], [other, new]), ("kept", [position], [position])):
        db = base(tmp_path / name)
        with db.transaction() as conn:
            site_id = add_test_site(conn, name="Known", country="US")
            conn.execute("UPDATE atlas_sites SET registry_ids_json = ?, issues_json = ? WHERE id = ?",
                         (json.dumps({"tri": ONE}), json.dumps(before), site_id))
        run(db, one_plant(fac_latitude=292500))
        assert json.loads(sites(db)[0]["issues_json"]) == after


def test_overlapping_pages_count_no_plant_as_gone(tmp_path: Path) -> None:
    db = base(tmp_path)
    run(db, Epa({(METHANOL, YEAR): [form(), form(TWO)]}, [record(), record(TWO)]))
    users = [form(TWO, doc=f"user-{i}", produce="0") for i in range(299)]
    report = run(db, Epa({(METHANOL, YEAR): [form(), *users, users[0]]}), now=LATER)
    assert report.gone == 0 and len(report.errors) == 1


# --- beside another source ------------------------------------------------------------------------------------
def test_tri_row_added_beside_another_source(tmp_path: Path) -> None:
    db = base(tmp_path)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Known", country="US")
        conn.execute("UPDATE atlas_sites SET registry_ids_json = ? WHERE id = ?", (json.dumps({"tri": ONE}), site_id))
        add_test_capacity(conn, site_id, 5, "kt/y", year=2023, basis="production")
    assert run(db, one_plant()) == ImportReport(completed=1, capacities=1)
    [theirs, mine] = capacities(db)
    assert (theirs["basis"], theirs["value"]) == ("production", 5)
    assert (mine["site_id"], mine["basis"], mine["value"], mine["year"]) == (site_id, "capacity", None, YEAR)
    before = content(db)
    assert run(db, one_plant()) == ImportReport(unchanged=1)
    assert content(db) == before


def test_tri_year_of_a_strange_address_is_ignored(tmp_path: Path) -> None:
    db = base(tmp_path)
    start = f"https://data.epa.gov/dmapservice/tri.tri_reporting_form/tri_chem_id/equals/{METHANOL}/"
    with db.transaction() as conn:
        for year in ("abcd", "20255", "9999", "", str(NOW.year + 1)):
            store.add_source(conn, f"{start}and/reporting_year/equals/{year}/join", "Test", "2026-12-23")
    epa = one_plant()
    assert run(db, epa) == ImportReport(created=1, capacities=1)
    assert [re.findall(r"reporting_year/equals/(\d+)", p)[0] for p in epa.paths("tri_chem_id")] == [str(YEAR)]


# --- found by the facility number -----------------------------------------------------------------------------
FRS = "110000000001"  # the facility number of the fixture's record


def under_frs(db: Database, name: str, operator: str | None = None, country: str = "US", **ids: str) -> int:
    with db.transaction() as conn:
        site_id = add_test_site(conn, name=name, operator=operator, country=country)
        conn.execute("UPDATE atlas_sites SET registry_ids_json = ? WHERE id = ?",
                     (json.dumps({"frs": FRS, **ids}), site_id))
    return site_id


def numbers(db: Database) -> list[str | None]:
    return [json.loads(s["registry_ids_json"]).get("tri") for s in sites(db)]


def test_tri_finds_a_site_by_its_facility_number(tmp_path: Path) -> None:
    db = base(tmp_path)
    site_id = under_frs(db, "Known by the CDR", "Example Holding", cdr="1001")
    with db.transaction() as conn:
        add_test_capacity(conn, site_id, 453.6, "t/y", year=2023, basis="production")
    assert run(db, one_plant()) == ImportReport(completed=1, capacities=1)
    [site] = sites(db)
    assert json.loads(site["registry_ids_json"]) == {"cdr": "1001", "frs": FRS, "tri": ONE}
    assert [(c["basis"], c["value"]) for c in capacities(db)] == [("production", 453.6), ("capacity", None)]
    before = content(db)
    assert run(db, one_plant()) == ImportReport(unchanged=1)
    assert content(db) == before


def test_tri_takes_the_site_of_its_company_among_several(tmp_path: Path) -> None:
    db = base(tmp_path)
    under_frs(db, "First", "Unrelated Partners")
    mine = under_frs(db, "Second", "Example Holding")
    under_frs(db, "Third", "Example Holding")
    assert run(db, one_plant()) == ImportReport(completed=1, capacities=1)
    assert numbers(db) == [None, ONE, None] and capacities(db)[0]["site_id"] == mine
    strangers = base(tmp_path / "strangers")
    under_frs(strangers, "First", "Unrelated Partners")
    under_frs(strangers, "Second", "Another Stranger")
    assert run(strangers, one_plant()).created == 1
    assert numbers(strangers) == [None, None, ONE]


def test_tri_facility_number_leaves_other_sites_alone(tmp_path: Path) -> None:
    db = base(tmp_path)
    under_frs(db, "Another plant", "Example Holding", tri=TWO)  # it has a number of its own
    under_frs(db, "Another country", "Example Holding", country="BE")
    assert run(db, one_plant()).created == 1


def test_tri_merged_site_under_the_facility_number_stands_for_the_kept_one(tmp_path: Path) -> None:
    db = base(tmp_path)
    twin = under_frs(db, "Twin", cdr="1001")
    with db.transaction() as conn:
        kept = add_test_site(conn, name="Kept", operator="Example Holding", country="US")
        conn.execute("UPDATE atlas_sites SET merged_into = ? WHERE id = ?", (kept, twin))
    assert run(db, one_plant()) == ImportReport(completed=1, capacities=1)
    assert numbers(db) == [None, ONE] and capacities(db)[0]["site_id"] == kept


def test_tri_facility_number_alone_never_gives_a_plant_to_another_company(tmp_path: Path) -> None:
    db = base(tmp_path)
    theirs = under_frs(db, "Sample Works", "Sample Industries", cdr="1001")
    with db.transaction() as conn:
        add_test_capacity(conn, theirs, 453.6, "t/y", year=2023, basis="production")
    before = sites(db)[0]
    assert run(db, one_plant()) == ImportReport(created=1, capacities=1)
    assert sites(db)[0] == before and numbers(db) == [None, ONE]
    mine = sites(db)[1]["id"]
    assert [c["site_id"] for c in capacities(db)] == [theirs, mine]
    with db.transaction() as conn:
        assert checks.run_checks(conn, None, NOW).duplicates == ((theirs, mine, "registry_id"),)
    other = record(TWO, standardized_parent_company="SAMPLE INDUSTRIES", facility_name="SAMPLE WORKS")
    run(db, Epa({(METHANOL, YEAR): [form(), form(TWO)]}, [record(), other]), now=LATER)
    assert numbers(db) == [TWO, ONE] and len(sites(db)) == 2
    with db.transaction() as conn:
        assert checks.run_checks(conn, None, NOW).duplicates == ()
