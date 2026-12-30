"""The map's base: sources, batches, sites, the product list and the `atlas` command."""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest
import yaml

from goulot.atlas import store
from goulot.atlas.registries import us_epa
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.backup import list_backups
from goulot.net.allowlist import Allowlist
from goulot.net.client import build_client
from goulot.pipeline.corroborate import domain_reliability
from goulot.settings import Settings
from goulot.updater.state import Layout
from tests.atlas_helpers import (
    FIXTURE,
    NOW,
    add_test_capacity,
    add_test_site,
    atlas_db,
    fixture_products,
)
from tests.test_atlas_us_registries import Epa, form

LABELS = {"de": "Methanol", "ja": "メタノール", "ko": "메탄올", "zh": "甲醇-wikidata", "en": "not the file's name"}


def wikidata(asked: list[str] | None = None, *, status: int = 200) -> httpx2.Client:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "query.wikidata.org"
        if asked is not None:
            asked.append(request.url.params["query"])
        rows = [{"label": {"xml:lang": lang, "value": value}} for lang, value in LABELS.items()]
        return httpx2.Response(status, json={"results": {"bindings": rows}})

    return build_client(Allowlist(set()), transport=httpx2.MockTransport(handler))


@pytest.fixture(autouse=True)
def no_wikidata_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "WIKIDATA_PAUSE_S", 0.0)


@pytest.fixture
def commands(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """The command line on a private folder holding the fictional list, with a simulated Wikidata."""
    settings.atlas_dir.mkdir(parents=True)
    shutil.copy(FIXTURE, settings.atlas_dir / "produits.yaml")
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(atlas_cli, "build_client", lambda allowlist: wikidata())
    return settings


def test_value_without_source_refused(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="A")
        batch = store.batch_for(conn, kind="manual", origin="file", product_key="methanol", zone="europe",
                                report_sha256=None, now=NOW)
        site = store.SiteIn(kind="plant", name="B", country_iso2="FR", precision="country", status="operating",
                            confidence="low")
        with pytest.raises(ValueError, match="source"):
            store.add_site(conn, site, [], batch, NOW)
        capacity = store.CapacityIn(site_id=site_id, product_key="methanol", value=1.0, unit="t/y", basis="capacity",
                                    source_id=None, confidence="low")
        with pytest.raises(ValueError, match="source"):
            store.add_capacity(conn, capacity, batch, NOW)
        line = store.LineIn(kind="oil_pipeline", name="L", status="operating", source_id=None)
        with pytest.raises(ValueError, match="source"):
            store.add_line(conn, line, batch, NOW)
        with pytest.raises(ValueError, match="source"):
            store.add_world_total(conn, "methanol", 2025, 1.0, "Mt/y", "", "capacity", None)
        assert conn.execute("SELECT COUNT(*) FROM atlas_sites").fetchone()[0] == 1


def test_sourced_rows_are_recorded(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        site_id = add_test_site(conn, name="A")
        add_test_capacity(conn, site_id, 100, "kt/y")
        source = store.add_source(conn, "https://www.epa.gov/x", "Other", "2026-12-23")
        assert source == conn.execute("SELECT id FROM atlas_sources").fetchone()[0]  # one row per address and day
        store.add_world_total(conn, "methanol", 2025, 1.0, "Mt/y", "", "capacity", source)
        batch = conn.execute("SELECT batch_id FROM atlas_sites").fetchone()[0]
        store.add_line(conn, store.LineIn(kind="gas_pipeline", name="L", status="operating", source_id=source),
                       batch, NOW)
        row = conn.execute("SELECT * FROM atlas_sites").fetchone()
        assert (row["check_state"], row["issues_json"], row["merged_into"]) == ("pending", "[]", None)
        assert conn.execute("SELECT check_state, issues_json FROM atlas_capacities").fetchone()[:] == ("pending", "[]")
        assert conn.execute("SELECT field FROM atlas_site_sources").fetchone()[0] == ""
        assert conn.execute("SELECT reliability FROM atlas_sources").fetchone()[0] == 0.9


@pytest.mark.parametrize(("column", "value"), [
    ("kind", "shop"), ("precision", "guess"), ("status", "maybe"), ("confidence", "sure"), ("check_state", "good"),
    ("lat", 91), ("lon", -181), ("batch_id", 999),
])
def test_closed_lists_and_bounds_are_enforced_by_the_base(tmp_path: Path, column: str, value: object) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        add_test_site(conn, name="A")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"UPDATE atlas_sites SET {column} = ?", (value,))  # noqa: S608


def test_batch_opens_a_new_lot_after_30_sites(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        for n in range(31):
            add_test_site(conn, name=f"Site {n}")
        sizes = [r[0] for r in conn.execute("SELECT COUNT(*) FROM atlas_sites GROUP BY batch_id ORDER BY batch_id")]
    assert sizes == [30, 1]


def test_completed_sites_fill_a_lot_too(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        sites = [add_test_site(conn, name=f"Site {n}") for n in range(30)]
        for site_id in sites:
            add_test_capacity(conn, site_id, 1, "t/y", product="ammonia")
        add_test_capacity(conn, sites[0], 1, "t/y", product="ammonia", year=2024)  # the full lot takes nothing more
        sizes = [r[0] for r in conn.execute(
            "SELECT COUNT(*) FROM atlas_capacities GROUP BY batch_id ORDER BY batch_id")]
    assert sizes == [30, 1]


def test_reviewed_batch_receives_nothing_more(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        add_test_site(conn, name="A")
        for state in ("reviewed", "rereview"):
            conn.execute("UPDATE atlas_batches SET review_state = ?", (state,))
            add_test_site(conn, name=state)
        assert conn.execute("SELECT COUNT(*) FROM atlas_batches").fetchone()[0] == 3


def test_excluded_or_plain_http_source_refused(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        for url in ("https://www.icis.com/x", "https://ICIS.com./x", "http://www.epa.gov/x", "ftp://epa.gov/x",
                    "https:///x", "https://www.jodidata.org/x", "https://eogdata.mines.edu/products/vnf/",
                    "https://comtradeapi.un.org/data/v1/get/C/A/HS"):
            with pytest.raises(ValueError):
                store.add_source(conn, url, "Test", "2026-12-23")
        assert conn.execute("SELECT COUNT(*) FROM atlas_sources").fetchone()[0] == 0


def test_source_read_again_keeps_both_dates(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        first = store.add_source(conn, "https://www.epa.gov/x", "EPA", "2026-01-05")
        later = store.add_source(conn, "https://www.epa.gov/x", "EPA", "2026-12-23")
        assert first != later
        assert first == store.add_source(conn, "https://www.epa.gov/x", "EPA", "2026-01-05")
        dates = [r[0] for r in conn.execute("SELECT read_on FROM atlas_sources ORDER BY id")]
    assert dates == ["2026-01-05", "2026-12-23"]


@pytest.mark.parametrize("statement", [
    "INSERT INTO atlas_world_totals VALUES ('methanol', 2025, 1, 'Mt/y', '', 'planned', 1, 'now')",
    "UPDATE atlas_batches SET zone = 'mars'",
])
def test_world_total_basis_and_batch_zone_are_closed_lists(tmp_path: Path, statement: str) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        add_test_site(conn, name="A")
        conn.execute("UPDATE atlas_batches SET zone = NULL")  # a batch of no single zone
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute(statement)


def test_sync_names_products_gone_from_the_list(commands: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["atlas", "sync-products"])
    assert "Plus dans la liste" not in capsys.readouterr().out
    db = store.open_db(commands)
    with db.transaction() as conn:
        result = store.sync_products(conn, fixture_products()[:2], NOW)
        assert result == store.SyncResult(0, 0, 2, ("caustic_soda", "crude_oil"))
        assert conn.execute("SELECT COUNT(*) FROM atlas_products").fetchone()[0] == 4  # nothing is deleted
    path = commands.atlas_dir / "produits.yaml"
    listed = yaml.safe_load(path.read_text(encoding="utf-8"))
    listed["products"] = listed["products"][:2]
    path.write_text(yaml.safe_dump(listed, allow_unicode=True), encoding="utf-8")
    cli.main(["atlas", "sync-products"])
    assert "Plus dans la liste, gardés dans la carte : caustic_soda, crude_oil." in capsys.readouterr().out


def test_map_reliabilities_do_not_change_the_watch() -> None:
    assert store.source_reliability("https://www.hkexnews.hk/x") == 0.9
    assert store.source_reliability("https://globalenergymonitor.org/x") == 0.7
    assert domain_reliability("hkexnews.hk") == 0.3


def test_sync_products_is_idempotent(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    products = fixture_products()
    with db.transaction() as conn:
        assert store.sync_products(conn, products, NOW) == store.SyncResult(len(products), 0, 0)
        assert store.sync_products(conn, products, NOW) == store.SyncResult(0, 0, len(products))
        conn.execute("UPDATE atlas_series SET last_status = 'ok' WHERE source = 'czce'")
        methanol = replace(products[0], priority=1, series=products[0].series[:1])
        others = ("ammonia", "caustic_soda", "crude_oil")
        assert store.sync_products(conn, [methanol], NOW) == store.SyncResult(0, 1, 0, others)
        rows = conn.execute("SELECT source, last_status FROM atlas_series WHERE product_key = 'methanol'").fetchall()
        assert [tuple(r) for r in rows] == [("czce", "ok")]  # the removed series goes, the checked one is kept
        assert conn.execute("SELECT COUNT(*) FROM atlas_products").fetchone()[0] == len(products)


def test_sync_refuses_a_cas_number_held_by_another_key(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    methanol = fixture_products()[0]
    with db.transaction() as conn:
        store.sync_products(conn, [methanol], NOW)
        with pytest.raises(ValueError, match="67-56-1 est déjà celui de « methanol »"):
            store.sync_products(conn, [replace(methanol, key="methyl_alcohol")], NOW)


def test_wikidata_fills_only_missing_names() -> None:
    asked: list[str] = []
    names = {"fr": "méthanol", "en": "methanol"}
    assert store.complete_names(wikidata(asked), "67-56-1", names) == {
        **names, "de": "Methanol", "ja": "メタノール", "ko": "메탄올", "zh": "甲醇-wikidata"}
    assert '"de"' in asked[0] and '"ko"' in asked[0] and '"en"' not in asked[0]
    complete = dict.fromkeys(("fr", "en", "de", "zh", "ja", "ko"), "x")
    assert store.complete_names(wikidata(asked), "67-56-1", complete) == complete and len(asked) == 1
    assert store.complete_names(wikidata(status=500), "67-56-1", names) is None


def test_sync_keeps_names_filled_by_wikidata(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    products = fixture_products()
    asked: list[str] = []
    with db.transaction() as conn:
        store.sync_products(conn, products, NOW)
    assert store.fill_names(db, wikidata(asked)) == []
    assert len(asked) == 3  # crude oil has no CAS number
    with db.transaction() as conn:
        assert store.sync_products(conn, products, NOW) == store.SyncResult(0, 0, len(products))
        names = json.loads(conn.execute("SELECT names_json FROM atlas_products WHERE key = 'methanol'").fetchone()[0])
    assert names == {"fr": "méthanol", "en": "methanol", "zh": "甲醇", "de": "Methanol", "ja": "メタノール",
                     "ko": "메탄올"}


def test_products_table_has_no_origin_column(tmp_path: Path) -> None:
    with atlas_db(tmp_path).connect() as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(atlas_products)")}
    assert columns == {"key", "cas", "names_json", "hs_json", "family", "priority", "target_pct", "unit", "form",
                       "form_factors_json", "main_zone", "share_basis", "registries_json", "recorded_at"}


def test_atlas_command_sync_status_export(commands: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["atlas", "sync-products"])
    assert "Produits : 4 ajoutés, 0 modifié, 0 inchangé" in capsys.readouterr().out
    cli.main(["atlas", "sync-products"])
    assert "Produits : 0 ajouté, 0 modifié, 4 inchangés" in capsys.readouterr().out
    cli.main(["atlas", "status"])
    out = capsys.readouterr().out
    assert "Produits : 4" in out and "Sources : 0" in out
    assert "Méthanol : part inconnue, pas de total mondial utilisable (objectif 70 %)" in out
    assert "3 autres produits : 0 avec une part connue." in out
    cli.main(["atlas", "export"])
    assert (commands.atlas_dir / "export" / "carte.json").is_file()


def test_sync_products_says_when_wikidata_does_not_answer(commands: Settings, monkeypatch: pytest.MonkeyPatch,
                                                          capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(atlas_cli, "build_client", lambda allowlist: wikidata(status=503))
    cli.main(["atlas", "sync-products"])
    out = capsys.readouterr().out
    assert "4 ajoutés" in out and "Wikidata n'a pas répondu" in out and "ammonia" in out


def test_missing_folder_stops_before_the_base(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    with pytest.raises(SystemExit, match="Dossier de la carte introuvable"):
        cli.main(["atlas", "sync-products"])
    assert not settings.atlas_db_path.exists()


def test_atlas_command_backs_up_before_migrating(commands: Settings, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    cli.main(["atlas", "sync-products"])
    assert list_backups(commands.backup_dir, "migration-carte") == []
    migrations = tmp_path / "migrations"
    shutil.copytree(store.MIGRATIONS_DIR, migrations)
    (migrations / "9999_test.sql").write_text("CREATE TABLE atlas_test (id INTEGER);\n", encoding="utf-8")
    monkeypatch.setattr(store, "MIGRATIONS_DIR", migrations)
    cli.main(["atlas", "status"])
    cli.main(["atlas", "status"])
    [copy] = list_backups(commands.backup_dir, "migration-carte")
    with sqlite3.connect(copy) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert "atlas_products" in tables and "atlas_test" not in tables  # taken before the migration


def test_only_sync_products_creates_the_map_base(commands: Settings) -> None:
    for command in ("status", "export"):
        with pytest.raises(SystemExit, match="Pas encore de carte sur ce Mac"):
            cli.main(["atlas", command])
    assert not commands.atlas_db_path.exists()
    assert not (commands.atlas_dir / "export").exists()


def test_map_commands_never_open_the_app_base(commands: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    epa = Epa({("0000001", year): [form()] for year in range(2024, 2100)})  # the command reads today's date

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "data.epa.gov":
            return epa(request)
        return httpx2.Response(200, json={"results": {"bindings": []}})

    monkeypatch.setattr(us_epa, "PAUSE_S", 0.0)
    monkeypatch.setattr(atlas_cli, "build_client",
                        lambda allowlist: build_client(Allowlist(set()), transport=httpx2.MockTransport(handler)))

    def run_all() -> None:
        for command in ("sync-products", "status", "export", "check-series", "registries --country us"):
            cli.main(["atlas", *command.split()])

    run_all()
    assert epa.paths("tri_facility_id")  # the registry's import went all the way
    assert not commands.db_path.exists()
    commands.db_path.write_bytes(b"not a database: opening it would fail")
    run_all()
    assert commands.db_path.read_bytes() == b"not a database: opening it would fail"


def test_workcopy_runs_map_commands_once_installed(commands: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    layout = Layout(commands.home)
    layout.releases.mkdir(parents=True)
    (layout.releases / "0.5.0").mkdir()
    layout.point_current("0.5.0")
    cli.main(["atlas", "sync-products"])
    assert "4 ajoutés" in capsys.readouterr().out
    with pytest.raises(SystemExit, match=r"Goulot est installé.*« \./bin/goulot atlas »"):
        cli.main(["doctor"])


def test_status_leaves_merged_sites_out(commands: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["atlas", "sync-products"])
    db = store.open_db(commands)
    with db.transaction() as conn:
        kept, twin, other = (add_test_site(conn, name=name) for name in ("A", "A bis", "B"))
        conn.execute("UPDATE atlas_sites SET check_state = 'ok' WHERE id IN (?, ?)", (kept, twin))
        conn.execute("UPDATE atlas_sites SET merged_into = ? WHERE id = ?", (kept, twin))
    capsys.readouterr()
    cli.main(["atlas", "status"])
    assert "Sites : 1 à contrôler, 1 validé, 0 en échec" in capsys.readouterr().out
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET check_state = 'ok' WHERE id = ?", (other,))
    cli.main(["atlas", "status"])
    assert "Sites : 0 à contrôler, 2 validés, 0 en échec" in capsys.readouterr().out
