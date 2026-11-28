"""Articles found only through Ma chaîne, judged on the Mac without AI (audit 2026-11, S-02, option a).

An article that only a rule of Ma chaîne found (no public rule hit: `rules_hit` is empty) would tell Anthropic which
small company or town matters to the user. It is never sent to the triage nor to an analysis. The code turns it into
a private event instead:
- its type and status come from words of the article (fire, strike, flood…), never from a model;
- it joins a private event of the same material within 7 days when the titles are close, never a public event, and
  a public article never joins it (grouping._find_event);
- its corroboration is computed as for any event, from the reliability of its articles' publishers.
Its link to the sites of Ma chaîne is then found by the local matching (goulot/private/matching.py), from the
article's own text. Such an event never enters `public_events`, so it never reaches the AI, the market verdict or
any public screen: it weighs only in the personal verdict, by the exposure of the user's paths.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime

from goulot.collect.base import fold
from goulot.collect.rules import disrupted, headline_only
from goulot.db.connection import utcnow
from goulot.pipeline import grouping

MAX_PER_CYCLE = 500
SEVERITY_HINT = 1  # unknown without a reading: the personal verdict weighs it by the user's exposure only
SUMMARY_MAX = 600

# Folded stems → event type, first match wins. English, French, German, Spanish, Italian, Dutch.
TYPE_STEMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("labor_action", ("strike", "walkout", "greve", "streik", "huelga", "sciopero", "staking")),
    ("natural_disaster", ("earthquake", "quake", "seisme", "erdbeben", "terremoto", "tsunami", "landslide",
                          "glissement de terrain", "eruption")),
    ("extreme_weather", ("flood", "inondation", "hochwasser", "uberschwemmung", "inundacion", "alluvione",
                         "hurricane", "ouragan", "typhoon", "cyclone", "storm", "tempete", "sturm", "tormenta",
                         "freeze", "blizzard", "drought", "secheresse")),
    ("infrastructure_failure", ("blackout", "power cut", "power outage", "coupure de courant", "stromausfall",
                                "pipeline rupture", "bridge collapse")),
    ("cyber_incident", ("cyberattack", "cyber attack", "ransomware", "cyberattaque", "hackerangriff")),
    ("industrial_outage", ("explosion", "explos", "fire", "blaze", "incendie", "brand", "incendio", "leak",
                           "fuite", "shutdown", "shut down", "outage", "force majeure", "halt", "arret",
                           "stillstand", "panne", "accident", "unfall", "evacuat")),
    ("regulatory_change", ("permit", "permis", "licence", "license", "inspection", "genehmigung", "ban ",
                           "interdiction")),
)


def classify(title: str, excerpt: str) -> tuple[str, str]:
    """(event_type, event_status) from the words of the article; « other » and « unclear » when nothing says."""
    text = fold(f"{title} {excerpt}")
    for event_type, stems in TYPE_STEMS:
        if any(re.search(r"(?<![a-z0-9])" + re.escape(s), text) for s in stems):
            return event_type, "ongoing" if disrupted(text) else "unclear"
    return "other", "unclear"


def _find_private_event(conn: sqlite3.Connection, material_id: str, title: str, event_type: str,
                        seen: datetime) -> str | None:
    since = (seen - grouping.WINDOW).isoformat(timespec="seconds")
    family = grouping._family(event_type)
    best, best_score = None, 0.0
    for e in conn.execute("SELECT id, title, event_type FROM events WHERE material_id = ? AND origin IN ('news', "
                          "'policy') AND last_seen_at >= ? AND id NOT IN (SELECT id FROM public_events)",
                          (material_id, since)):
        score = grouping._similar(title, e["title"])
        same_kind = e["event_type"] in family or "other" in (event_type, e["event_type"])
        if score >= grouping.TITLE_SIMILARITY and same_kind and score > best_score:
            best, best_score = e["id"], score
    return best


def group_private_articles(conn: sqlite3.Connection) -> list[str]:
    """Turn the new articles found only through Ma chaîne into private events; returns the events touched."""
    touched: list[str] = []
    rows = conn.execute("SELECT * FROM articles WHERE status = 'new' AND kind IN ('news', 'policy') "
                        "AND rules_hit = '[]' ORDER BY first_seen_at, id LIMIT ?", (MAX_PER_CYCLE,)).fetchall()
    for a in rows:
        if a["kind"] == "news" and headline_only(a["title"], a["excerpt"]):
            conn.execute("UPDATE articles SET status = 'irrelevant' WHERE id = ?", (a["id"],))
            continue
        event_type, status = classify(a["title"], a["excerpt"])
        seen = datetime.fromisoformat(a["first_seen_at"])
        grouped = False
        for material_id in json.loads(a["materials"]):
            m = conn.execute("SELECT status FROM materials WHERE id = ?", (material_id,)).fetchone()
            if m is None or m["status"] != "validated":
                continue
            event_id = _find_private_event(conn, material_id, a["title"], event_type, seen)
            now = utcnow()
            if event_id is None:
                event_id = grouping._event_id(conn, seen.strftime("%Y-%m-%d"))
                conn.execute(
                    "INSERT INTO events (id, material_id, event_type, event_status, origin, title, summary, place, "
                    "country_iso2, first_seen_at, last_seen_at, confirmation, severity_hint, future_dates, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, '', 'unknown', ?, ?, 'early_signal', ?, '[]', ?)",
                    (event_id, material_id, event_type, status, a["kind"], a["title"],
                     (a["excerpt"] or "")[:SUMMARY_MAX], a["first_seen_at"], a["first_seen_at"], SEVERITY_HINT,
                     now))
            else:
                conn.execute("UPDATE events SET last_seen_at = MAX(last_seen_at, ?), updated_at = ? WHERE id = ?",
                             (a["first_seen_at"], now, event_id))
            conn.execute("INSERT OR IGNORE INTO event_articles (event_id, article_id, lineage_key, reliability) "
                         "VALUES (?, ?, '', 0)", (event_id, a["id"]))
            grouped = True
            if event_id not in touched:
                touched.append(event_id)
        conn.execute("UPDATE articles SET status = ? WHERE id = ?", ("grouped" if grouped else "irrelevant",
                                                                     a["id"]))
    for event_id in touched:
        grouping.refresh_corroboration(conn, event_id)
    return touched
