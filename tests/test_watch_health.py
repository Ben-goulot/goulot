"""Watch health (design of 13 December 2026, step 0): source states, the Monday point, the settings panel."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from goulot.alerts import weekly_health
from goulot.api.context import AppContext
from goulot.collect import health
from goulot.collect.base import load_sources
from goulot.llm.budget import watch_mode
from goulot.pipeline import cycle
from tests.conftest import login

AT = datetime(2026, 12, 21, 10, tzinfo=UTC)  # Monday 21 December, 11:00 in Paris
MONDAY_EARLY = datetime(2026, 12, 21, 5, tzinfo=UTC)  # 06:00 in Paris
SUNDAY = datetime(2026, 12, 20, 20, tzinfo=UTC)  # Sunday evening, in Paris and in UTC
SPEND = {"watch": (1.4, 6.5), "reconstruction": (0.0, 8.5)}
WEEK_51 = "health-2026-W51"  # the week of 14 to 20 December
RUN = "INSERT INTO collect_runs (cycle_id, source, family, started_at, ok, error) VALUES ('c', ?, ?, ?, ?, ?)"
CYCLE = "INSERT INTO cycles (id, started_at, ok) VALUES (?, ?, ?)"


def run(conn: sqlite3.Connection, source: str, hours_ago: float, ok: bool, error: str = "",
        at: datetime = AT) -> None:
    family = str(load_sources()[source]["family"])
    conn.execute(RUN, (source, family, (at - timedelta(hours=hours_ago)).isoformat(), int(ok), error))


def test_every_source_has_a_readable_name_and_a_family_label() -> None:
    for sid, s in load_sources().items():
        name = str(s.get("name", ""))
        assert name and name != sid and not set("_().") & set(name), sid
        assert s["family"] in health.FAMILY_LABELS, sid


def test_source_states(ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "enabled", lambda sid: sid != "media_lesechos")
    with ctx.db.transaction() as conn:
        run(conn, "gdacs", 2, True)
        run(conn, "usgs_earthquakes", 30, True)
        run(conn, "usgs_earthquakes", 1, False, "ConnectError")
        run(conn, "media_handelsblatt", 9 * 24, True)
        for hours in (8 * 24, 5 * 24, 2 * 24, 1):
            run(conn, "media_handelsblatt", hours, False, "HTTPStatusError")
        run(conn, "opendart", 1, False, "SourceError: missing key")
        for hours in (50, 26, 1):
            run(conn, "noaa_nhc", hours, False, "ConnectError")
        run(conn, "media_lesechos", 1, False, "HTTPStatusError")  # disabled in the config
        run(conn, "nws_alerts", 40 * 24, True)  # not run for 30 days
        states = {s.id: s for s in health.source_health(conn, AT)}
    assert set(states) == {"gdacs", "usgs_earthquakes", "media_handelsblatt", "opendart", "noaa_nhc"}
    assert states["gdacs"].state == "ok" and states["gdacs"].answering
    assert states["gdacs"].name == load_sources()["gdacs"]["name"]
    assert states["usgs_earthquakes"].state == "retrying" and states["usgs_earthquakes"].answering
    assert states["usgs_earthquakes"].since == AT - timedelta(hours=30)
    assert states["media_handelsblatt"].state == "silent" and not states["media_handelsblatt"].answering
    assert states["media_handelsblatt"].since == AT - timedelta(days=9)
    assert states["opendart"].state == "missing_key" and states["opendart"].since is None
    assert states["noaa_nhc"].state == "silent" and states["noaa_nhc"].since == AT - timedelta(hours=50)


def test_cycle_rate_counts_the_passes_of_the_window(ctx: AppContext) -> None:
    with ctx.db.transaction() as conn:
        for i, ok in enumerate((1, 1, 0, 1)):
            conn.execute(CYCLE, (f"c{i}", (AT - timedelta(days=2, hours=3 * i)).isoformat(), ok))
        conn.execute(CYCLE, ("old", (AT - timedelta(days=9)).isoformat(), 0))
        assert health.cycle_rate(conn, AT - timedelta(days=7), AT) == (3, 4)


# --- the Monday point ------------------------------------------------------------------------------------------
def test_period_label() -> None:
    assert weekly_health.period_label(date(2026, 12, 14)) == "du 14 au 20 décembre"
    assert weekly_health.period_label(date(2026, 12, 28)) == "du 28 décembre au 3 janvier"
    assert weekly_health.period_label(date(2027, 2, 1)) == "du 1er au 7 février"


def test_weekly_point_wording(ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "enabled", lambda sid: True)
    with ctx.db.transaction() as conn:
        start = datetime(2026, 12, 14, 9, tzinfo=UTC)
        for i in range(58):  # the week of 14 to 20 December: 58 passes, the first two failed
            conn.execute(CYCLE, (f"c{i}", (start + timedelta(hours=2.5 * i)).isoformat(), int(i >= 2)))
        conn.execute(CYCLE, ("before", (start - timedelta(days=2)).isoformat(), 0))  # the week before
        run(conn, "gdacs", 2, True)
        run(conn, "media_handelsblatt", 9 * 24, True)
        for hours in (8 * 24, 5 * 24, 2 * 24, 1):
            run(conn, "media_handelsblatt", hours, False, "HTTPStatusError")
        run(conn, "opendart", 1, False, "SourceError: missing key")
        alert = weekly_health.compose(conn, AT, SPEND)
    names = load_sources()
    assert alert is not None and alert.kind == "health_week" and alert.material_id is None
    assert alert.dedupe_key == WEEK_51
    assert alert.text.splitlines() == [
        "Goulot · santé de la veille, semaine du 14 au 20 décembre",
        "Veille réussie à 96 % des passages où le Mac était allumé (56 sur 58).",
        "Sources : 1 sur 3 répond ; aucune ne répond pour : presse, registres officiels.",
        f"À réparer : {names['media_handelsblatt']['name']} (ne répond plus depuis 9 jours) ; "
        f"{names['opendart']['name']} (clé à enregistrer).",
        "Dépense IA du mois : veille 1,40 $ sur 6,50 $ ; reconstructions 0,00 $ sur 8,50 $.",
        "Détail dans Réglages, « Santé de la veille ».",
    ]


def test_weekly_point_on_an_empty_week(ctx: AppContext) -> None:
    with ctx.db.connect() as conn:
        assert weekly_health.compose(conn, SUNDAY, SPEND) is None
        assert weekly_health.compose(conn, MONDAY_EARLY, SPEND) is None
        alert = weekly_health.compose(conn, AT, SPEND)
        later = weekly_health.compose(conn, AT + timedelta(days=2), SPEND)
    assert alert is not None and later is not None and later.dedupe_key == alert.dedupe_key
    assert "Le Mac n'a lancé aucun passage de veille cette semaine." in alert.text
    assert "Sources : aucune n'a tourné ces 30 derniers jours." in alert.text
    assert "À réparer : rien." in alert.text


def test_notify_sends_the_weekly_point_once(ctx: AppContext) -> None:
    cycle.notify(ctx, AT, [], watch_mode(ctx.budget))
    cycle.notify(ctx, AT + timedelta(hours=3), [], watch_mode(ctx.budget))
    with ctx.db.connect() as conn:
        rows = conn.execute("SELECT text FROM alerts WHERE kind = 'health_week'").fetchall()
    assert len(rows) == 1 and rows[0][0].startswith("Goulot · santé de la veille, semaine du 14 au 20 décembre")


# --- the settings panel ------------------------------------------------------------------------------------
def test_watch_health_route(client: TestClient, ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "enabled", lambda sid: True)
    now = datetime.fromtimestamp(ctx.clock.time(), UTC)
    with ctx.db.transaction() as conn:
        run(conn, "gdacs", 2, True, at=now)
        run(conn, "opendart", 1, False, "SourceError: missing key", at=now)
        conn.execute(CYCLE, ("c", (now - timedelta(hours=2)).isoformat(), 1))
    login(client, ctx)
    body = client.get("/api/watch/health").json()
    assert body["verified"] is True and body["week"] == {"ok": 1, "total": 1}
    assert [f["label"] for f in body["families"]] == ["Aléas naturels", "Registres officiels"]
    (gdacs,) = body["families"][0]["sources"]
    assert gdacs["id"] == "gdacs" and gdacs["state"] == "ok" and gdacs["name"] == load_sources()["gdacs"]["name"]
    assert body["families"][1]["sources"][0]["state"] == "missing_key"
