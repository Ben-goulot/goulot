"""The map's own AI budget and API key: 10 $ a month, counted in the map's base, on another workspace's key."""

from __future__ import annotations

import argparse
import logging
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient

from goulot import doctor
from goulot.alerts import weekly_health
from goulot.api.context import AppContext
from goulot.atlas import spend, store
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.llm import client as llm_client
from goulot.llm.budget import BUDGETS, Budget, CallRecord, raise_headroom, watch_mode
from goulot.llm.client import AtlasKeyMissing, build_atlas_client, secret_for_budget
from goulot.llm.pricing import Usage
from goulot.net.allowlist import Allowlist
from goulot.net.client import build_client
from goulot.pipeline import cycle
from goulot.security.clock import ManualClock
from goulot.security.secrets import MAP_KEY_NAME, get_secret, secrets_status, set_secret
from goulot.settings import REPO_ROOT, Settings
from goulot.updater import healthcheck
from tests.atlas_helpers import FIXTURE, atlas_db
from tests.conftest import MemoryKeyring, login

KEY = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKEFAKE-carte"
APP_KEY = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKEFAKE-veille"
AT = datetime(2026, 12, 21, 10, tzinfo=UTC)  # a Monday, 11:00 in Paris: the weekly point is due
SPEND = {"watch": (1.4, 6.5), "reconstruction": (0.0, 8.5)}
BUDGET_TABLES = ("settings", "audit_log", "llm_calls", "llm_batches")


def call(budget: str, cost_usd: float) -> CallRecord:
    return CallRecord(budget=budget, purpose="test", model="claude-sonnet-5-5", mode="batch", usage=Usage(),
                      cost_usd=cost_usd)


def map_base(settings: Settings, clock: ManualClock, cost_usd: float) -> Database:
    db = store.open_db(settings, create=True)
    Budget(db, clock).record(call("atlas", cost_usd))
    return db


def weekly_points(ctx: AppContext) -> list[str]:
    cycle.notify(ctx, AT, [], watch_mode(ctx.budget))
    with ctx.db.connect() as conn:
        return [r[0] for r in conn.execute("SELECT text FROM alerts WHERE kind = 'health_week'")]


def test_atlas_budget_cap_is_10_usd(tmp_path: Path, clock: ManualClock) -> None:
    assert BUDGETS == ("watch", "reconstruction", "dev", "atlas")
    assert Budget(atlas_db(tmp_path), clock).cap("atlas") == 10.0


def test_atlas_spend_not_in_mac_workspace_headroom(ctx: AppContext, tmp_path: Path, clock: ManualClock) -> None:
    before = raise_headroom(ctx.budget)
    map_budget = Budget(atlas_db(tmp_path), clock)
    map_budget.record(call("atlas", 9.0))
    assert map_budget.spent("atlas") == 9.0 and raise_headroom(ctx.budget) == before


def test_atlas_calls_use_server_workspace_key(monkeypatch: pytest.MonkeyPatch) -> None:
    assert secret_for_budget("atlas") == "anthropic_atlas"
    assert {secret_for_budget(b) for b in ("watch", "reconstruction", "dev")} == {"anthropic"}
    built: list[str] = []
    monkeypatch.setattr(llm_client, "build_anthropic_client", lambda key, allowlist: built.append(key))
    set_secret("anthropic", APP_KEY)  # never a fallback for the map
    with pytest.raises(AtlasKeyMissing) as missing:
        build_atlas_client(Allowlist(set()))
    assert str(missing.value) == "Clé de la carte absente : lancez « ./bin/goulot atlas set-key »" and not built
    set_secret("anthropic_atlas", KEY)
    build_atlas_client(Allowlist(set()))
    assert built == [KEY]


def test_map_calls_accept_the_atlas_budget_only(tmp_path: Path, clock: ManualClock) -> None:
    budget = Budget(atlas_db(tmp_path), clock)
    budget.record(call("atlas", 0.5))
    for other in ("watch", "reconstruction", "dev"):
        with pytest.raises(sqlite3.IntegrityError):
            budget.record(call(other, 0.5))
    assert budget.spent("atlas") == 0.5


def test_map_spend_never_written_in_the_app_base(ctx: AppContext, settings: Settings, clock: ManualClock) -> None:
    map_base(settings, clock, 2.0)
    with pytest.raises(sqlite3.IntegrityError):
        ctx.budget.record(call("atlas", 2.0))
    with ctx.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0] == 0


def test_map_budget_tables_have_the_app_columns(ctx: AppContext, tmp_path: Path) -> None:
    def columns(db: Database, table: str) -> list[tuple[object, ...]]:
        with db.connect() as conn:  # position, name, type, not null, default, primary key
            return [tuple(r) for r in conn.execute(f"PRAGMA table_info({table})")]

    map_db = atlas_db(tmp_path)
    for table in BUDGET_TABLES:
        assert columns(map_db, table) and columns(map_db, table) == columns(ctx.db, table), table
    with map_db.connect() as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'llm_calls_month'").fetchone()


def test_setup_never_asks_for_the_map_key(monkeypatch: pytest.MonkeyPatch) -> None:
    labels: list[str] = []

    def record(label: str) -> str:
        labels.append(label)
        return ""

    monkeypatch.setattr(cli, "_ask_secret", record)
    cli._setup_secrets(None)  # type: ignore[arg-type]  # settings only used to test a typed key
    assert labels and not any("goulot-carte" in label for label in labels)


def test_weekly_point_shows_map_spend(ctx: AppContext, settings: Settings, clock: ManualClock) -> None:
    with ctx.db.connect() as conn:
        alert = weekly_health.compose(conn, AT, {**SPEND, "atlas": (9.0, 10.0)})
    assert alert is not None
    assert "reconstructions 0,00 $ sur 8,50 $ ; carte mondiale 9,00 $ sur 10,00 $." in alert.text
    map_base(settings, clock, 1.25)
    [text] = weekly_points(ctx)
    assert "; carte mondiale 1,25 $ sur 10,00 $." in text


def test_month_spend_reads_without_writing(settings: Settings, clock: ManualClock, tmp_path: Path) -> None:
    assert spend.month_spend(settings, clock) is None and not settings.atlas_db_path.exists()
    older = tmp_path / "older"  # the base of a map that has no budget tables yet
    older.mkdir()
    for path in store.MIGRATIONS_DIR.glob("000[12]_*.sql"):
        shutil.copy(path, older)
    db = Database(settings.atlas_db_path)
    db.migrate(older)
    assert spend.month_spend(settings, clock) is None
    assert db.pending_migrations(store.MIGRATIONS_DIR) == [3, 4, 5, 8]
    map_base(settings, clock, 0.75)
    content = settings.atlas_db_path.read_bytes()
    assert spend.month_spend(settings, clock) == (0.75, 10.0)
    assert settings.atlas_db_path.read_bytes() == content


def test_set_key_stores_then_tests_the_key(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    typed = iter(["", KEY])
    tested: list[tuple[str, str]] = []

    def check(_: Settings, key: str, workspace: str = "goulot") -> None:
        assert get_secret("anthropic_atlas") == key  # stored before it is tried
        tested.append((key, workspace))

    monkeypatch.setattr(cli, "_ask_secret", lambda _: next(typed))
    monkeypatch.setattr(cli, "_test_anthropic", check)
    args = cli.build_parser().parse_args(["atlas", "set-key"])
    atlas_cli.cmd_atlas(settings, args)
    assert "Rien à enregistrer" in capsys.readouterr().out and not tested and get_secret("anthropic_atlas") is None
    atlas_cli.cmd_atlas(settings, args)
    out = capsys.readouterr().out
    assert "Enregistré (…arte)" in out and KEY not in out
    assert tested == [(KEY, "goulot-carte")]
    assert not settings.atlas_db_path.exists() and not settings.atlas_dir.exists()


def test_refused_map_key_names_its_workspace(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    def refusing(*_: object, **__: object) -> httpx2.Client:
        return build_client(Allowlist({"api.anthropic.com"}), transport=httpx2.MockTransport(lambda r: httpx2.Response(
            401, json={"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})))

    monkeypatch.setattr(llm_client, "build_client", refusing)
    cli._test_anthropic(settings, KEY, "goulot-carte")
    assert "clé refusée. Vérifiez-la dans la console Anthropic (espace « goulot-carte »)" in capsys.readouterr().out


def test_map_key_never_in_the_status() -> None:
    assert "anthropic_atlas" not in secrets_status() and secrets_status()["anthropic"] == "absent"
    set_secret("anthropic_atlas", KEY)
    assert "anthropic_atlas" not in secrets_status()


def test_the_app_never_reads_the_map_key(settings: Settings, ctx: AppContext, client: TestClient, tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch, fake_keyring: MemoryKeyring,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    """A keychain prompt for a key the app does not use could get an update refused."""
    set_secret("anthropic", APP_KEY)
    read = fake_keyring.get_password

    def refusing(service: str, username: str) -> str | None:
        assert username != MAP_KEY_NAME, "the map's key was read"
        return read(service, username)

    monkeypatch.setattr(fake_keyring, "get_password", refusing)
    home = tmp_path / "copy"
    Database(home / "data" / "goulot.sqlite").migrate()
    assert healthcheck._app_answers(home, settings.port) == len(healthcheck.ROUTES)
    login(client, ctx)
    assert client.get("/api/settings/secrets").status_code == 200
    report = client.get("/api/security/report")
    assert report.status_code == 200
    [line] = [i for i in report.json()["items"] if i["label"] == "Secrets du trousseau"]
    assert line["detail"] == "1 secret enregistré, clé Anthropic présente"
    assert doctor.run_checks(settings)


# --- the installed app leaves the map's commands to the working copy ----------------------------------------
def atlas_commands() -> list[list[str]]:
    """One command line per action of the parser itself, so that a new action cannot be forgotten."""
    def subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
        [found] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        return found.choices

    lines = []
    for name, parser in subparsers(subparsers(cli.build_parser())["atlas"]).items():
        required = [part for a in parser._actions if a.required for part in (a.option_strings[0], next(iter(a.choices)))]
        lines.append(["atlas", name, *required])
    return lines


@pytest.mark.parametrize("command", atlas_commands(), ids=lambda c: c[1])
def test_installed_app_refuses_the_maps_commands(command: list[str], settings: Settings, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    store.open_db(settings, create=True)
    settings.atlas_dir.mkdir(parents=True)
    (settings.atlas_dir / "produits.yaml").write_bytes(FIXTURE.read_bytes())

    def files() -> dict[Path, tuple[int, bytes]]:
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}

    before = files()
    opened: list[object] = []

    def no_base(*args: object, **_: object) -> None:
        opened.append(args)
        raise AssertionError("a base was opened")

    monkeypatch.setattr("goulot.cli.updates.is_workcopy", lambda: False)
    monkeypatch.setattr(sqlite3, "connect", no_base)
    with pytest.raises(SystemExit) as refused:
        atlas_cli.cmd_atlas(settings, cli.build_parser().parse_args(command))
    assert str(refused.value) == ("Commande de la copie de travail : lancez-la avec « ./bin/goulot » depuis "
                                  "~/Projects/goulot.")
    assert not opened and files() == before


def test_notify_survives_an_unreadable_map_base(ctx: AppContext, settings: Settings,
                                                caplog: pytest.LogCaptureFixture) -> None:
    settings.atlas_db_path.parent.mkdir(parents=True, exist_ok=True)
    settings.atlas_db_path.write_text("this is not a database, and long enough to be read as one " * 20)
    with caplog.at_level(logging.WARNING):
        [text] = weekly_points(ctx)
    assert "Dépense IA du mois" in text and "carte mondiale" not in text
    assert "DatabaseError" in caplog.text


def test_server_does_not_load_the_map() -> None:
    """An error in the map's growing package must never stop `goulot start`."""
    code = "import sys, goulot.server; print('goulot.atlas.store' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,  # noqa: S603
                         cwd=REPO_ROOT)
    assert out.stdout.strip() == "False"


def test_nothing_is_written_through_the_app_view_of_the_map(settings: Settings, clock: ManualClock) -> None:
    map_base(settings, clock, 0.75)
    content = settings.atlas_db_path.read_bytes()
    db = spend._ReadOnly(settings.atlas_db_path)
    with pytest.raises(sqlite3.OperationalError), db.transaction() as conn:
        conn.execute("INSERT INTO settings (key, value, updated_at) VALUES ('x', 'y', 'z')")
    assert settings.atlas_db_path.read_bytes() == content
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key = 'x'").fetchone()[0] == 0
