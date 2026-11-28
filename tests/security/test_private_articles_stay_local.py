"""Audit 2026-11, S-02, option (a): what only Ma chaîne finds never reaches the AI (docs/SECURITY.md, threat 23).

An article that no public rule found is judged on the Mac: no triage, no analysis; it becomes a private event whose
link to the user's sites and personal verdict are computed locally. No network, fake keyring, replayed batches.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from goulot.api.context import AppContext
from goulot.llm.batch import ReplayBatchBackend
from goulot.pipeline import assess, cycle, grouping, triage
from goulot.pipeline.assess import Allowance
from goulot.pipeline.verdict import ANTICIPATE, POTENTIAL
from goulot.pipeline.visibility import is_public
from goulot.private import local_events, matching, records
from goulot.private import refresh as private_refresh
from goulot.private import service as private_service
from tests.private_fixtures import raw_contains_canary, with_my_chain

NOW = datetime(2026, 11, 3, 9, tzinfo=UTC)


def _article(ctx: AppContext, material_id: str, title: str, rules_hit: str = "[]", domain: str = "reuters.com",
             excerpt: str = "") -> int:
    seen = (NOW - timedelta(hours=2)).isoformat(timespec="seconds")
    with ctx.db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO articles (source, kind, url, url_hash, domain, title, excerpt, first_seen_at, collected_at, "
            "rules_hit, materials) VALUES ('gdelt_doc', 'news', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"https://{domain}/{abs(hash(title))}", str(abs(hash(title))), domain, title,
             excerpt or "Summary published by the source: the site stopped, its customers were told the same day.",
             seen, seen, rules_hit, json.dumps([material_id])))
        return int(cur.lastrowid or 0)


def test_article_found_only_through_my_chain_is_judged_on_the_mac(ctx: AppContext) -> None:
    material_id = with_my_chain(ctx, (80, 20))
    private = _article(ctx, material_id, "Fire at CANARY-COMPANY-5K8M plant in CANARY-CITY-9Q2X halts output")
    _article(ctx, material_id, "CANARY-COMPANY-5K8M plant in CANARY-CITY-9Q2X halts output after fire",
             domain="argusmedia.com", excerpt="Second publisher: the producer told its customers output stopped.")
    public = _article(ctx, material_id, "Acrylonitrile plant outage in Germany cuts European supply", "[1]",
                      domain="icis.com")
    backend = ReplayBatchBackend()
    with ctx.db.transaction() as conn:
        touched = local_events.group_private_articles(conn)
    triage.submit_pending(ctx.db, ctx.budget, backend)
    sent = json.dumps(list(backend.batches.values()), ensure_ascii=False)
    assert "CANARY" not in sent and not raw_contains_canary(sent)  # the private article was never triaged…
    assert "Acrylonitrile plant outage" in sent  # …the public one was
    with ctx.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM triage WHERE article_id = ?", (private,)).fetchone()[0] == 0
        assert conn.execute("SELECT status FROM articles WHERE id = ?", (public,)).fetchone()[0] == "new"
        (event_id,) = touched
        event = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        assert event["event_type"] == "industrial_outage" and event["event_status"] == "ongoing"
        assert not is_public(conn, event_id)
        assert event["confirmation"] == "confirmed" and event["lineages"] == 2  # two publishers, one event
        models = private_service.safe_models(conn, ctx.vault)
    with ctx.db.transaction() as conn:
        weighs = matching.refresh(conn, ctx.vault, models, NOW)
        links = records.read_links(conn, ctx.vault, material_id)
    assert event_id in weighs and links[event_id]["sites"] == ["beta"]  # matched on the Mac, from its own text
    with ctx.db.connect() as conn:
        assert event_id not in {e["id"] for e in assess.due_events(conn, Allowance(min_severity=0), weighs, NOW)}
    changed = dict(private_refresh.refresh(ctx.db, ctx.vault, NOW, models, verified=True, last_ok_cycle=None))
    personal = changed[material_id]
    assert personal.verdict.verdict in (POTENTIAL, ANTICIPATE) and event_id in personal.verdict.event_ids


def test_a_public_article_never_joins_a_private_event(ctx: AppContext) -> None:
    """Otherwise the private article would enter the analysis dossier of the public event."""
    material_id = with_my_chain(ctx)
    _article(ctx, material_id, "Explosion at CANARY-COMPANY-5K8M acrylonitrile plant stops production")
    with ctx.db.transaction() as conn:
        (private_event,) = local_events.group_private_articles(conn)
        found = grouping._find_event(conn, material_id, {
            "event_type": "industrial_outage", "matched_node_ids": [], "entities": [], "place": "unknown",
            "country_iso2": "unknown", "title_fr": "Explosion at CANARY-COMPANY-5K8M acrylonitrile plant stops "
                                                   "production"}, NOW)
    assert found != private_event


def test_whole_cycle_sends_nothing_found_only_through_my_chain(ctx: AppContext) -> None:
    material_id = with_my_chain(ctx, (80, 20))
    _article(ctx, material_id, "Strike at CANARY-COMPANY-5K8M: CANARY-CITY-9Q2X plant shut, deliveries stopped")
    replay = ReplayBatchBackend()
    ctx.llm_batch = lambda: replay
    cycle.process(ctx, NOW)
    prompts = json.dumps([req for batch in replay.batches.values() for req in batch], ensure_ascii=False)
    assert not raw_contains_canary(prompts) and "Strike at" not in prompts


def test_local_classification_never_uses_a_model() -> None:
    assert local_events.classify("Großbrand im Chemiepark", "Feuerwehr im Einsatz") == ("industrial_outage",
                                                                                        "ongoing")
    assert local_events.classify("Grève à l'usine", "La production est arrêtée")[0] == "labor_action"
    assert local_events.classify("Inondations dans la région", "")[0] == "extreme_weather"
    assert local_events.classify("Le groupe publie ses résultats", "Chiffre d'affaires en hausse") == ("other",
                                                                                                    "unclear")
