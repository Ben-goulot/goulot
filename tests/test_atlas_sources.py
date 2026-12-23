"""`goulot dev check-sources --only carte`: the map's candidate sources, asked from the user's Mac only."""

from __future__ import annotations

import argparse
import functools
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
import pytest

from goulot.cli import check_sources, dev
from goulot.net.allowlist import Allowlist, load_allowlist
from goulot.net.client import build_client
from goulot.net.transport import MAX_RESPONSE_BYTES, AllowlistTransport
from goulot.settings import CONFIG_DIR, Settings
from tests.security.test_outbound import PUBLIC_IP, FakeBackend, http_response

TODAY = date(2026, 12, 23)


def test_map_targets_are_public_and_named_carte() -> None:
    found = check_sources.map_targets()
    names = [name for name, _ in found]
    assert len(found) == 21 and len(set(names)) == 21
    assert all(name.startswith("carte_") for name in names)
    for _, url in found:
        assert url.startswith("https://")
        assert not any(word in url for word in ("api_key", "key=", "token", "@")), url


def test_map_hosts_stay_out_of_the_watch() -> None:
    watch = load_allowlist(CONFIG_DIR)
    for host in ("discodata.eea.europa.eu", "air.discomap.eea.europa.eu", "data.gov.au", "data-donnees.az.ec.gc.ca",
                 "agsi.gie.eu", "aegis.acer.europa.eu", "services7.arcgis.com"):
        assert not watch.allows(host), host
        assert host not in check_sources.EXTRA_HOSTS


def test_only_carte_asks_the_map_sources_and_nothing_else(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                          tmp_path: Path) -> None:
    asked: list[str] = []

    def simulated(allowlist: Allowlist, **_: object) -> httpx2.Client:
        def handler(request: httpx2.Request) -> httpx2.Response:
            assert allowlist.allows(request.url.host), request.url.host
            asked.append(request.url.host)
            return httpx2.Response(200, content=b"{}")

        return build_client(allowlist, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(check_sources, "build_client", simulated)
    monkeypatch.setattr(check_sources, "SAMPLES", tmp_path / "samples")
    report = check_sources.run(settings, TODAY, only="carte")
    wanted = check_sources.map_targets()
    assert [(e["name"], e["url"]) for e in report] == wanted
    assert asked == [urlsplit(url).hostname for _, url in wanted]
    assert len(list((tmp_path / "samples").glob("*.bin"))) == len(wanted)


@pytest.mark.parametrize(("only", "probes"), [("carte", []), ("carte_eia", []), ("tceq", ["registry"]),
                                              ("piste", ["candidate", "registry"])])
def test_dev_check_sources_only_carte_skips_the_other_probes(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                             only: str, probes: list[str]) -> None:
    called: list[str] = []
    monkeypatch.setattr(check_sources, "run", lambda *_, **__: [])
    monkeypatch.setattr(check_sources, "candidate_probe", lambda _: called.append("candidate") or [])
    monkeypatch.setattr(check_sources, "registry_probe", lambda _: called.append("registry") or [])
    dev.cmd_dev(settings, argparse.Namespace(dev_action="check-sources", only=only))
    assert called == probes


def test_large_answer_fits_the_transport(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                         tmp_path: Path) -> None:
    """The real transport and its limits, over a simulated connection."""
    body = b"x" * (MAX_RESPONSE_BYTES + 1024 * 1024)
    monkeypatch.setattr(check_sources, "AllowlistTransport", functools.partial(
        AllowlistTransport, resolver=lambda host, port: [PUBLIC_IP],
        inner_backend=FakeBackend({PUBLIC_IP: http_response(body)})), raising=False)
    monkeypatch.setattr(check_sources, "SAMPLES", tmp_path)
    [large] = check_sources.run(settings, TODAY, only="carte_inrp_positions")
    assert large.get("bytes") == len(body), large
    [small] = check_sources.run(settings, TODAY, only="carte_inrp_notice")
    assert str(small.get("error")).startswith("ResponseTooLarge"), small
