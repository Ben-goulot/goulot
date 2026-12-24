"""The map's AI spend of the month, as the installed app reads it for its weekly point.

On its own, without the rest of `goulot.atlas`: that package keeps growing, and an error in it must never stop
`goulot start`."""

from __future__ import annotations

import logging
import sqlite3

from goulot.db.connection import Database
from goulot.llm.budget import Budget
from goulot.security.clock import Clock
from goulot.settings import Settings

log = logging.getLogger("goulot.atlas")


class _ReadOnly(Database):
    """The map's base as the app reads it: the installed app and the working copy that owns the base may differ in
    version, so nothing is created, migrated or written, not even the permissions of the files."""

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def fix_permissions(self) -> None:
        pass


def month_spend(settings: Settings, clock: Clock) -> tuple[float, float] | None:
    """(spent, cap) of the map's AI budget this month; None without a map, a budget table or a readable base."""
    try:
        if not settings.atlas_db_path.exists():
            return None
        db = _ReadOnly(settings.atlas_db_path)
        with db.connect() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'llm_calls'").fetchone():
                return None
        budget = Budget(db, clock)
        return budget.spent("atlas"), budget.cap("atlas")
    except (sqlite3.Error, OSError, ValueError) as exc:
        log.warning("map base unreadable: %s", type(exc).__name__)
        return None
