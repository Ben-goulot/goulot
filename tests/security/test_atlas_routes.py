"""The routes of the map's review: session and CSRF like every route, and the app never needs the map's code."""

from __future__ import annotations

import subprocess
import sys

from fastapi.testclient import TestClient

from goulot.api.context import AppContext
from goulot.atlas import store
from goulot.settings import REPO_ROOT, Settings
from tests.atlas_helpers import add_test_site
from tests.conftest import ORIGIN, login, unsafe_headers


def test_review_routes_need_session_and_csrf(settings: Settings, ctx: AppContext, client: TestClient) -> None:
    db = store.open_db(settings, create=True)
    with db.transaction() as conn:
        add_test_site(conn, name="Usine")
        conn.execute("UPDATE atlas_sites SET check_state = 'ok'")
    answer = {"verdict": "ok"}

    def written() -> tuple[int, int]:
        with db.connect() as conn:
            row = conn.execute("SELECT COUNT(*), COUNT(verdict) FROM atlas_reviews").fetchone()
        return row[0], row[1]

    assert client.get("/api/atlas/review").status_code == 401
    assert client.post("/api/atlas/review/1", json=answer, headers={"Origin": ORIGIN}).status_code == 401
    assert written() == (0, 0)
    csrf = login(client, ctx)
    [found] = client.get("/api/atlas/review").json()["sites"]
    url = f"/api/atlas/review/{found['review_id']}"
    assert client.post(url, json=answer, headers={"Origin": ORIGIN}).status_code == 403
    assert client.post(url, json=answer, headers=unsafe_headers("x" * 40)).status_code == 403
    assert client.post(url, json=answer, headers={"Origin": "http://evil.example", "X-CSRF-Token": csrf}
                       ).status_code == 403
    assert written() == (1, 0)
    assert client.post(url, json=answer, headers=unsafe_headers(csrf)).status_code == 200
    assert written() == (1, 1)


def test_app_starts_without_loading_the_map() -> None:
    """An error in the map's growing package must never stop `goulot start`."""
    code = ("import sys, goulot.api.app, goulot.server; "
            "loaded = {'goulot.atlas.review', 'goulot.atlas.store'} & set(sys.modules); sys.exit(str(loaded) if loaded else 0)")
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True,  # noqa: S603
                          check=False)
    assert done.returncode == 0, done.stderr
