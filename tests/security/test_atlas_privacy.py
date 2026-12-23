"""The world map is private: its data never enter the public repository, its tables never enter the app's base."""

from __future__ import annotations

import shutil
import subprocess

from goulot.settings import REPO_ROOT


def test_private_folder_never_tracked() -> None:
    git = shutil.which("git")
    assert git
    out = subprocess.run([git, "-C", str(REPO_ROOT), "ls-files", "prive"],  # noqa: S603
                         capture_output=True, text=True, check=True)
    assert out.stdout == ""
    assert "prive/" in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_map_tables_never_in_the_app_base() -> None:
    for path in sorted((REPO_ROOT / "goulot" / "db" / "migrations").glob("*.sql")):
        assert "atlas_" not in path.read_text(encoding="utf-8"), path.name
