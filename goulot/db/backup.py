"""Daily backups with SQLite's backup API; 7 kept of each label. Private data stays encrypted in them, and the master
key is never in the database (docs/SECURITY.md, files and data)."""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from goulot.db.connection import Database
from goulot.security.fs import ensure_private_dir, make_private, touch_private
from goulot.settings import BACKUPS_KEPT

PREFIX = "goulot-"
SUFFIX = ".sqlite"


class CopyTooSlow(Exception):
    """The copy did not finish within its time limit."""


class DamagedCopy(Exception):
    """The copy fails SQLite's check, or lacks the table it is kept for."""


def backup(db: Database, backup_dir: Path, keep: int = BACKUPS_KEPT, label: str = "daily", *,
           timeout_s: float | None = None, check_table: str | None = None) -> Path:
    """A copy of `db`, rotated among those of its label. With `timeout_s`, gives up on a source that stays locked
    (SQLite retries without end). With `check_table`, a damaged or emptied copy is refused: it must never push a
    good one out."""
    ensure_private_dir(backup_dir)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    target = backup_dir / f"{PREFIX}{label}-{stamp}{SUFFIX}"
    touch_private(target)
    deadline = None if timeout_s is None else time.monotonic() + timeout_s

    def give_up(*_: int) -> None:  # called after each step of the copy, a locked source included
        if deadline is not None and time.monotonic() > deadline:
            raise CopyTooSlow

    try:
        with db.connect() as src:
            dst = sqlite3.connect(target)
            try:
                src.backup(dst, progress=give_up)
                dst.execute("PRAGMA journal_mode = DELETE")
                if check_table is not None:
                    _check(dst, check_table)
            finally:
                dst.close()
    except BaseException:
        target.unlink(missing_ok=True)  # an empty or partial copy must never push a good one out
        raise
    make_private(target)
    rotate(backup_dir, keep, label)
    return target


def _check(conn: sqlite3.Connection, table: str) -> None:
    if (conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
            or not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()):
        raise DamagedCopy


def list_backups(backup_dir: Path, label: str = "daily") -> list[Path]:
    if not backup_dir.exists():
        return []
    return sorted(backup_dir.glob(f"{PREFIX}{label}-*{SUFFIX}"))


def rotate(backup_dir: Path, keep: int, label: str = "daily") -> None:
    for old in list_backups(backup_dir, label)[:-keep]:
        old.unlink()


def last_backup_age(backup_dir: Path, now: float, label: str = "daily") -> float | None:
    backups = list_backups(backup_dir, label)
    if not backups:
        return None
    return now - backups[-1].stat().st_mtime
