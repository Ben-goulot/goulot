"""The world map is private: its data never enter the public repository, its tables never enter the app's base."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from goulot.api.context import AppContext
from goulot.atlas import research, store
from goulot.db.connection import set_setting
from goulot.llm.batch import ReplayBatchBackend
from goulot.net.allowlist import load_allowlist
from goulot.settings import CONFIG_DIR, REPO_ROOT, Settings
from tests.atlas_helpers import NOW
from tests.private_fixtures import CANARIES, raw_contains_canary, with_my_chain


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
    assert store.map_allowlist().hosts == {"data.epa.gov", "data-donnees.az.ec.gc.ca", "data.gov.au", "ec.europa.eu",
                                           "api.census.gov"}
    assert not store.map_allowlist().allows("api.anthropic.com")
    listed = {**store.atlas_config(), "sources": [{"id": "x", "hosts": ["map-only.example"]}]}
    monkeypatch.setattr(store, "atlas_config", lambda: listed)
    assert store.map_allowlist().hosts == {"map-only.example"}
    assert not load_allowlist(CONFIG_DIR).allows("map-only.example")


def test_atlas_prompts_never_contain_private_canaries(ctx: AppContext, settings: Settings,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Materials, Ma chaîne and settings live in the app's base, which the map's commands never open."""
    from goulot.cli import atlas as atlas_cli
    from goulot.cli import atlas_next
    from goulot.cli import main as cli
    from tests.test_atlas_research import prepare, put_report

    with_my_chain(ctx)
    material, setting = "CANARI-MATIERE-7f3a", "CANARI-REGLAGE-9c1b"
    with ctx.db.transaction() as conn:
        set_setting(conn, "alert_channel", setting)
        conn.execute("INSERT INTO materials (id, name, cas, status, created_at, updated_at) VALUES "
                     "('m-canari', ?, '50-00-0', 'draft', ?, ?)", (material, store.timestamp(NOW), store.timestamp(NOW)))
    private = [material, setting, *CANARIES]
    prepare(settings)
    put_report(settings)
    backend = ReplayBatchBackend()
    monkeypatch.setattr(atlas_next, "_batch_backend", lambda _: backend)
    monkeypatch.setattr("builtins.input", lambda _: "o")
    for action in (["next"], ["export"]):
        atlas_cli.cmd_atlas(settings, cli.build_parser().parse_args(["atlas", *action]))
    [[(_, params)]] = backend.batches.values()
    written = [p.read_text(encoding="utf-8") for p in settings.atlas_dir.rglob("*") if p.is_file()]
    assert len(written) > 3
    for text in (json.dumps(params, ensure_ascii=False), research.load_brief_template(), *written):
        assert not [c for c in private if c in text]
        assert not raw_contains_canary(text)
