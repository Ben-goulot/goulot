"""The screens answer while the watch downloads (28 December 2026): no download, and no wait, under the write lock.

SQLite has one writer. A request that waits more than 5 seconds for it fails, and every request of the screens may
write (the session's last visit): the home page and the CAS search answered « Erreur interne. » while PortWatch's
quota refusal was waited for inside a transaction.
"""

from __future__ import annotations

from typing import Any

import httpx2
from fastapi.testclient import TestClient

from goulot.api.context import AppContext
from goulot.chain import usgs_table
from goulot.collect import hotspots, sources
from goulot.net.allowlist import Allowlist
from goulot.net.client import build_client
from goulot.security.clock import ManualClock
from tests.conftest import login, unsafe_headers
from tests.test_chain_update import LONG_CSV, scienceband
from tests.test_zones import NOW, traffic


def open_the_screens(client: TestClient, clock: ManualClock, csrf: str) -> list[int]:
    """The home page, then the CAS search, more than a minute after the last visit: the session is written again."""
    clock.advance(61)
    home = client.get("/api/markets").status_code
    clock.advance(61)
    search = client.post("/api/materials/identify", json={"query": "107-13-2"}, headers=unsafe_headers(csrf))
    return [home, search.status_code]


def test_screens_answer_while_portwatch_makes_the_watch_wait(client: TestClient, ctx: AppContext, clock: ManualClock,
                                                             monkeypatch: Any) -> None:
    csrf = login(client, ctx)
    answers: list[list[int]] = []
    monkeypatch.setattr(sources.time, "sleep", lambda s: answers.append(open_the_screens(client, clock, csrf)))
    asked: list[int] = []

    def portwatch(request: httpx2.Request) -> httpx2.Response:
        if request.url.host != "services9.arcgis.com":
            return httpx2.Response(503)  # the press, read before
        asked.append(1)
        if len(asked) == 1:
            return httpx2.Response(200, json={"error": {"code": 429, "details": ["Retry after 60 sec."]}})
        return httpx2.Response(200, json={"features": traffic()[-200:]})

    http = build_client(Allowlist({"services9.arcgis.com"}), transport=httpx2.MockTransport(portwatch))
    hotspots.refresh(ctx.db, http, NOW, {})
    assert answers == [[200, 422]]  # 422: that CAS number is wrong, said in French, not an internal error
    with ctx.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM chokepoint_traffic").fetchone()[0] == 200


def test_screens_answer_while_the_usgs_table_downloads(client: TestClient, ctx: AppContext, clock: ManualClock) -> None:
    csrf = login(client, ctx)
    answers: list[list[int]] = []
    inner = scienceband(2027, LONG_CSV.encode("cp1252"))[0]

    def usgs(request: httpx2.Request) -> httpx2.Response:
        answers.append(open_the_screens(client, clock, csrf))
        return inner.get(str(request.url))

    ctx.http_client = lambda: build_client(Allowlist(set()), transport=httpx2.MockTransport(usgs))
    assert usgs_table.tick(ctx) == "adopted"
    assert answers and all(a == [200, 422] for a in answers)
