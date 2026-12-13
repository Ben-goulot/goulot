"""Watch health (design of 13 December 2026, step 0): source states, the Monday point, the settings panel."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from goulot.api.context import AppContext
from goulot.collect import health
from goulot.collect.base import load_sources

AT = datetime(2026, 12, 21, 10, tzinfo=UTC)  # Monday 21 December, 11:00 in Paris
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
