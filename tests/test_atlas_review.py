"""The weekly review of the map: which sites are drawn, what an answer changes, and nothing at all on a Mac without a
map. Everything here is fictional or generic."""

from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection

import pytest

from goulot.atlas import export as atlas_export
from goulot.atlas import store
from goulot.atlas.plants import confirmed_sites
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.settings import Settings
from tests.atlas_helpers import NOW, READ_ON, add_test_capacity, add_test_site, atlas_db, ensure_product

TRI = str(store.map_source("epa_tri")["publisher"])


def declared(conn: Connection, name: str, *, publisher: str = TRI, value: float | None = None,
             low: float | None = None, url: str = "") -> int:
    """A site one registry declares, with its row « makes this product »."""
    ensure_product(conn, "methanol")
    source = store.add_source(conn, url or f"https://data.epa.gov/{name}", publisher, READ_ON)
    batch = store.batch_for(conn, kind="registry", origin="registry", product_key="methanol", zone="europe",
                            report_sha256=None, now=NOW)
    site = store.add_site(conn, store.SiteIn(kind="plant", name=name, country_iso2="US", precision="country",
                                             status="operating", confidence="medium"), [source], batch, NOW)
    store.add_capacity(conn, store.CapacityIn(site_id=site, product_key="methanol", value=value, value_low=low,
                                              unit="t/y", basis="capacity", source_id=source, confidence="medium"),
                       batch, NOW)
    return site


def checked(db: Database) -> None:
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET check_state = 'ok'")
        conn.execute("UPDATE atlas_capacities SET check_state = 'ok'")


# --- confirmed sites ----------------------------------------------------------------------------------------
def test_site_of_the_tri_alone_without_volume_is_not_confirmed(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        alone = declared(conn, "alone")
        conn.execute("INSERT INTO atlas_site_sources (site_id, source_id, recorded_at) VALUES (?, ?, 'x')",
                     (alone, store.add_source(conn, "https://data.epa.gov/again", TRI, READ_ON)))
        assert confirmed_sites(conn) == set()


def test_a_figure_with_a_value_confirms_a_site(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        exact, at_least = declared(conn, "exact", value=5), declared(conn, "atleast", low=5)
        assert confirmed_sites(conn) == {exact, at_least}


def test_a_source_other_than_the_tri_confirms_a_site(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        by_site, by_figure = declared(conn, "site"), declared(conn, "figure")
        declared(conn, "not")
        other = store.add_source(conn, "https://www.iea.org/x", "IEA", READ_ON)
        conn.execute("INSERT INTO atlas_site_sources (site_id, source_id, recorded_at) VALUES (?, ?, 'x')",
                     (by_site, other))
        conn.execute("UPDATE atlas_capacities SET source_id = ? WHERE site_id = ?", (other, by_figure))
        assert confirmed_sites(conn) == {by_site, by_figure}


def test_status_counts_the_sites_to_confirm(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    db = store.open_db(settings, create=True)
    args = cli.build_parser().parse_args(["atlas", "status"])
    with db.transaction() as conn:
        add_test_site(conn, name="Usine")
    atlas_cli.cmd_atlas(settings, args)
    assert "à confirmer" not in capsys.readouterr().out
    with db.transaction() as conn:
        declared(conn, "one")
    atlas_cli.cmd_atlas(settings, args)
    assert ("0 en échec, dont 1 à confirmer (déclaré par une seule source, sans volume)\n"
            in capsys.readouterr().out)
    with db.transaction() as conn:
        declared(conn, "two")
    atlas_cli.cmd_atlas(settings, args)
    assert "dont 2 à confirmer (déclarés par une seule source, sans volume)\n" in capsys.readouterr().out


def test_export_says_which_sites_are_confirmed(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        site = add_test_site(conn, name="Usine")
        add_test_capacity(conn, site, 10, "kt/y")
        alone = declared(conn, "alone")
    checked(db)
    with db.connect() as conn:
        atlas_export.export(conn, tmp_path / "out", NOW)
    said = {s["id"]: s["confirmed"] for s in atlas_export.load_export(tmp_path / "out")["sites"]}
    assert said == {site: True, alone: False}
