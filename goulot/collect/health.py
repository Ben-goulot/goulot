"""Health of the watch sources (design of 13 December 2026, step 0).

The state of each source and the share of successful passes, computed from the recorded runs (`collect_runs`,
`cycles`) and `config/sources.yaml`: no AI, no private data. Read by the Monday health point
(`goulot/alerts/weekly_health.py`) and the « Santé de la veille » panel; a source is named there by its readable
`name`, never by its id.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from goulot.collect.base import enabled, load_sources
from goulot.collect.runner import MISSING_KEY

SILENT_LIMIT = timedelta(hours=24)  # of failures in a row, counted from the first one
SILENT_FAILURES = 3
WATCH_WINDOW = timedelta(days=30)  # a source not run for 30 days is no longer part of the watch

# The families of config/sources.yaml with their French labels, in display order.
FAMILY_LABELS: dict[str, str] = {
    "news": "Agrégateurs d'actualité",
    "media": "Presse",
    "policy": "Décisions publiques",
    "hazard": "Aléas naturels",
    "logistics": "Transport et logistique",
    "energy": "Énergie",
    "registry": "Registres officiels",
    "price": "Prix",
    "history": "Historique des prix",
    "reference": "Référentiels",
    "map": "Carte",
}

SourceState = Literal["ok", "retrying", "silent", "missing_key"]


@dataclass(frozen=True)
class SourceHealth:
    id: str
    name: str
    family: str
    state: SourceState
    since: datetime | None  # silent: since when; ok and retrying: last success; missing_key: None
    last_ok: datetime | None

    @property
    def answering(self) -> bool:
        """A source that works, even if its last try failed: nothing to repair."""
        return self.state in ("ok", "retrying")


def is_silent(conn: sqlite3.Connection, source: str, last_ok: str | None, at: datetime) -> bool:
    """Silent: the source failed every time it was tried for 24 hours, at least SILENT_FAILURES times. The clock
    starts at its first failure, not at its last success: a Mac switched off for a day, whose first attempt on
    waking fails (network not back yet), is not a silent source (22 November 2026)."""
    first, count = conn.execute(
        "SELECT MIN(started_at), COUNT(*) FROM collect_runs WHERE source = ? AND ok = 0 AND started_at > ? "
        "AND error NOT LIKE ?", (source, last_ok or "", "%" + MISSING_KEY)).fetchone()
    return bool(first) and count >= SILENT_FAILURES and at - datetime.fromisoformat(first) > SILENT_LIMIT


def _when(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def source_health(conn: sqlite3.Connection, at: datetime) -> list[SourceHealth]:
    """Every source of the watch: run at least once in the last 30 days, still in the config and enabled. Its state
    comes from its most recent run. Sorted by family (display order), then by name."""
    config = load_sources()
    out = []
    for r in conn.execute(
            "SELECT source, MIN(started_at) AS first_run, MAX(CASE WHEN ok = 1 THEN started_at END) AS last_ok "
            "FROM collect_runs GROUP BY source HAVING MAX(started_at) > ?",
            ((at - WATCH_WINDOW).astimezone(UTC).isoformat(),)).fetchall():
        sid = str(r["source"])
        if sid not in config or not enabled(sid):
            continue
        last = conn.execute("SELECT ok, error FROM collect_runs WHERE source = ? ORDER BY started_at DESC, id DESC "
                            "LIMIT 1", (sid,)).fetchone()
        last_ok = _when(r["last_ok"])
        state: SourceState
        since: datetime | None
        if not last["ok"] and str(last["error"]).endswith(MISSING_KEY):
            state, since = "missing_key", None
        elif is_silent(conn, sid, r["last_ok"], at):
            state, since = "silent", last_ok or _when(r["first_run"])  # never answered: since its first failure
        else:
            state, since = ("ok" if last["ok"] else "retrying"), last_ok
        out.append(SourceHealth(sid, str(config[sid]["name"]), str(config[sid]["family"]), state, since, last_ok))
    order = {family: i for i, family in enumerate(FAMILY_LABELS)}
    return sorted(out, key=lambda s: (order.get(s.family, len(order)), s.name.casefold()))


def cycle_rate(conn: sqlite3.Connection, start: datetime, end: datetime) -> tuple[int, int]:
    """(successful passes, passes run) among the cycles started in [start, end)."""
    ok, total = conn.execute(
        "SELECT COALESCE(SUM(ok), 0), COUNT(*) FROM cycles WHERE started_at >= ? AND started_at < ?",
        (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat())).fetchone()
    return int(ok), int(total)
