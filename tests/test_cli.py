"""CLI behaviour that does not need a real Terminal: alert setup and `open --print`."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx2
import pytest

from goulot.cli import main as cli
from goulot.db.connection import Database, get_setting, set_setting
from goulot.net.allowlist import Allowlist
from goulot.net.client import build_client
from goulot.prices import sources
from goulot.security.secrets import get_secret, set_secret
from goulot.settings import Settings
from tests.test_prices import census_page

TOKEN = "123456789:AAFakeTelegramTokenForTestsOnly_abcdefghij"


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "goulot.db")
    database.migrate()
    return database


def _answers(monkeypatch: pytest.MonkeyPatch, typed: list[str], hidden: list[str]) -> None:
    typed_it: Iterator[str] = iter(typed)
    hidden_it: Iterator[str] = iter(hidden)
    monkeypatch.setattr("builtins.input", lambda _="": next(typed_it))
    monkeypatch.setattr("getpass.getpass", lambda _="": next(hidden_it))


def test_setup_keeps_existing_telegram_token(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    set_secret("telegram_bot", TOKEN)
    with db.transaction() as conn:
        set_setting(conn, "telegram_chat_id", "42")
    _answers(monkeypatch, ["t", "", ""], [])  # Telegram, keep chat id, do not replace the token
    cli._setup_alerts(db)
    assert get_secret("telegram_bot") == TOKEN
    with db.connect() as conn:
        assert get_setting(conn, "alert_channel") == "telegram"
        assert get_setting(conn, "telegram_chat_id") == "42"


def test_setup_asks_telegram_token_when_absent(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, ["t", "42"], [TOKEN])
    cli._setup_alerts(db)
    assert get_secret("telegram_bot") == TOKEN


def test_setup_secrets_skips_alert_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    labels: list[str] = []

    def record(label: str) -> str:
        labels.append(label)
        return ""

    monkeypatch.setattr(cli, "_ask_secret", record)
    cli._setup_secrets(None)  # type: ignore[arg-type]  # settings only used to test a typed key
    assert labels
    assert not any("Telegram" in label or "SMTP" in label for label in labels)


def test_open_print_does_not_launch_browser(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    cli._open_url("http://localhost:8742/auth#t=abc", print_only=True)
    assert not opened
    assert "http://localhost:8742/auth#t=abc" in capsys.readouterr().out
    cli._open_url("http://localhost:8742/auth#t=def")
    assert opened == ["http://localhost:8742/auth#t=def"]


def test_open_and_add_passkey_accept_print() -> None:
    parser = cli.build_parser()
    assert parser.parse_args(["open", "--print"]).print_only
    assert not parser.parse_args(["open"]).print_only
    assert parser.parse_args(["vault", "add-passkey", "--print"]).print_only


def test_setup_tests_a_price_key_and_never_prints_it(monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
    key = "FAKE" + "k" * 36
    answers = iter([key])

    def ask(label: str) -> str:
        return next(answers) if label.startswith("Clé EIA") else ""

    def refusing(*_: object, **__: object) -> httpx2.Client:
        return build_client(Allowlist(set()), transport=httpx2.MockTransport(lambda r: httpx2.Response(
            403, json={"code": "API_KEY_INVALID", "message": f"invalid api_key {key}"})))

    monkeypatch.setattr(cli, "_ask_secret", ask)
    monkeypatch.setattr("goulot.net.client.build_client", refusing)
    monkeypatch.setattr("goulot.net.allowlist.load_allowlist", lambda *_: Allowlist(set()))
    cli._setup_secrets(Settings())
    out = capsys.readouterr().out
    assert "clé refusée ou inactive" in out and "40 caractères" in out
    assert "API_KEY" not in out and "invalid" not in out  # none of the service's own words
    assert key not in out and get_secret("eia") == key  # kept, so that the user can fix it by typing it again


def _tried(settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str,
           handler: Callable[[httpx2.Request], httpx2.Response]) -> str:
    """What `goulot setup` says of a price key the service answers with `handler`."""
    service = build_client(Allowlist(set()), transport=httpx2.MockTransport(handler))
    monkeypatch.setattr("goulot.net.client.build_client", lambda *_, **__: service)
    monkeypatch.setattr("goulot.net.allowlist.load_allowlist", lambda *_: Allowlist(set()))
    monkeypatch.setattr(sources, "CENSUS_RETRY_PAUSE_S", 0.0)
    key = "FAKE" + "k" * 36
    cli._test_price_key(settings, name, key)
    out = capsys.readouterr().out
    assert key not in out
    return out


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("Nobody there", request=request)


def test_setup_does_not_blame_the_key_for_a_refused_request(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                            capsys: pytest.CaptureFixture[str]) -> None:
    """The EIA's firewall may refuse a request whose key its gateway has accepted."""
    page = "<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD></HTML>"
    out = _tried(settings, monkeypatch, capsys, "eia", lambda r: httpx2.Response(403, text=page))
    assert "(refus du service (HTTP 403))" in out and "la clé n'est pas en cause" in out
    assert "Access Denied" not in out and "refusée ou inactive" not in out


@pytest.mark.parametrize(("name", "handler", "why"), [
    ("eia", lambda r: httpx2.Response(500, text="Server Error"), "refus du service (HTTP 500)"),
    ("eia", lambda r: httpx2.Response(200, text="Surprise"), "réponse illisible"),
    ("eia", lambda r: httpx2.Response(200, json=["Surprise"]), "réponse illisible"),
    ("eia", _unreachable, "service injoignable"),
    ("census", lambda r: httpx2.Response(500, text="Server Error"), "refus du service (HTTP 500)"),
    ("census", lambda r: httpx2.Response(403, text="Access Denied"), "refus du service (HTTP 403)"),
    ("census", lambda r: httpx2.Response(200, text="Surprise"), "réponse illisible"),
    ("census", _unreachable, "service injoignable"),
])
def test_setup_says_a_price_key_it_could_not_try(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str], name: str,
                                                 handler: Callable[[httpx2.Request], httpx2.Response],
                                                 why: str) -> None:
    out = _tried(settings, monkeypatch, capsys, name, handler)
    assert f"({why})" in out and "la clé n'a pas pu être essayée" in out and "elle est enregistrée" in out
    assert "refusée" not in out and "n'est pas en cause" not in out
    assert not any(word in out for word in ("Server", "Surprise", "Denied", "Nobody", "ConnectError"))


@pytest.mark.parametrize("title", ["Invalid Key", "Missing Key"])
def test_setup_says_a_census_key_is_refused_in_french_only(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                           capsys: pytest.CaptureFixture[str], title: str) -> None:
    out = _tried(settings, monkeypatch, capsys, "census", lambda r: census_page(title))
    assert "Test : clé refusée ou inactive. Longueur saisie : 40 caractères." in out
    assert "refused" not in out and "missing" not in out


def test_other_commands_run_without_the_map(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    """An import error in the world map must never break the app's own commands."""
    Database(settings.db_path).migrate()
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setitem(sys.modules, "goulot.cli.atlas", None)  # importing it now raises ImportError
    cli.main(["backup"])
    assert "Sauvegarde écrite" in capsys.readouterr().out


STEP_2_END = "dans l'espace de travail « goulot » et lancez « goulot setup ».\n"
MAP_KEY_STEP = ("   Révoquez aussi celle de la carte mondiale (espace « goulot-carte »), créez-en une nouvelle au même "
                "endroit\n   et lancez « ./bin/goulot atlas set-key ».\n")


def _panic(settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> str:
    monkeypatch.setattr("goulot.updater.system.stop_agents", lambda: [])  # never the real launch agents
    cli.cmd_panic(settings, argparse.Namespace())
    return capsys.readouterr().out


def test_panic_without_a_map_names_the_app_key_only(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    out = _panic(settings, monkeypatch, capsys)
    assert STEP_2_END + "3. Si vous en avez un" in out and "goulot-carte" not in out


def test_panic_with_a_map_also_names_the_map_key(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    settings.atlas_db_path.parent.mkdir(parents=True)
    settings.atlas_db_path.touch()
    out = _panic(settings, monkeypatch, capsys)
    assert STEP_2_END + MAP_KEY_STEP + "3. Si vous en avez un" in out
