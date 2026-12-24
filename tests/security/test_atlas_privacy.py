"""The world map is private: its data never enter the public repository, its tables never enter the app's base."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from goulot.atlas import store
from goulot.net.allowlist import load_allowlist
from goulot.settings import CONFIG_DIR, REPO_ROOT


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


def test_map_hosts_never_enter_the_watch_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """The map's sites are open to its commands only (config/atlas.yaml), never to the watch of every user."""
    assert store.map_allowlist().hosts == {"data.epa.gov", "data-donnees.az.ec.gc.ca", "data.gov.au"}
    assert not store.map_allowlist().allows("api.anthropic.com")
    listed = {**store.atlas_config(), "sources": [{"id": "x", "hosts": ["map-only.example"]}]}
    monkeypatch.setattr(store, "atlas_config", lambda: listed)
    assert store.map_allowlist().hosts == {"map-only.example"}
    assert not load_allowlist(CONFIG_DIR).allows("map-only.example")
