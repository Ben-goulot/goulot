"""The weekly review of the map: which sites are drawn, what an answer changes, and nothing at all on a Mac without a
map. Everything here is fictional or generic."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from typing import Any

import pytest
from fastapi.testclient import TestClient

import goulot.atlas
from goulot import server
from goulot.alerts import weekly_health
from goulot.api.context import AppContext
from goulot.atlas import checks, review, spend, store
from goulot.atlas import export as atlas_export
from goulot.atlas.plants import confirmed_sites
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.backup import backup, list_backups
from goulot.db.connection import Database
from goulot.llm.budget import watch_mode
from goulot.pipeline import cycle
from goulot.security.clock import ManualClock
from goulot.settings import Settings
from tests.atlas_helpers import (
    NOW,
    READ_ON,
    add_test_capacity,
    add_test_site,
    atlas_db,
    ensure_product,
    fixture_products,
)
from tests.conftest import login, unsafe_headers

TRI = str(store.map_source("epa_tri")["publisher"])
AT = datetime(2026, 12, 21, 10, tzinfo=UTC)  # a Monday, 11:00 in Paris: the weekly point is due
WEEK = "2026-W52"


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


# --- the draw -----------------------------------------------------------------------------------------------
def sites(db: Database, n: int, **more: Any) -> list[int]:
    """`n` checked sites with one capacity each."""
    with db.transaction() as conn:
        found = [add_test_site(conn, name=f"Usine {i}", **more) for i in range(n)]
        for site in found:
            add_test_capacity(conn, site, 10, "kt/y", product=more.get("product", "methanol"))
    checked(db)
    return found


def draw(db: Database, week: str = WEEK, size: int = 10) -> list[int]:
    with db.transaction() as conn:
        return review.draw_week(conn, week, size)


def card(db: Database, site_id: int, week: str = WEEK) -> int:
    with db.connect() as conn:
        row = conn.execute("SELECT id FROM atlas_reviews WHERE week = ? AND site_id = ?", (week, site_id)).fetchone()
    return int(row[0])


def answer(db: Database, review_id: int, verdict: Any, capacity_id: int | None = None, note: str = "",
           hours: float = 0) -> None:
    with db.transaction() as conn:
        review.answer(conn, review_id, verdict, capacity_id, note, AT + timedelta(hours=hours))


def value(db: Database, sql: str, *params: object) -> Any:
    with db.connect() as conn:
        return conn.execute(sql, params).fetchone()[0]


def state(db: Database, site_id: int) -> str:
    return str(value(db, "SELECT b.review_state FROM atlas_sites s JOIN atlas_batches b ON b.id = s.batch_id "
                         "WHERE s.id = ?", site_id))


def capacity_of(db: Database, site_id: int, product: str = "methanol") -> int:
    return int(value(db, "SELECT id FROM atlas_capacities WHERE site_id = ? AND product_key = ?", site_id, product))


def test_draw_is_reproducible_for_a_week(tmp_path: Path) -> None:
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    one, two = atlas_db(tmp_path / "a"), atlas_db(tmp_path / "b")
    sites(one, 30), sites(two, 30)
    first = draw(one)
    assert len(first) == 10 == len(set(first)) and draw(two) == first
    assert draw(two, "2026-W53") != first
    sites(one, 5)  # added since: the week's list does not change
    assert draw(one) == first
    assert value(one, "SELECT COUNT(*) FROM atlas_reviews") == 10


def test_iso_week_53_of_2026() -> None:
    assert review.iso_week(date(2026, 12, 31)) == "2026-W53" and review.iso_week(date(2027, 1, 4)) == "2027-W01"


def test_week_is_that_of_the_local_date() -> None:
    clock = ManualClock(datetime(2027, 1, 3, 23, 30).astimezone().timestamp())  # Sunday evening, on this Mac
    assert review.current_week(clock) == "2026-W53"
    clock.advance(3600)
    assert review.current_week(clock) == "2027-W01"


def test_draw_takes_checked_confirmed_sites_only(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    good, pending, failed, merged = sites(db, 4)
    with db.transaction() as conn:
        declared(conn, "alone")
        conn.execute("UPDATE atlas_sites SET check_state = 'ok'")
        conn.execute("UPDATE atlas_sites SET check_state = 'pending' WHERE id = ?", (pending,))
        conn.execute("UPDATE atlas_sites SET check_state = 'failed' WHERE id = ?", (failed,))
        conn.execute("UPDATE atlas_sites SET merged_into = ? WHERE id = ?", (good, merged))
    assert draw(db) == [good]


def test_fewer_sites_than_the_size(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    assert draw(db) == []
    found = sites(db, 3)
    assert sorted(draw(db)) == found  # an empty draw wrote nothing: the week is still to draw


def test_two_draws_at_once_give_one(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    sites(db, 30)
    found: list[list[int]] = []
    threads = [threading.Thread(target=lambda: found.append(draw(db))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(found) == 4 and all(one == found[0] for one in found)
    assert value(db, "SELECT COUNT(*) FROM atlas_reviews") == 10


def test_never_reviewed_read_sites_come_before_registry_ones(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        silent = [declared(conn, f"silent{i}", publisher="Another registry") for i in range(3)]
        with_volume = [declared(conn, f"volume{i}", value=5) for i in range(3)]
        read = []
        for kind in ("research", "energy", "manual"):
            site = add_test_site(conn, name=kind)
            batch = store.batch_for(conn, kind=kind, origin="file", product_key="methanol", zone="europe",
                                    report_sha256=None, now=NOW)
            conn.execute("UPDATE atlas_sites SET batch_id = ? WHERE id = ?", (batch, site))
            read.append(site)
    checked(db)
    found = draw(db)
    assert set(found[:3]) == set(read) and set(found[3:6]) == set(with_volume) and set(found[6:]) == set(silent)


def test_reviewed_sites_come_last_the_oldest_first(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    found = sites(db, 3)
    first = draw(db, "2026-W50", 1)[0]
    answer(db, card(db, first, "2026-W50"), "ok", hours=-300)
    second = draw(db, "2026-W51", 1)[0]
    answer(db, card(db, second, "2026-W51"), "ok", hours=-100)
    assert second != first
    [never] = set(found) - {first, second}
    assert draw(db) == [never, first, second]


def test_unsure_site_can_be_drawn_again(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    [site] = sites(db, 1)
    draw(db)
    answer(db, card(db, site), "unsure")
    assert state(db, site) == "new"
    assert draw(db, "2026-W53") == [site]


# --- answers ------------------------------------------------------------------------------------------------
def test_ok_marks_the_batch_reviewed(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    [site] = sites(db, 1)
    draw(db)
    answer(db, card(db, site), "ok")
    assert state(db, site) == "reviewed"
    assert value(db, "SELECT answered_at FROM atlas_reviews") == "2026-12-21T10:00:00+00:00"


def test_second_answer_refused(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    [site] = sites(db, 1)
    draw(db)
    answer(db, card(db, site), "ok")
    with pytest.raises(review.AlreadyAnswered):
        answer(db, card(db, site), "error")
    assert value(db, "SELECT verdict FROM atlas_reviews") == "ok" and state(db, site) == "reviewed"
    with pytest.raises(review.UnknownCard):
        answer(db, 999, "ok")


def test_capacity_of_another_site_refused(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    one, other = sites(db, 2)
    draw(db)
    for verdict, capacity in (("error", capacity_of(db, other)), ("error", 999), ("ok", capacity_of(db, one))):
        with pytest.raises(review.WrongCapacity):
            answer(db, card(db, one), verdict, capacity)
    assert value(db, "SELECT COUNT(*) FROM atlas_reviews WHERE verdict IS NOT NULL") == 0
    assert state(db, one) == "new"


def test_note_is_plain_text_cut_at_500(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    [site] = sites(db, 1)
    draw(db)
    answer(db, card(db, site), "error", note="fermé\n\x00\x1b en <2025>" + "a" * 600)
    note = value(db, "SELECT note FROM atlas_reviews")
    assert note.startswith("fermé  en <2025>aaa") and len(note) == 500 and note.isprintable()
    issues = json.loads(value(db, "SELECT issues_json FROM atlas_sites"))
    assert issues == [{"code": "review_error", "detail": note}]


def test_error_puts_whole_batch_in_rereview_and_low_confidence(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    one, other = sites(db, 2)
    [elsewhere] = sites(db, 1, product="ammonia")
    draw(db)
    answer(db, card(db, one), "error", note="n'existe pas")
    assert state(db, one) == state(db, other) == "rereview" and state(db, elsewhere) == "new"
    assert value(db, "SELECT check_state FROM atlas_sites WHERE id = ?", one) == "failed"
    assert value(db, "SELECT check_state FROM atlas_sites WHERE id = ?", other) == "ok"
    for table, column in (("atlas_sites", "id"), ("atlas_capacities", "site_id")):
        trust = dict.fromkeys((one, other, elsewhere), "")
        with db.connect() as conn:
            trust.update(dict(conn.execute(f"SELECT {column}, confidence FROM {table}").fetchall()))  # noqa: S608
        assert trust == {one: "low", other: "low", elsewhere: "medium"}, table


def test_wrong_capacity_sends_its_own_batch_not_the_site_batch(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    [site] = sites(db, 1)
    with db.transaction() as conn:
        add_test_capacity(conn, site, 5, "kt/y", product="ammonia")
    checked(db)
    draw(db)
    wrong = capacity_of(db, site, "ammonia")
    answer(db, card(db, site), "error", wrong)
    assert state(db, site) == "new"
    assert value(db, "SELECT b.review_state FROM atlas_capacities c JOIN atlas_batches b ON b.id = c.batch_id "
                     "WHERE c.id = ?", wrong) == "rereview"
    assert value(db, "SELECT check_state FROM atlas_sites") == "ok"
    assert value(db, "SELECT check_state FROM atlas_capacities WHERE id = ?", wrong) == "failed"
    assert value(db, "SELECT check_state FROM atlas_capacities WHERE id <> ?", wrong) == "ok"
    assert value(db, "SELECT capacity_id FROM atlas_reviews") == wrong


def test_rereview_batch_drawn_first(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    batch = sites(db, 3, product="ammonia")
    sites(db, 30)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_batches SET review_state = 'rereview' WHERE product_key = 'ammonia'")
    assert set(draw(db)[:3]) == set(batch)


def test_rereview_batch_closes_once_every_site_is_ok(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    one, two, three = sites(db, 3)
    with db.transaction() as conn:
        declared(conn, "unconfirmed")  # never drawn: the batch does not wait for it
        conn.execute("UPDATE atlas_sites SET batch_id = (SELECT batch_id FROM atlas_sites WHERE id = ?)", (one,))
    checked(db)
    draw(db)
    answer(db, card(db, two), "ok")  # before the error: it does not count
    wrong = capacity_of(db, one)
    answer(db, card(db, one), "error", wrong, hours=1)
    assert set(draw(db, "2026-W53")[:3]) == {one, two, three}
    for hours, site in enumerate((one, two), start=200):
        answer(db, card(db, site, "2026-W53"), "ok", hours=hours)
        assert state(db, one) == "rereview"
    answer(db, card(db, three, "2026-W53"), "unsure", hours=202)
    assert state(db, one) == "rereview"
    assert three in draw(db, "2027-W01")
    answer(db, card(db, three, "2027-W01"), "ok", hours=400)
    assert state(db, one) == "reviewed"
    # from their sources again: an official one gives « high »
    assert value(db, "SELECT confidence FROM atlas_sites WHERE id = ?", two) == "high"
    assert value(db, "SELECT confidence FROM atlas_capacities WHERE site_id = ?", two) == "high"
    assert value(db, "SELECT confidence FROM atlas_capacities WHERE id = ?", wrong) == "low"
    assert value(db, "SELECT check_state FROM atlas_capacities WHERE id = ?", wrong) == "failed"


def test_review_error_survives_the_checks(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    one, two = sites(db, 2)
    with db.transaction() as conn:
        add_test_capacity(conn, two, 5, "kt/y", product="ammonia")
    checked(db)
    draw(db)
    wrong = capacity_of(db, two, "ammonia")
    answer(db, card(db, one), "error", note="fermé")
    answer(db, card(db, two), "error", wrong, note="100 fois trop")
    for _ in range(2):
        with db.transaction() as conn:
            report = checks.run_checks(conn, None, NOW)
    assert report.ok == 1 and [(f.code, f.site_id, f.detail) for f in report.failed] == [("review_error", one, "fermé")]
    with db.connect() as conn:
        for table, row, detail in (("atlas_sites", one, "fermé"), ("atlas_capacities", wrong, "100 fois trop")):
            found = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row,)).fetchone()  # noqa: S608
            assert found["check_state"] == "failed" and found["confidence"] == "low"
            assert {"code": "review_error", "detail": detail} in json.loads(found["issues_json"])
        # a batch being read again stays in low confidence
        trust = conn.execute("SELECT confidence FROM atlas_sites WHERE id = ?", (two,)).fetchone()[0]
        assert trust == "low"
        assert conn.execute("SELECT confidence FROM atlas_capacities WHERE id = ?", (wrong,)).fetchone()[0] == "low"


def test_checks_say_the_review_error(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    db = store.open_db(settings, create=True)
    [site] = sites(db, 1)
    draw(db)
    answer(db, card(db, site), "error", note="fermé")
    atlas_cli.cmd_atlas(settings, cli.build_parser().parse_args(["atlas", "check"]))
    out = capsys.readouterr().out
    assert "0 site validé, 1 en échec" in out and "erreur vue à la relecture : site 1" in out


def test_error_site_leaves_export_until_corrected(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    one, two = sites(db, 2)
    draw(db)
    answer(db, card(db, one), "error")
    answer(db, card(db, two), "error", capacity_of(db, two))

    def exported() -> tuple[list[int], list[int]]:
        with db.transaction() as conn:
            checks.run_checks(conn, None, NOW)
            atlas_export.export(conn, tmp_path / "out", NOW)
        data = atlas_export.load_export(tmp_path / "out")
        return [s["id"] for s in data["sites"]], [c["site_id"] for c in data["capacities"]]

    assert exported() == ([two], [])
    with db.transaction() as conn:  # what a correction does: the note goes away
        conn.execute("UPDATE atlas_sites SET issues_json = '[]' WHERE id = ?", (one,))
    assert exported() == ([one, two], [one])


# --- the screen's data --------------------------------------------------------------------------------------
@pytest.fixture
def monday(clock: ManualClock) -> ManualClock:
    clock.advance(AT.timestamp() - clock.time())
    return clock


@pytest.fixture
def csrf(monday: ManualClock, client: TestClient, ctx: AppContext) -> Iterator[str]:
    yield login(client, ctx)


def filled_map(settings: Settings) -> tuple[Database, int, int]:
    """A full card and a bare one, not placed."""
    db = store.open_db(settings, create=True)
    with db.transaction() as conn:
        store.sync_products(conn, fixture_products(), NOW)
        one = add_test_site(conn, name="<b>Usine</b>", operator="Example Chemical", city="Rouen", lat=49.4, lon=1.1,
                            urls=("https://www.bbc.com/x", "https://www.epa.gov/x"))
        add_test_capacity(conn, one, 100, "kt/y")
        conn.execute("UPDATE atlas_capacities SET process = 'gaz naturel'")
        two = add_test_site(conn, name="Usine B", country="CN")
        add_test_capacity(conn, two, 7, "kt/y", product="ammonia")
        source = store.add_source(conn, "https://www.iea.org/x", "IEA", READ_ON)
        conn.execute("UPDATE atlas_capacities SET source_id = ?, value = NULL WHERE site_id = ?", (source, two))
    checked(db)
    return db, one, two


def test_review_gives_the_cards_of_the_week(settings: Settings, client: TestClient, csrf: str) -> None:
    db, one, two = filled_map(settings)
    body = client.get("/api/atlas/review").json()
    assert set(body) == {"week", "answered", "sites", "notices"} and body["week"] == WEEK and body["answered"] == 0
    assert body["notices"] == [s["attribution"] for s in store.atlas_config()["sources"] if "attribution" in s]
    cards = {c["id"]: c for c in body["sites"]}
    assert set(cards) == {one, two}
    full = cards[one]
    assert full == {
        "review_id": card(db, one), "id": one, "name": "<b>Usine</b>", "operator": "Example Chemical",
        "country": "France", "city": "Rouen", "lat": 49.4, "lon": 1.1, "precision": "exact", "status": "operating",
        "kind": "plant", "verdict": None,
        "capacities": [{"id": capacity_of(db, one), "product": "méthanol", "value": 100.0, "value_low": None,
                        "value_high": None, "unit": "kt/y", "year": 2025, "basis": "capacity",
                        "process": "gaz naturel", "times_next": None}],
        "sources": [{"url": "https://www.epa.gov/x", "publisher": "Test", "read_on": READ_ON, "reliability": 0.9},
                    {"url": "https://www.bbc.com/x", "publisher": "Test", "read_on": READ_ON,
                     "reliability": store.source_reliability("https://www.bbc.com/x")}],
    }
    bare = cards[two]
    assert (bare["lat"], bare["lon"], bare["precision"], bare["country"]) == (None, None, "country", "Chine")
    assert bare["capacities"][0]["value"] is None
    assert [s["url"] for s in bare["sources"]] == ["https://www.epa.gov/x", "https://www.iea.org/x"]
    assert client.get("/api/atlas/review").json() == body


def test_answer_route(settings: Settings, client: TestClient, csrf: str) -> None:
    db, one, two = filled_map(settings)
    ids = {c["id"]: c["review_id"] for c in client.get("/api/atlas/review").json()["sites"]}

    def post(review_id: object, **body: object) -> tuple[int, Any]:
        response = client.post(f"/api/atlas/review/{review_id}", json=body, headers=unsafe_headers(csrf))
        return response.status_code, response.json()

    refused = "Cette capacité n'est pas celle de ce site."
    assert post(ids[one], verdict="error", capacity_id=capacity_of(db, two, "ammonia")) == (422, {"detail": refused})
    for body in ({"verdict": "maybe"}, {"verdict": "error", "note": "a" * 501}, {"verdict": "ok", "extra": 1},
                 {"verdict": "error", "capacity_id": 2**70}, {}):
        assert post(ids[one], **body)[0] == 422, body
    assert post(999, verdict="ok") == (404, {"detail": "Fiche introuvable."})
    assert post(2**70, verdict="ok")[0] == 422
    assert post(ids[one], verdict="ok", capacity_id=None, note="") == (200, {"ok": True})
    assert post(ids[one], verdict="error") == (409, {"detail": "Déjà répondu."})
    after = client.get("/api/atlas/review").json()
    assert after["answered"] == 1 and {c["id"]: c["verdict"] for c in after["sites"]} == {one: "ok", two: None}


def test_app_without_a_map_shows_no_section_and_no_line(settings: Settings, ctx: AppContext, client: TestClient,
                                                        csrf: str) -> None:
    missing = {"detail": "Pas de carte sur ce Mac."}
    response = client.get("/api/atlas/review")
    assert (response.status_code, response.json()) == (404, missing)
    response = client.post("/api/atlas/review/1", json={"verdict": "ok"}, headers=unsafe_headers(csrf))
    assert (response.status_code, response.json()) == (404, missing)
    assert spend.sites_to_review(settings, ctx.clock) == 0
    server._backup_if_due(ctx)
    server._backup_map_if_due(ctx)
    [text] = weekly_points(ctx)
    with ctx.db.connect() as conn:
        same = weekly_health.compose(conn, AT, {"watch": (0.0, ctx.budget.cap("watch")),
                                                "reconstruction": (0.0, ctx.budget.cap("reconstruction"))})
    assert same is not None and text == same.text
    assert not settings.atlas_db_path.exists() and not list_backups(settings.backup_dir, "carte")


def weekly_points(ctx: AppContext) -> list[str]:
    cycle.notify(ctx, AT, [], watch_mode(ctx.budget))
    with ctx.db.connect() as conn:
        return [r[0] for r in conn.execute("SELECT text FROM alerts WHERE kind = 'health_week'")]


def test_weekly_point_counts_sites_to_review(settings: Settings, ctx: AppContext, monday: ManualClock) -> None:
    db = store.open_db(settings, create=True)
    assert spend.sites_to_review(settings, monday) == 0
    found = sites(db, 12)
    content = settings.atlas_db_path.read_bytes()
    assert spend.sites_to_review(settings, monday) == 10  # the draw to come
    assert settings.atlas_db_path.read_bytes() == content
    drawn = draw(db)
    answer(db, card(db, drawn[0]), "ok")
    assert spend.sites_to_review(settings, monday) == 9 and len(found) == 12
    [text] = weekly_points(ctx)
    assert "Carte mondiale : 9 sites à relire." in text.splitlines()


@pytest.mark.parametrize(("count", "line"), [(1, "Carte mondiale : 1 site à relire."), (0, None)])
def test_weekly_point_line(ctx: AppContext, count: int, line: str | None) -> None:
    with ctx.db.connect() as conn:
        alert = weekly_health.compose(conn, AT, {"watch": (0.0, 6.5), "reconstruction": (0.0, 8.5)}, count)
    assert alert is not None
    assert [x for x in alert.text.splitlines() if x.startswith("Carte mondiale")] == ([line] if line else [])


def test_count_of_a_map_not_yet_migrated(settings: Settings, monday: ManualClock, tmp_path: Path) -> None:
    """The point only reads: before the screen's first visit, the base has no table of reviews."""
    older = tmp_path / "older"
    older.mkdir()
    for path in store.MIGRATIONS_DIR.glob("000[12348]_*.sql"):
        shutil.copy(path, older)
    db = Database(settings.atlas_db_path)
    db.migrate(older)
    sites(db, 2)
    assert spend.sites_to_review(settings, monday) == 2
    assert db.pending_migrations(store.MIGRATIONS_DIR) == [5]


def test_broken_map_base_never_breaks_the_app(settings: Settings, ctx: AppContext, client: TestClient, csrf: str,
                                              caplog: pytest.LogCaptureFixture) -> None:
    settings.atlas_db_path.parent.mkdir(parents=True, exist_ok=True)
    settings.atlas_db_path.write_text("this is not a database, and long enough to be read as one " * 20)
    with caplog.at_level(logging.WARNING):
        response = client.get("/api/atlas/review")
        [text] = weekly_points(ctx)
    assert (response.status_code, response.json()) == (503, {"detail": "La carte ne répond pas : réessaie dans un "
                                                                       "instant."})
    assert "Carte mondiale" not in text and "DatabaseError" in caplog.text
    assert "long enough" not in caplog.text


def test_import_error_in_the_map_is_like_no_map(settings: Settings, ctx: AppContext, client: TestClient, csrf: str,
                                                monkeypatch: pytest.MonkeyPatch,
                                                caplog: pytest.LogCaptureFixture) -> None:
    filled_map(settings)
    monkeypatch.delattr(goulot.atlas, "review")
    monkeypatch.setitem(sys.modules, "goulot.atlas.review", None)
    with caplog.at_level(logging.WARNING):
        response = client.get("/api/atlas/review")
        [text] = weekly_points(ctx)
    assert (response.status_code, response.json()) == (404, {"detail": "Pas de carte sur ce Mac."})
    assert "Carte mondiale" not in text and "ModuleNotFoundError" in caplog.text
    assert client.get("/api/session").status_code == 200


def test_newer_map_does_not_trouble_the_app(settings: Settings, client: TestClient, csrf: str) -> None:
    db, one, _ = filled_map(settings)
    with db.transaction() as conn:
        conn.execute("INSERT INTO schema_migrations VALUES (99, 'x')")
        conn.execute("ALTER TABLE atlas_sites ADD COLUMN later TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE TABLE atlas_later (x TEXT)")
    body = client.get("/api/atlas/review").json()
    ids = {c["id"]: c["review_id"] for c in body["sites"]}
    response = client.post(f"/api/atlas/review/{ids[one]}", json={"verdict": "error"}, headers=unsafe_headers(csrf))
    assert response.status_code == 200
    assert spend.sites_to_review(settings, ManualClock(AT.timestamp())) == 1
    assert value(db, "SELECT MAX(version) FROM schema_migrations") == 99


def test_older_map_is_migrated_after_a_backup(settings: Settings, client: TestClient, csrf: str,
                                              tmp_path: Path) -> None:
    older = tmp_path / "older"
    older.mkdir()
    for path in store.MIGRATIONS_DIR.glob("000[12348]_*.sql"):
        shutil.copy(path, older)
    Database(settings.atlas_db_path).migrate(older)
    assert client.get("/api/atlas/review").json()["sites"] == []
    assert len(list_backups(settings.backup_dir, "migration-carte")) == 1
    assert not list_backups(settings.backup_dir, "carte")


def test_refused_openings_leave_the_daily_copies_alone(settings: Settings, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy made before a migration is made again at each attempt: it must not count among the daily ones."""
    db = store.open_db(settings, create=True)
    for _ in range(7):
        backup(db, settings.backup_dir, label="carte")
    daily = list_backups(settings.backup_dir, "carte")
    broken = tmp_path / "broken"
    broken.mkdir()
    for path in store.MIGRATIONS_DIR.glob("*.sql"):
        shutil.copy(path, broken)
    (broken / "0099_broken.sql").write_text("this is not SQL;")
    monkeypatch.setattr(store, "MIGRATIONS_DIR", broken)
    for _ in range(7):
        with pytest.raises(sqlite3.OperationalError):
            store.open_db(settings)
    assert list_backups(settings.backup_dir, "carte") == daily
    assert len(list_backups(settings.backup_dir, "migration-carte")) == 7


# --- backups ------------------------------------------------------------------------------------------------
def copies(settings: Settings) -> list[Path]:
    return list_backups(settings.backup_dir, "carte")


def aged(ctx: AppContext, copy: Path, hours: float) -> None:
    then = ctx.clock.time() - hours * 3600
    os.utime(copy, (then, then))


def test_map_copy_has_its_own_due_date(settings: Settings, ctx: AppContext) -> None:
    store.open_db(settings, create=True)
    content = settings.atlas_db_path.read_bytes()
    aged(ctx, backup(ctx.db, settings.backup_dir), 0)  # the app's copy is fresh: the map's is due all the same
    server._backup_map_if_due(ctx)
    [first] = copies(settings)
    for hours, made in ((0, 0), (22.9, 0), (23.1, 1)):
        aged(ctx, first, hours)
        server._backup_map_if_due(ctx)
        assert len(copies(settings)) == 1 + made, hours
    aged(ctx, list_backups(settings.backup_dir)[-1], 48)
    for copy in copies(settings):
        aged(ctx, copy, 48)
    before = copies(settings)
    server._backup_if_due(ctx)  # the app's copy no longer takes the map with it
    assert len(list_backups(settings.backup_dir)) == 2 and copies(settings) == before
    assert settings.atlas_db_path.read_bytes() == content


def test_map_copies_kept_seven(settings: Settings, ctx: AppContext) -> None:
    store.open_db(settings, create=True)
    for _ in range(9):
        server._backup_map_if_due(ctx)
        for copy in copies(settings):
            aged(ctx, copy, 48)
    assert len(copies(settings)) == 7


def test_map_copy_without_a_map_writes_nothing(settings: Settings, ctx: AppContext) -> None:
    server._backup_map_if_due(ctx)
    assert not settings.atlas_db_path.exists() and not settings.backup_dir.exists()


def test_map_copy_of_a_locked_map_gives_up(settings: Settings, ctx: AppContext,
                                           caplog: pytest.LogCaptureFixture) -> None:
    """A base put back by hand is in DELETE mode, where another program's lock stops every reader: SQLite would
    retry for ever."""
    assert server.MAP_COPY_TIMEOUT_S == 60
    store.open_db(settings, create=True)
    server._backup_map_if_due(ctx)
    [kept] = copies(settings)
    aged(ctx, kept, 48)
    holder = sqlite3.connect(settings.atlas_db_path, isolation_level=None)
    try:
        assert holder.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
        holder.execute("BEGIN EXCLUSIVE")
        job = threading.Thread(target=server._backup_map_if_due, args=(ctx, 0.5), daemon=True)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            job.start()
            job.join(30)
        assert not job.is_alive()
    finally:
        holder.close()
    assert list(settings.backup_dir.iterdir()) == [kept]  # no partial file
    assert [r.getMessage() for r in caplog.records] == ["map backup failed: CopyTooSlow"]


def overwritten_pages(path: Path) -> None:
    content = bytearray(path.read_bytes())
    half = len(content) // 2 // 4096 * 4096
    content[half:half + 9 * 4096] = b"\xa5" * (9 * 4096)
    path.write_bytes(bytes(content))


def emptied(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    path.write_bytes(b"")


@pytest.mark.parametrize("damage", [overwritten_pages, emptied])
def test_damaged_map_is_never_kept(settings: Settings, ctx: AppContext, caplog: pytest.LogCaptureFixture,
                                   damage: Callable[[Path], None]) -> None:
    db = store.open_db(settings, create=True)
    sites(db, 200)
    for _ in range(7):
        backup(db, settings.backup_dir, label="carte")
    for copy in copies(settings):
        aged(ctx, copy, 48)
    daily = sorted(settings.backup_dir.iterdir())
    damage(settings.atlas_db_path)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        server._backup_map_if_due(ctx)
    assert sorted(settings.backup_dir.iterdir()) == daily  # the days before stay, and nothing else
    [warning] = [r.getMessage() for r in caplog.records]
    assert warning in ("map backup failed: DamagedCopy", "map backup failed: DatabaseError")


# --- a registry's declaration is its author's ----------------------------------------------------------------
def declared_sites(db: Database, n: int) -> list[int]:
    with db.transaction() as conn:
        found = [declared(conn, f"Plant {i}", value=10) for i in range(n)]
    checked(db)
    return found


def atlas_db_in(folder: Path) -> Database:
    folder.mkdir()
    return atlas_db(folder)


def confidences(db: Database, sites_: list[int]) -> set[str]:
    with db.connect() as conn:
        return {row[0] for table, column in (("atlas_sites", "id"), ("atlas_capacities", "site_id"))
                for row in conn.execute(f"SELECT confidence FROM {table} WHERE {column} IN "  # noqa: S608
                                        f"({', '.join('?' * len(sites_))})", sites_)}


def test_one_error_leaves_a_registry_batch_as_it_was(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    one, *others = declared_sites(db, 4)
    draw(db)
    answer(db, card(db, one), "error", capacity_of(db, one))
    assert state(db, one) == "new" and confidences(db, others) == {"medium"}
    with db.transaction() as conn:
        checks.run_checks(conn, None, NOW)
        atlas_export.export(conn, tmp_path / "out", NOW)
    exported = atlas_export.load_export(tmp_path / "out")
    assert one not in [c["site_id"] for c in exported["capacities"]]
    assert state(db, one) == "new" and "low" not in [c["confidence"] for c in exported["capacities"]]


def test_second_site_in_error_sends_a_registry_batch_to_be_read_again(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    one, two, *others = declared_sites(db, 4)
    draw(db, "2026-W50")
    draw(db)
    answer(db, card(db, one, "2026-W50"), "error", capacity_of(db, one))
    answer(db, card(db, two, "2026-W50"), "ok")
    assert state(db, one) == "reviewed"
    answer(db, card(db, one), "error")  # the same site again: still one site in error
    assert state(db, one) == "reviewed" and confidences(db, others) == {"medium"}
    answer(db, card(db, two), "error", capacity_of(db, two))  # the batch of the capacity named
    assert state(db, one) == "rereview" and confidences(db, others) == {"low"}


@pytest.mark.parametrize("kind", ["research", "energy", "manual"])
def test_one_error_in_a_read_batch_sends_it_at_once(tmp_path: Path, kind: str) -> None:
    db = atlas_db(tmp_path)
    one, two = sites(db, 2)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_batches SET kind = ?", (kind,))
    draw(db)
    answer(db, card(db, one), "error")
    assert state(db, one) == "rereview" and confidences(db, [two]) == {"low"}


# --- figures out of line -------------------------------------------------------------------------------------
def figures(db: Database, *amounts: float, unit: str = "kt/y", **more: Any) -> list[int]:
    """One checked site per amount; returns the capacities."""
    with db.transaction() as conn:
        found = []
        for i, amount in enumerate(amounts):
            site = add_test_site(conn, name=f"Works {unit} {i}")
            found.append(add_test_capacity(conn, site, amount, unit, **more))
    checked(db)
    return found


def outliers(db: Database) -> dict[int, int]:
    with db.connect() as conn:
        return checks.out_of_line(conn)


def test_out_of_line_compares_in_the_product_unit(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    figures(db, 1, 2, 3)
    [top, second] = figures(db, 2_950_000, 100_000, unit="t/y")  # 2950 and 100 kt/y
    assert outliers(db) == {top: 29} and second not in outliers(db)


def test_out_of_line_needs_five_figures_and_ten_times(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    figures(db, 10, 10, 10, 1000)
    assert outliers(db) == {}  # four figures
    figures(db, 111, unit="t/y")  # a fifth, in another unit
    assert list(outliers(db).values()) == [100]
    other = atlas_db_in(tmp_path / "nine")
    figures(other, 10, 10, 10, 10, 90)
    assert outliers(other) == {}


def test_out_of_line_is_by_product_and_basis_and_one_figure_a_plant(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    figures(db, 1, 1, 1, 1)
    figures(db, 100, basis="production")
    figures(db, 100, product="ammonia")
    assert outliers(db) == {}
    [top] = figures(db, 100)
    with db.transaction() as conn:  # an earlier year of the same plant is not « the next one »
        site = conn.execute("SELECT site_id FROM atlas_capacities WHERE id = ?", (top,)).fetchone()[0]
        add_test_capacity(conn, site, 90, "kt/y", year=2020)
    checked(db)
    assert outliers(db) == {top: 100}


@pytest.mark.parametrize("sql", [
    "UPDATE atlas_capacities SET check_state = 'failed' WHERE id = :top",
    "UPDATE atlas_sites SET check_state = 'failed' WHERE id = (SELECT site_id FROM atlas_capacities WHERE id = :top)",
    "UPDATE atlas_sites SET merged_into = 1 WHERE id = (SELECT site_id FROM atlas_capacities WHERE id = :top)",
])
def test_out_of_line_ignores_what_left_the_map(tmp_path: Path, sql: str) -> None:
    db = atlas_db(tmp_path)
    *_, top = figures(db, 10, 10, 10, 10, 10, 1000)
    assert list(outliers(db)) == [top]
    with db.transaction() as conn:
        conn.execute(sql, {"top": top})
    assert outliers(db) == {}


def test_out_of_line_site_is_drawn_before_a_research_one(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    capacities = figures(db, *[10] * 30, 1000)
    top = int(value(db, "SELECT site_id FROM atlas_capacities WHERE id = ?", capacities[-1]))
    with db.transaction() as conn:
        batch = store.batch_for(conn, kind="registry", origin="registry", product_key="methanol", zone="europe",
                                report_sha256=None, now=NOW)
        conn.execute("UPDATE atlas_sites SET batch_id = ? WHERE id = ?", (batch, top))
        conn.execute("UPDATE atlas_batches SET kind = 'research' WHERE id <> ?", (batch,))
    assert draw(db)[0] == top


def test_card_says_times_next(settings: Settings, client: TestClient, csrf: str) -> None:
    db = store.open_db(settings, create=True)
    *_, top = figures(db, 10, 10, 10, 10, 295)
    said = {c["id"]: c["times_next"] for card_ in client.get("/api/atlas/review").json()["sites"]
            for c in card_["capacities"]}
    assert said[top] == 29 and len(said) == 5 and [v for k, v in said.items() if k != top] == [None] * 4


def test_check_says_the_figures_out_of_line(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    db = store.open_db(settings, create=True)
    args = cli.build_parser().parse_args(["atlas", "check"])
    figures(db, 10, 10, 10, 10, 10)
    atlas_cli.cmd_atlas(settings, args)
    assert "hors norme" not in capsys.readouterr().out
    [top] = figures(db, 295, unit="kt/y")
    atlas_cli.cmd_atlas(settings, args)  # no exit: the command succeeds as before
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("Volumes hors norme, à relire en premier : 1")
    assert lines[at - 1].startswith("Contrôles : 6 sites validés, 0 en échec")
    assert lines[at + 1] == "  méthanol : Works kt/y 0 (FR), 29 fois le suivant"
    assert value(db, "SELECT check_state || confidence FROM atlas_capacities WHERE id = ?", top) == "okmedium"
    draw(db)
    site = int(value(db, "SELECT site_id FROM atlas_capacities WHERE id = ?", top))
    answer(db, card(db, site), "ok")
    atlas_cli.cmd_atlas(settings, args)
    assert "hors norme" not in capsys.readouterr().out


# --- « je ne sais pas » is not a loop ------------------------------------------------------------------------
def draw_and_say_unsure(db: Database, week: str, hours: float) -> set[int]:
    drawn = draw(db, week)
    for site in drawn:
        answer(db, card(db, site, week), "unsure", hours=hours)
    return set(drawn)


def test_unsure_on_a_batch_read_again_does_not_bring_the_same_sites_back(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    batch = set(sites(db, 15, product="ammonia"))
    others = set(sites(db, 30))
    wrong = min(batch)
    with db.transaction() as conn:
        conn.execute("INSERT INTO atlas_reviews (week, site_id, drawn_at) VALUES ('2026-W50', ?, 'x')", (wrong,))
    answer(db, card(db, wrong, "2026-W50"), "error")
    weeks = [draw_and_say_unsure(db, f"2027-W{n:02d}", hours=200 * n) for n in range(1, 7)]
    owed = batch - {wrong}
    assert weeks[0] <= owed and owed - weeks[0] <= weeks[1]  # each of them is asked once, ahead of the rest
    assert all(drawn & others for drawn in weeks[1:])
    assert not set.intersection(*weeks[1:])
    assert state(db, min(owed)) == "rereview"  # closing still waits for an « ok » on each


def test_unsure_takes_a_figure_out_of_line_back_to_the_common_order(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    [*_, top] = figures(db, *[10] * 40, 1000)
    site = int(value(db, "SELECT site_id FROM atlas_capacities WHERE id = ?", top))
    weeks = [draw_and_say_unsure(db, f"2027-W{n:02d}", hours=200 * n) for n in range(1, 7)]
    assert site in weeks[0] and not all(site in drawn for drawn in weeks[1:])
    assert outliers(db) == {top: 100}


def test_reviewed_then_unsure_goes_to_the_back_of_the_reviewed_sites(tmp_path: Path) -> None:
    db = atlas_db(tmp_path)
    sites(db, 2)
    [first] = draw(db, "2026-W49", 1)
    answer(db, card(db, first, "2026-W49"), "ok")
    [second] = draw(db, "2026-W50", 1)
    answer(db, card(db, second, "2026-W50"), "ok")
    assert second != first and draw(db, "2026-W51", 1) == [first]
    answer(db, card(db, first, "2026-W51"), "unsure")
    assert draw(db, "2026-W52") == [second, first]


def test_a_site_asked_goes_to_the_back_of_the_queue(tmp_path: Path) -> None:
    """Twelve sites read by an AI and thirty of a registry, five weeks of « je ne sais pas »."""
    db = atlas_db(tmp_path)
    read = sites(db, 12)
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_batches SET kind = 'research'")
    everyone = {*read, *declared_sites(db, 30)}
    weeks = [draw_and_say_unsure(db, f"2027-W{n:02d}", hours=200 * n) for n in range(1, 6)]
    seen = set().union(*weeks[:4])
    assert len(everyone) == 42 and len(seen) == 40  # no site twice while another was never asked
    assert weeks[4] >= everyone - seen and weeks[4] - (everyone - seen) <= weeks[0]
