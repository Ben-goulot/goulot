"""Research reports of the map: checked, structured by Batch (recorded answers), imported with their sources."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from goulot.atlas import research, research_import, store, structuring
from goulot.atlas.products import AtlasProduct, load_products
from goulot.cli import atlas as atlas_cli
from goulot.cli import atlas_next
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.geo import cities
from goulot.llm.batch import ReplayBatchBackend
from goulot.llm.client import AtlasKeyMissing
from goulot.settings import Settings
from tests.atlas_helpers import FIXTURE, NOW, add_test_capacity, add_test_site

FIXTURES = Path(__file__).parent / "fixtures"
REPORT_NAME = "methanol-china-2026-12-20.md"
REPORT = (FIXTURES / "atlas" / "reports" / REPORT_NAME).read_text(encoding="utf-8")
TODAY = date(2026, 12, 23)
TABLE = "\n\n| réf | adresse | éditeur | lu le |\n|---|---|---|---|\n"
GOOD_ROW = "| src1 | https://www.sse.com.cn/a | Bourse | 2026-12-20 |"


# --- helpers ----------------------------------------------------------------------------------------------
def prepare(settings: Settings, products: Path = FIXTURE) -> Database:
    """A private folder with its product list, and a map base that knows the products."""
    for name in ("rapports", "consignes"):
        (settings.atlas_dir / name).mkdir(parents=True, exist_ok=True)
    shutil.copy(products, settings.atlas_dir / "produits.yaml")
    db = store.open_db(settings, create=True)
    with db.transaction() as conn:
        store.sync_products(conn, load_products(products), NOW)
    return db


def put_report(settings: Settings, text: str = REPORT, name: str = REPORT_NAME) -> str:
    """Writes a report; returns the custom id of its Batch request."""
    (settings.atlas_dir / "rapports" / name).write_text(text, encoding="utf-8")
    return structuring.custom_id(hashlib.sha256(text.encode("utf-8")).hexdigest())


def run_next(settings: Settings, monkeypatch: pytest.MonkeyPatch, backend: ReplayBatchBackend | None,
             answer: str = "o", count: int | None = None) -> list[str]:
    """`goulot atlas next` with a fake Batch API; returns the questions asked."""
    asked: list[str] = []

    def reply(question: str) -> str:
        asked.append(question)
        return answer

    def batch_backend(_: Settings) -> ReplayBatchBackend:
        if backend is None:
            raise AtlasKeyMissing
        return backend

    monkeypatch.setattr(atlas_next, "_batch_backend", batch_backend)
    monkeypatch.setattr("builtins.input", reply)
    args = cli.build_parser().parse_args(["atlas", "next", *([] if count is None else ["--count", str(count)])])
    atlas_cli.cmd_atlas(settings, args)
    return asked


def recorded() -> ReplayBatchBackend:
    return ReplayBatchBackend(directory=FIXTURES / "llm" / "atlas")


def cap(value: float | None = 500, unit: str = "kt/y", refs: Sequence[str] = ("src1",), **more: Any) -> dict[str, Any]:
    return {"value": value, "low": None, "high": None, "unit": unit, "form": "", "year": 2025, "basis": "capacity",
            "process": "", "refs": list(refs), **more}


def site(name: str = "Usine d'essai", **more: Any) -> dict[str, Any]:
    return {"known_id": "", "name": name, "kind": "plant", "operator": "Example Chemical", "group": "",
            "legal_names": [], "local_names": [], "country_iso2": "CN", "city": "", "city_local": "", "province": "",
            "lat": None, "lon": None, "precision": "", "status": "operating", "start_year": None, "end_year": None,
            "registry_ids": [], "refs": ["src1"], "capacities": [cap()], **more}


def output(*sites: dict[str, Any], **more: Any) -> dict[str, Any]:
    empty = {"value": None, "unit": "", "form": "", "year": None, "basis": "", "refs": []}
    return {"sites": list(sites), "world_total": empty, "inputs": [], "substitutes": [], "country_shares": [], **more}


def message(data: dict[str, Any], stop: str = "end_turn") -> dict[str, Any]:
    return {"id": "msg_test", "model": structuring.MODEL, "stop_reason": stop,
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "usage": {"input_tokens": 1000, "output_tokens": 500}}


def sources() -> list[research.ReportSource]:
    return research.read_session_report(REPORT, TODAY)[1]


def import_(db: Database, data: dict[str, Any], product: str = "methanol", zone: str = "china") -> Any:
    with db.transaction() as conn:
        return research_import.import_structured(conn, data, sources(), product, zone, "ab" * 32, NOW)


def rows(db: Database, sql: str, *values: object) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(sql, values)]


def one(db: Database, sql: str, *values: object) -> Any:
    with db.connect() as conn:
        return conn.execute(sql, values).fetchone()[0]


def product(settings: Settings, key: str) -> AtlasProduct:
    return next(p for p in load_products(settings.atlas_dir / "produits.yaml") if p.key == key)


def briefs(settings: Settings) -> list[str]:
    return sorted(p.name for p in (settings.atlas_dir / "consignes").glob("*.md"))


def spend_rows(db: Database) -> int:
    return int(one(db, "SELECT COUNT(*) FROM llm_calls"))


# --- the report -------------------------------------------------------------------------------------------
def test_malformed_report_rejected_before_api(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    fact = "Fait [src1]."

    def bad(body: str = fact, *table: str) -> str:
        return body + TABLE + "\n".join(table or (GOOD_ROW,)) + "\n"

    cases = {
        "orphan": (bad("Fait [src1].\nAutre [src3]."), 2),
        "unused row": (bad(fact, GOOD_ROW, "| src2 | https://example.org/b | B | 2026-12-20 |"), 6),
        "duplicate": (bad(fact, GOOD_ROW, "| [src1] | https://example.org/b | B | 2026-12-20 |"), 6),
        "http": (bad(fact, "| src1 | http://example.org/a | A | 2026-12-20 |"), 5),
        "ip": (bad(fact, "| src1 | https://192.0.2.7/a | A | 2026-12-20 |"), 5),
        "private host": (bad(fact, "| src1 | https://intranet.local/a | A | 2026-12-20 |"), 5),
        "excluded": (bad(fact, "| src1 | https://www.icis.com/a | ICIS | 2026-12-20 |"), 5),
        "date": (bad(fact, "| src1 | https://example.org/a | A | 20/12/2026 |"), 5),
        "future": (bad(fact, "| src1 | https://example.org/a | A | 2027-01-01 |"), 5),
        "empty": (bad(""), 1),
        "no table": ("Fait [src1].\n", 1),
        "too long": (bad("a" * 60_001 + " [src1]"), 1),
    }
    for label, (text, line) in cases.items():
        with pytest.raises(research.ReportError) as refused:
            research.read_session_report(text, TODAY)
        assert (refused.value.line, bool(refused.value.message)) == (line, True), label
    db = prepare(settings)
    for i, label in enumerate(("orphan", "http", "ip", "excluded", "empty")):
        put_report(settings, cases[label][0], f"methanol-china-2026-12-{10 + i}.md")
    backend = ReplayBatchBackend()
    assert run_next(settings, monkeypatch, backend) == [] and backend.batches == {}
    out = capsys.readouterr().out
    assert "methanol-china-2026-12-10.md, ligne 2 :" in out
    assert rows(db, "SELECT DISTINCT state FROM atlas_reports") == [{"state": "refused"}]


def test_report_read_with_its_sources() -> None:
    text, found = research.read_session_report(REPORT, TODAY)
    assert "Ningbo" in text and "| src1 |" not in text and "https://" not in text
    assert [(s.ref, s.publisher, s.read_on) for s in found] == [
        ("src1", "Bourse de Shanghai", date(2026, 12, 20)), ("src2", "Example News", date(2026, 12, 20))]


# --- the import -------------------------------------------------------------------------------------------
def test_structured_value_without_known_ref_refused(settings: Settings) -> None:
    db = prepare(settings)
    report = import_(db, output(
        site("Sans renvoi", refs=[]), site("Renvoi inconnu", refs=["src9"]),
        site("Gardé", capacities=[cap(100, refs=[]), cap(200, refs=["src9"]), cap(300, "mtpa"), cap(400)]),
        world_total={"value": 1, "unit": "Mt/y", "form": "", "year": 2025, "basis": "capacity", "refs": []}))
    assert (report.created, report.rejected, report.capacities) == (1, 6, 1)
    assert len(report.errors) == 6 and all("Méthanol" in e for e in report.errors)
    assert rows(db, "SELECT value FROM atlas_capacities") == [{"value": 400}]
    assert one(db, "SELECT COUNT(*) FROM atlas_world_totals") == 0


def test_a_forecast_is_no_world_total(settings: Settings) -> None:
    db = prepare(settings)

    def figure(year: int) -> dict[str, Any]:
        return {"value": year - 1900, "unit": "Mt/y", "form": "", "year": year, "basis": "capacity", "refs": ["src1"]}

    report = import_(db, output(world_total=figure(NOW.year + 1)))
    assert report.rejected == 1 and "année à venir" in report.errors[0]
    assert one(db, "SELECT COUNT(*) FROM atlas_world_totals") == 0
    ahead = site("Ahead", capacities=[cap(100, year=NOW.year + 4)])  # a plant's own capacity may be dated ahead
    report = import_(db, output(ahead, world_total=figure(NOW.year)))
    assert (report.rejected, report.capacities) == (0, 1)
    assert one(db, "SELECT year FROM atlas_world_totals") == NOW.year


def test_known_site_receives_capacity_instead_of_duplicate(settings: Settings) -> None:
    db = prepare(settings)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Usine connue", country="CN")
    report = import_(db, output(site("Nom différent", known_id=f"site {site_id}", operator="", city="Ningbo")))
    assert (report.created, report.completed, report.capacities) == (0, 1, 1)
    assert rows(db, "SELECT id, name, city FROM atlas_sites") == [{"id": site_id, "name": "Usine connue",
                                                                  "city": "Ningbo"}]
    assert rows(db, "SELECT site_id, value, unit FROM atlas_capacities") == [
        {"site_id": site_id, "value": 500, "unit": "kt/y"}]
    assert one(db, "SELECT COUNT(*) FROM atlas_site_sources WHERE site_id = ?", site_id) == 2


def test_known_id_outside_the_list_refused(settings: Settings) -> None:
    db = prepare(settings)
    with db.transaction() as conn:
        elsewhere = add_test_site(conn, name="Usine d'ailleurs", country="US")
    report = import_(db, output(site(known_id=str(elsewhere)), site(known_id="999"), site(known_id="douze")))
    assert (report.created, report.completed, report.rejected) == (0, 0, 3)
    assert one(db, "SELECT COUNT(*) FROM atlas_capacities") == 0


def test_contradiction_with_known_site_noted_not_overwritten(settings: Settings) -> None:
    db = prepare(settings)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Usine connue", operator="Example Chemical", country="CN", lat=29.87,
                                lon=121.55)
        add_test_capacity(conn, site_id, 600, "kt/y")
    said = site(known_id=str(site_id), operator="Other Holding", status="closed", lat=30.5, lon=121.55,
                capacities=[cap(800), cap(0.6, "Mt/y"), cap(700, year=2026)])
    report = import_(db, output(said))
    kept = rows(db, "SELECT operator, status, lat, issues_json FROM atlas_sites")[0]
    assert (kept["operator"], kept["status"], kept["lat"]) == ("Example Chemical", "operating", 29.87)
    notes = json.loads(kept["issues_json"])
    assert {n["code"] for n in notes} == {"contradiction"}
    assert [n["detail"].split(" : ")[0] for n in notes] == ["status", "operator", "position"]
    assert all(n["source_id"] and n["batch_id"] for n in notes)
    assert [r["value"] for r in rows(db, "SELECT value FROM atlas_capacities ORDER BY id")] == [600, 700]
    [note] = json.loads(one(db, "SELECT issues_json FROM atlas_capacities ORDER BY id LIMIT 1"))
    assert note["detail"] == "value : 600 kt/y / 800 kt/y" and report.capacities == 1


def test_same_company_written_longer_is_no_contradiction(settings: Settings) -> None:
    db = prepare(settings)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Usine connue", operator="Example Chemical", country="CN")
    import_(db, output(site(known_id=str(site_id), operator="Example Chemical Co., Ltd.")))
    assert one(db, "SELECT issues_json FROM atlas_sites") == "[]"


def test_site_without_coordinates_placed_at_its_city(settings: Settings) -> None:
    db = prepare(settings)
    import_(db, output(site(city="宁波"), site("Publié", city="宁波", lat=30.1, lon=121.0, precision="Exact"),
                       site("Nulle part", city="Ville Inventée", province="Zhejiang"), site("Sans rien")))
    found = rows(db, "SELECT lat, lon, precision FROM atlas_sites ORDER BY id")
    assert (round(found[0]["lat"], 1), round(found[0]["lon"], 1), found[0]["precision"]) == (29.9, 121.5, "city")
    assert found[1] == {"lat": 30.1, "lon": 121.0, "precision": "exact"}
    assert found[2] == {"lat": None, "lon": None, "precision": "region"}
    assert found[3] == {"lat": None, "lon": None, "precision": "country"}


def test_town_name_shared_by_two_distant_towns_places_nothing(settings: Settings) -> None:
    assert cities.unique("Yulin", "CN") is None
    found = cities.unique("榆林", "CN")
    assert found and (round(found["lat"], 2), round(found["lon"], 2)) == (38.29, 109.74)
    db = prepare(settings)
    import_(db, output(site("Latin", city="Yulin"), site("Local", city="Yulin", city_local="榆林")))
    latin, local = rows(db, "SELECT lat, lon, precision FROM atlas_sites ORDER BY id")
    assert (latin["lat"], latin["precision"]) == (None, "country")
    assert (round(local["lat"], 2), round(local["lon"], 2), local["precision"]) == (38.29, 109.74, "city")


def test_american_town_name_never_places_a_site(settings: Settings) -> None:
    assert cities.exact("Freeport", "US") and cities.unique("Freeport", "US") is None
    assert cities.unique("Sarnia", "CA") is None
    db = prepare(settings)
    import_(db, output(site(country_iso2="US", city="Freeport", province="TX")), zone="americas")
    assert rows(db, "SELECT lat, precision FROM atlas_sites") == [{"lat": None, "precision": "region"}]


def test_site_without_capacity_still_makes_the_product(settings: Settings) -> None:
    db = prepare(settings)
    report = import_(db, output(site("Sans capacité", capacities=[]), site("Projet", status="project", capacities=[]),
                                site("Extension", capacities=[cap(basis="planned")])))
    assert report.capacities == 4
    found = rows(db, "SELECT s.name, c.value, c.basis, c.product_key FROM atlas_capacities c "
                     "JOIN atlas_sites s ON s.id = c.site_id ORDER BY c.id")
    assert [(r["name"], r["value"], r["basis"]) for r in found] == [
        ("Sans capacité", None, "capacity"), ("Projet", None, "planned"), ("Extension", 500, "planned"),
        ("Extension", None, "capacity")]


def test_confidence_comes_from_the_sites_own_sources(settings: Settings) -> None:
    db = prepare(settings)
    # not « Example …»: the press address of the report, example.org, would then be the company's own
    import_(db, output(site("Officielle", operator="Lantern Works"),
                       site("Presse", operator="Lantern Works", refs=["src2"])))
    assert [r["confidence"] for r in rows(db, "SELECT confidence FROM atlas_sites ORDER BY id")] == ["high", "low"]


def test_first_report_fills_inputs_substitutes_and_country_shares(settings: Settings) -> None:
    db = prepare(settings)
    sheet = output(
        inputs=[{"key": "ammonia", "name": "ammoniac", "process": "essai", "yield_t_per_t": 0.4, "refs": ["src1"]},
                {"key": "invented", "name": "charbon", "process": "", "yield_t_per_t": None, "refs": ["[src2]"]}],
        substitutes=[{"name": "éthanol", "refs": ["src1"]}, {"name": "sans source", "refs": []}],
        country_shares=[{"country_iso2": "CN", "share_pct": 60, "year": 2025, "refs": ["src1"]},
                        {"country_iso2": "US", "share_pct": 10, "year": 2025, "refs": ["src1"]},
                        {"country_iso2": "SA", "share_pct": 70, "year": 2024, "refs": ["src1"]},
                        {"country_iso2": "IR", "share_pct": 40, "year": 2024, "refs": ["src1"]}])
    report = import_(db, sheet)
    assert report.rejected == 3  # one substitute, and the two shares of a year above 105 %
    assert rows(db, "SELECT input_key, input_name, yield_t_per_t FROM atlas_inputs ORDER BY input_name") == [
        {"input_key": "ammonia", "input_name": "ammoniac", "yield_t_per_t": 0.4},
        {"input_key": "", "input_name": "charbon", "yield_t_per_t": None}]
    assert rows(db, "SELECT name FROM atlas_substitutes") == [{"name": "éthanol"}]
    assert [r["country_iso2"] for r in rows(db, "SELECT country_iso2 FROM atlas_country_shares")] == ["CN", "US"]
    again = import_(db, sheet)
    assert one(db, "SELECT COUNT(*) FROM atlas_inputs") == 2
    assert any("fiche" in e and "8 lignes ignorées" in e for e in again.errors)


def test_two_neighbours_of_one_company_are_both_left_unconfirmed(settings: Settings) -> None:
    db = prepare(settings)
    with db.transaction() as conn:
        source = store.add_source(conn, "https://data-donnees.az.ec.gc.ca/x", "INRP", "2026-12-23")
        conn.execute("INSERT INTO atlas_installations VALUES ('npri', '1', 'Example Chemical Plant', "
                     "'Example Chemical', 'CA', 'Sarnia', 'ON', 42.97, -82.4, '3251', 'x', 2025, ?)", (source,))
    near = {"country_iso2": "CA", "city": "Sarnia", "operator": "Example Chemical"}
    import_(db, output(site("Unité A", **near), site("Unité B", **near)), zone="americas")
    assert rows(db, "SELECT precision FROM atlas_sites") == [{"precision": "country"}] * 2
    with db.transaction() as conn:  # another company's installation now: one site can take it
        conn.execute("UPDATE atlas_installations SET operator = 'Lone Maker', name = 'Lone Maker Plant'")
    import_(db, output(site("Unique", country_iso2="CA", city="Sarnia", operator="Lone Maker")), zone="americas")
    assert rows(db, "SELECT precision, lat FROM atlas_sites WHERE name = 'Unique'") == [
        {"precision": "exact", "lat": 42.97}]


# --- what to ask ------------------------------------------------------------------------------------------
def test_next_zones_follow_published_shares(settings: Settings) -> None:
    db = prepare(settings)
    shares = [{"country_iso2": c, "share_pct": s, "year": 2025, "refs": ["src1"]}
              for c, s in (("CN", 62), ("US", 14), ("SA", 9), ("FR", 2))]
    import_(db, output(country_shares=shares))
    with db.connect() as conn:
        assert research.next_zones(conn, product(settings, "methanol")) == ["china", "americas", "middle_east"]
    with db.transaction() as conn:
        conn.execute("INSERT INTO atlas_reports VALUES (?, 'methanol-china-2026-12-01.md', 'methanol', 'china', "
                     "'imported', NULL, '', '{}', '2026-12-01')", ("cd" * 32,))
        assert research.next_zones(conn, product(settings, "methanol")) == ["americas", "middle_east"]


def test_product_covered_by_gem_gets_one_brief(settings: Settings) -> None:
    db = prepare(settings)
    shares = [{"country_iso2": "US", "share_pct": 40, "year": 2025, "refs": ["src1"]}]
    import_(db, output(country_shares=shares))
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Inventoriée", country="US")
        add_test_capacity(conn, site_id, 100, "kt/y")
        conn.execute("""UPDATE atlas_sites SET registry_ids_json = '{"gem": "G1"}' WHERE id = ?""", (site_id,))
        assert research.next_zones(conn, product(settings, "methanol")) == ["china"]


def test_brief_contains_known_sites_and_today(settings: Settings) -> None:
    db = prepare(settings)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="Usine <connue>", operator="Example Chemical", country="CN", city="Ningbo",
                                product="ammonia")
        add_test_site(conn, name="Usine lointaine", country="US")
    with db.connect() as conn:
        known = research.known_sites(conn, "china")
    assert known == [research.KnownSite(site_id, "Usine <connue>", "Example Chemical", "Ningbo")]
    brief = research.render_brief(product(settings, "methanol"), "china", known, TODAY, first=False)
    assert f"{site_id} | Usine &lt;connue&gt; | Example Chemical | Ningbo" in brief
    assert "2026-12-23" in brief and "lointaine" not in brief


def test_brief_states_the_retained_form(settings: Settings) -> None:
    xylenes = AtlasProduct(key="xylenes", cas="1330-20-7", names={"fr": "xylènes", "en": "xylenes"}, hs=(), unit="t/y",
                           registries={}, series=(), family="base", priority=1, target_pct=70, main_zone="china",
                           share_basis="own", form="paraxylène", form_factors={})
    brief = research.render_brief(xylenes, "china", [], TODAY, first=False)
    assert "paraxylène" in brief


def test_brief_names_its_report_and_the_excluded_sites(settings: Settings) -> None:
    prepare(settings)
    brief = research.render_brief(product(settings, "methanol"), "china", [], TODAY, first=True)
    assert "carte/rapports/methanol-china-2026-12-23.md" in brief
    assert all(domain in brief for domain in store.atlas_config()["excluded_domains"])
    for rule in ("site 42", "inconnu", "toutes lettres", "MTPA", "[srcN]", "| réf | adresse | éditeur | lu le |",
                 "écriture du pays", "commit", "total mondial", "substituts"):
        assert rule in brief, rule
    assert "substituts" not in research.render_brief(product(settings, "methanol"), "china", [], TODAY, first=False)
    assert "{{" not in brief
    example = brief.split("```")[1]  # the example of the brief is itself a report the code accepts
    research.read_session_report(example.strip() + "\n", TODAY)


def test_structure_params_have_no_tools_and_no_urls(settings: Settings) -> None:
    prepare(settings)
    text, found = research.read_session_report(REPORT, TODAY)
    params = structuring.structure_params(
        product(settings, "methanol"), "china", text, structuring.reference_lines(found),
        [research.KnownSite(7, "Voir https://example.org/a", "www.example.org", "Ningbo")], ["methanol", "ammonia"])
    assert "tools" not in params and params["model"] == "claude-sonnet-5-5" and params["max_tokens"] == 32_000
    assert params["thinking"] == {"type": "adaptive"} and params["output_config"]["effort"] == "medium"
    assert params["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    content = json.dumps(params["messages"], ensure_ascii=False) + params["system"][0]["text"]
    assert "http" not in content and "www." not in content
    assert "src2 | Example News | 2026-12-20" in content and "7 | Voir [adresse] | [adresse] | Ningbo" in content


def test_url_in_the_text_never_reaches_the_request(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare(settings)
    put_report(settings, REPORT.replace("Sa capacité n'est", "Voir https://exemple.invalid/page?x=1 et "
                                                            "www.exemple.invalid/b. Sa capacité n'est"))
    backend = ReplayBatchBackend()
    run_next(settings, monkeypatch, backend)
    [[(_, params)]] = backend.batches.values()
    sent = json.dumps(params["messages"], ensure_ascii=False)
    assert "exemple.invalid" not in sent and "http" not in sent and "[adresse]" in sent


# --- atlas next -------------------------------------------------------------------------------------------
def test_next_sends_nothing_without_confirmation(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    put_report(settings)
    backend = recorded()
    [question] = run_next(settings, monkeypatch, backend, answer="")
    assert question == "Lancer ? (o/N) " and backend.batches == {} and spend_rows(db) == 0
    out = capsys.readouterr().out
    assert "environ 0,10 $, 0,20 $ au plus" in out and "Rien n'est envoyé" in out
    assert one(db, "SELECT COUNT(*) FROM llm_batches") == 0 and briefs(settings)


def test_quote_is_ten_cents_a_report() -> None:
    assert structuring.quote(12) == structuring.AtlasQuote(reports=12, usd=1.2, usd_max=2.4)


def test_recorded_structuring_imports_expected_sites(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    cid = put_report(settings)
    backend = recorded()
    run_next(settings, monkeypatch, backend)
    assert [c for c, _ in next(iter(backend.batches.values()))] == [cid]
    assert one(db, "SELECT state FROM atlas_reports") == "submitted" and one(db, "SELECT COUNT(*) FROM atlas_sites") == 0
    assert run_next(settings, monkeypatch, backend) == []
    structured = json.loads((settings.atlas_dir / "structures" / "methanol-china-2026-12-20.json").read_text())
    assert (structured["report"], structured["model"], structured["message_id"]) == (
        REPORT_NAME, "claude-sonnet-5-5", "msg_replay_atlas")
    assert structuring.custom_id(structured["report_sha256"]) == cid
    assert rows(db, "SELECT name, operator, precision FROM atlas_sites ORDER BY id") == [
        {"name": "Usine de méthanol de Ningbo", "operator": "Example Chemical (Ningbo) Co.", "precision": "city"},
        {"name": "Usine de méthanol de Yulin", "operator": "Sample Coal Chemical", "precision": "city"}]
    assert rows(db, "SELECT value, unit, process FROM atlas_capacities ORDER BY id") == [
        {"value": 600, "unit": "kt/y", "process": "charbon"}, {"value": None, "unit": "t/y", "process": ""}]
    assert rows(db, "SELECT value, unit FROM atlas_world_totals") == [{"value": 180, "unit": "Mt/y"}]
    assert rows(db, "SELECT kind, origin, product_key, zone FROM atlas_batches") == [
        {"kind": "research", "origin": "session", "product_key": "methanol", "zone": "china"}]
    assert one(db, "SELECT state FROM atlas_reports") == "imported" and spend_rows(db) == 1
    assert one(db, "SELECT cost_usd FROM llm_calls") > 0


def test_next_rebuilds_the_map_from_structures_without_ai(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    with db.transaction() as conn:
        known = add_test_site(conn, name="Usine connue", country="CN")
    cid = put_report(settings, "Voir aussi l'usine dite connue.\n" + REPORT)
    said = site("Autre nom", known_id=str(known), city="Ningbo")
    backend = ReplayBatchBackend(responses={cid: message(output(site("Nouvelle"), said))})
    run_next(settings, monkeypatch, backend)
    run_next(settings, monkeypatch, backend)
    before = rows(db, "SELECT name, city FROM atlas_sites ORDER BY name")
    for path in settings.atlas_db_path.parent.glob("carte.sqlite*"):
        path.unlink()
    db = prepare(settings)
    with db.transaction() as conn:  # the same plant gets another number in the new base
        add_test_site(conn, name="Usine d'avant", country="FR")
        add_test_site(conn, name="Usine connue", country="CN")
    silent = ReplayBatchBackend()
    assert run_next(settings, monkeypatch, silent) == [] and silent.batches == {} and spend_rows(db) == 0
    assert rows(db, "SELECT name, city FROM atlas_sites WHERE name <> 'Usine d''avant' ORDER BY name") == before
    assert one(db, "SELECT COUNT(*) FROM atlas_capacities") == 2
    assert one(db, "SELECT state FROM atlas_reports") == "imported"
    run_next(settings, monkeypatch, None)  # without the key either
    assert one(db, "SELECT COUNT(*) FROM atlas_capacities") == 2


def test_interrupted_next_neither_pays_nor_imports_twice(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    put_report(settings)
    backend = recorded()
    run_next(settings, monkeypatch, backend)

    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as m:  # cut once the answer is billed, before it is written
        m.setattr(atlas_next, "_store_answer", interrupted)
        with pytest.raises(KeyboardInterrupt):
            run_next(settings, monkeypatch, backend)
    assert spend_rows(db) == 1
    with monkeypatch.context() as m:  # cut once the answer is written, before the import
        m.setattr(research_import, "import_structured", interrupted)
        with pytest.raises(KeyboardInterrupt):
            run_next(settings, monkeypatch, backend)
    assert one(db, "SELECT COUNT(*) FROM atlas_sites") == 0
    for _ in range(2):
        assert run_next(settings, monkeypatch, backend) == []
    assert len(backend.batches) == 1 and spend_rows(db) == 1
    assert one(db, "SELECT COUNT(*) FROM atlas_sites") == 2 and one(db, "SELECT COUNT(*) FROM atlas_capacities") == 2


def test_interrupted_sending_is_asked_again(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    put_report(settings)

    class Cut(ReplayBatchBackend):
        def submit(self, requests: list[tuple[str, dict[str, Any]]]) -> str:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_next(settings, monkeypatch, Cut())
    assert one(db, "SELECT state FROM atlas_reports") == "submitted"
    assert run_next(settings, monkeypatch, recorded(), answer="n") == ["Lancer ? (o/N) "]
    assert "interrompu" in capsys.readouterr().out and one(db, "SELECT state FROM atlas_reports") == "refused"


@pytest.mark.parametrize(("answer", "said"), [
    (None, "n'a pas traité"),
    (message(output(site()), stop="max_tokens"), "coupée"),
    (message(output(site()), stop="refusal"), "refusé"),
    (message({"sites": []}), "format"),
])
def test_failed_answer_leaves_the_report_to_send_again(
        settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        answer: dict[str, Any] | None, said: str) -> None:
    db = prepare(settings)
    cid = put_report(settings)
    backend = ReplayBatchBackend(responses={cid: answer} if answer else {})
    run_next(settings, monkeypatch, backend)
    capsys.readouterr()
    assert run_next(settings, monkeypatch, backend, answer="n") == ["Lancer ? (o/N) "]
    assert said in capsys.readouterr().out
    assert one(db, "SELECT state FROM atlas_reports") == "refused"
    assert not list((settings.atlas_dir / "structures").glob("*.json"))
    assert one(db, "SELECT COUNT(*) FROM atlas_sites") == 0


def test_imported_report_removes_its_brief(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare(settings)
    run_next(settings, monkeypatch, recorded())
    assert "methanol-china.md" in briefs(settings) and "ammonia-europe.md" in briefs(settings)
    named = f"methanol-china-{date.today().isoformat()}.md"  # the brief of today names today's report
    assert f"carte/rapports/{named}" in (settings.atlas_dir / "consignes" / "methanol-china.md").read_text()
    put_report(settings, REPORT, named)
    put_report(settings, "Sans table.\n", "ammonia-europe-2026-12-20.md")
    backend = recorded()
    run_next(settings, monkeypatch, backend)
    run_next(settings, monkeypatch, backend)
    assert "methanol-china.md" not in briefs(settings) and "ammonia-europe.md" in briefs(settings)


def test_twelve_briefs_cover_twelve_products_first(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Path) -> None:
    listed = [{"key": f"p{i:02d}", "cas": None, "names": {"fr": f"produit {i}", "en": f"product {i}"}, "unit": "t/y",
               "family": "base", "priority": 2 if i > 2 else 3, "main_zone": "china"} for i in range(1, 15)]
    listed[3] |= {"share_basis": "refining"}
    path = tmp_path / "liste.yaml"
    path.write_text(yaml.safe_dump({"products": listed}), encoding="utf-8")
    prepare(settings, path)
    run_next(settings, monkeypatch, ReplayBatchBackend())
    wanted = [f"p{i:02d}-china.md" for i in (3, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14)] + ["p01-china.md"]
    assert briefs(settings) == sorted(wanted)  # priority, then the order of the list; refining waits
    run_next(settings, monkeypatch, ReplayBatchBackend(), count=20)
    assert briefs(settings) == sorted([*wanted, "p02-china.md"])  # never a second brief for a product


def test_missing_key_still_writes_the_briefs(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    put_report(settings, "Sans table.\n", "ammonia-europe-2026-12-20.md")
    put_report(settings)
    assert run_next(settings, monkeypatch, None) == []
    out = capsys.readouterr().out
    assert "Clé de la carte absente" in out and "ammonia-europe-2026-12-20.md, ligne" in out
    assert "caustic_soda-americas.md" in briefs(settings) and spend_rows(db) == 0


def test_hand_edited_structure_never_enters(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    put_report(settings)
    (settings.atlas_dir / "structures").mkdir()
    edited = settings.atlas_dir / "structures" / "methanol-china-2026-12-20.json"
    edited.write_text(json.dumps({"report": REPORT_NAME, "report_sha256": "0" * 64, "output": {"sites": []}}))
    assert run_next(settings, monkeypatch, ReplayBatchBackend(), answer="n") == ["Lancer ? (o/N) "]
    assert "hors format" in capsys.readouterr().out and one(db, "SELECT COUNT(*) FROM atlas_sites") == 0


def test_next_needs_the_products_first(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    settings.atlas_dir.mkdir(parents=True)
    with pytest.raises(SystemExit) as stop:
        run_next(settings, monkeypatch, ReplayBatchBackend())
    assert "sync-products" in str(stop.value)


def test_probe_ladder_has_the_map_schema() -> None:
    from goulot.cli.dev import _probe_ladder

    [params] = [p for name, _, p in _probe_ladder() if name == "atlas_sites"]
    assert params["max_tokens"] == 64 and params["output_config"]["format"]["type"] == "json_schema"

