# ruff: noqa: S101  (proofs of concept: plain asserts, as in tests/)
"""Proofs of concept for the November 2026 security audit. Fictitious data only; fake keyring; no network.

Run from the repository root:
    PYTHONPATH=. uv run pytest docs/audit_2026-11/test_poc_audit.py -q -p no:cacheprovider --rootdir .

Each proof passed on b2eaef3 and fails once its finding is fixed: since 20 November 2026, A (S-05) and E (S-07).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx2
from fastapi.testclient import TestClient

from goulot.alerts import service
from goulot.api.app import create_app
from goulot.collect.sources import media_feed
from goulot.db.backup import backup
from goulot.db.connection import Database
from goulot.net.allowlist import Allowlist
from goulot.net.client import build_client
from goulot.pipeline import analysis
from goulot.pipeline.assess import Allowance, due_events
from goulot.pipeline.corroborate import article_reliability
from goulot.private import coverage
from goulot.security.sessions import create_one_time_token
from goulot.vault.keys import Vault
from tests.conftest import *  # noqa: F403 - fixtures, including the fake keyring and the network ban (autouse)
from tests.conftest import ORIGIN, db_bytes, login

CROSS_SITE = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
NOW = "2026-11-17T10:00:00+00:00"


def _material(conn, name: str = "Matière fictive", cas: str = "7440-55-3") -> str:
    mid = str(uuid.uuid4())
    conn.execute("INSERT INTO materials (id, name, cas, status, created_at, updated_at) "
                 "VALUES (?, ?, ?, 'validated', ?, ?)", (mid, name, cas, NOW, NOW))
    return mid


# --- A. Any web page can exhaust the global rate limits (DoS of the app and of « goulot open ») ----------------
def test_poc_cross_site_page_exhausts_api_rate_limit(client, ctx):
    login(client, ctx)
    with TestClient(create_app(ctx), base_url=ORIGIN, raise_server_exceptions=False) as page:  # no cookie
        codes = {page.get("/api/session", headers=CROSS_SITE).status_code for _ in range(300)}
    assert codes <= {401, 403, 429}  # every one of them was refused...
    r = client.get("/api/session")  # ...yet the owner's own request is now refused too
    assert r.status_code == 429, r.status_code


def test_poc_cross_site_page_blocks_goulot_open(client, ctx):
    for _ in range(10):
        assert client.post("/auth/exchange", json={"token": "x" * 40}, headers=CROSS_SITE).status_code == 403
    token = create_one_time_token(ctx.db, ctx.clock, "login")  # a fresh, valid launch link
    r = client.post("/auth/exchange", json={"token": token}, headers={"Origin": ORIGIN})
    assert r.status_code == 429, r.status_code


# --- B. A renewed recovery key does not rotate the master key: old key + old backup still open today's data --------
def test_poc_old_recovery_key_with_old_backup_decrypts_current_data(ctx, settings, fake_keyring):
    old_key = ctx.vault.create()
    ctx.vault.mark_recovery_confirmed()
    old_backup = backup(ctx.db, settings.backup_dir)          # e.g. a Time Machine copy from before the renewal
    ctx.vault.new_recovery_key()                                # « l'ancienne ne fonctionne plus »
    assert not ctx.vault.check_recovery_key(old_key)
    coverage.put(ctx.db, ctx.vault, "CAS-FICTIF", coverage.Coverage(stock_weeks=7.0))  # written after the renewal

    fake_keyring.store.clear()                                  # attacker's machine: empty keychain
    Vault(Database(old_backup)).recover(old_key)                # old printed key + old backup → master key
    stolen = coverage.list_all(Database(ctx.settings.db_path), Vault(Database(ctx.settings.db_path)))
    assert stolen[0]["stock_weeks"] == 7.0


# --- C. An event found only through Ma chaîne is sent to the AI for analysis -----------------------------------
def test_poc_private_only_event_reaches_the_ai(ctx):
    with ctx.db.transaction() as conn:
        mid = _material(conn)
        conn.execute("INSERT INTO events (id, material_id, event_type, event_status, origin, title, place, "
                     "first_seen_at, last_seen_at, confirmation, severity_hint, updated_at) VALUES "
                     "('EVT-2026-11-17-0001', ?, 'fire', 'ongoing', 'news', 'Incendie chez Fournisseur Fictif SARL',"
                     " 'Villefictive', ?, ?, 'confirmed', 2, ?)", (mid, NOW, NOW, NOW))
        public = conn.execute("SELECT COUNT(*) FROM public_events").fetchone()[0]
        due = due_events(conn, Allowance(), weighs={"EVT-2026-11-17-0001"},
                         now=datetime(2026, 11, 17, 10, tzinfo=UTC))
        dossier = analysis.build_dossier(conn, due[0], datetime(2026, 11, 17, 10, tzinfo=UTC))
    assert public == 0                                          # not a public event...
    assert [e["id"] for e in due] == ["EVT-2026-11-17-0001"]    # ...yet due for an AI analysis
    assert "Fournisseur Fictif SARL" in dossier.text           # and its text goes into the prompt


# --- D. The personal action window is written in clear in the database and served without the vault -----------
def test_poc_personal_window_in_clear(client, ctx):
    csrf = login(client, ctx)
    assert csrf
    with ctx.db.transaction() as conn:
        mid = _material(conn)
        verdict = SimpleNamespace(verdict=SimpleNamespace(verdict="pot", window_weeks=3.0))
        alerts = service.personal_alerts(conn, [(mid, verdict)], datetime(2026, 11, 17, 10, tzinfo=UTC))
    service.dispatch(ctx.db, alerts, None, datetime(2026, 11, 17, 10, tzinfo=UTC))
    with ctx.db.connect() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert "Fenêtre d'action : 3 semaines".encode() in db_bytes(ctx.settings.db_path)
    texts = [a["text"] for a in client.get("/api/alerts").json()]  # session only, vault closed
    assert any("pour ton approvisionnement" in t and "3 semaines" in t for t in texts)


# --- E. A media feed entry borrows the reliability of the domain it links to --------------------------------------
def test_poc_media_feed_entry_borrows_official_reliability():
    rss = (b"<?xml version='1.0'?><rss version='2.0'><channel><title>t</title>"
           b"<item><title>Explosion at a fictitious plant halts output</title>"
           b"<link>https://www.fictitious-agency.gov/press/123</link>"
           b"<description>Long enough description of a fictitious event for the filter.</description>"
           b"<pubDate>Tue, 17 Nov 2026 09:00:00 GMT</pubDate></item></channel></rss>")
    transport = httpx2.MockTransport(lambda r: httpx2.Response(200, content=rss,
                                                               headers={"content-type": "application/rss+xml"}))
    client = build_client(Allowlist({"feed.media.example"}), transport=transport)
    items = media_feed(client, "media_x", "https://feed.media.example/rss", "en",
                       datetime(2026, 11, 1, tzinfo=UTC))
    assert items[0].domain == "fictitious-agency.gov"           # not the feed's own host
    assert article_reliability(items[0].domain, items[0].provider_domain) == 0.9  # « official »
