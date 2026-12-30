"""A temporary file that vanishes is not an error (30 December 2026).

SQLite removes its -wal and -shm files when the last connection closes. A permission fix that checked for the file
and then changed it could find it gone in between, and report « Erreur interne » after a write that had succeeded.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from goulot.db.connection import Database
from goulot.security.fs import make_private


def test_make_private_ignores_a_file_that_vanished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "goulot.sqlite-wal"
    monkeypatch.setattr(Path, "exists", lambda self: True)
    make_private(missing)  # no error: the file is not there


def test_a_write_is_not_reported_as_failed_when_a_temporary_file_vanishes(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(tmp_path / "goulot.sqlite")
    with db.transaction() as conn:
        conn.execute("CREATE TABLE notes (text TEXT NOT NULL)")
    wal = tmp_path / "goulot.sqlite-wal"
    wal.write_bytes(b"")  # present when the permissions are checked, gone when they are changed

    real_chmod = os.chmod

    def vanishing_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        if str(path).endswith("-wal"):
            if os.path.exists(path):
                os.remove(path)
            raise FileNotFoundError(path)
        real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", vanishing_chmod)
    with db.transaction() as conn:
        conn.execute("INSERT INTO notes (text) VALUES ('kept')")

    with db.connect() as conn:
        assert conn.execute("SELECT text FROM notes").fetchall()[0][0] == "kept"
