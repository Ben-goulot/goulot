"""Research reports of the map: a rebuilt map is the same map, and no report is paid or lost in silence."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from goulot.atlas import research, research_import, structuring
from goulot.atlas.units import parse_unit
from goulot.cli import atlas_next
from goulot.db.connection import Database
from goulot.llm.batch import MapBatchBackend, ReplayBatchBackend
from goulot.llm.budget import Budget, CallRecord
from goulot.llm.client import make_anthropic_client
from goulot.llm.pricing import Usage
from goulot.net.allowlist import load_allowlist
from goulot.net.client import build_client
from goulot.security.clock import SystemClock
from goulot.settings import Settings
from tests.atlas_helpers import NOW, add_test_capacity, add_test_site
from tests.test_atlas_research import (
    REPORT,
    REPORT_NAME,
    TABLE,
    TODAY,
    briefs,
    cap,
    import_,
    message,
    one,
    output,
    prepare,
    product,
    put_report,
    rows,
    run_next,
    site,
    spend_rows,
)

SHANGHAI = "| src1 | https://www.sse.com.cn/a | Bourse | 2026-12-20 |"


def report(text: str) -> str:
    return f"{text} [src1].{TABLE}{SHANGHAI}\n"


def add_sites(db: Database, *sites: dict[str, Any]) -> list[int]:
    with db.transaction() as conn:
        return [add_test_site(conn, **{"country": "CN", **s}) for s in sites]


def sent_text(backend: ReplayBatchBackend) -> str:
    return "\n".join(str(params["messages"][0]["content"]) for requests in backend.batches.values()
                     for _, params in requests)


def listed(content: str) -> list[int]:
    block = content.split("<known_sites>")[1].split("</known_sites>")[0]
    return [int(line.split("|")[0]) for line in block.strip().splitlines() if "|" in line]


def structures(settings: Settings) -> list[Path]:
    return sorted((settings.atlas_dir / "structures").glob("*.json"))


def use_up(db: Database, usd: float) -> None:
    Budget(db, SystemClock()).record(CallRecord("atlas", "test", "claude-sonnet-5-5", "batch", Usage(), usd))


def rebuild(settings: Settings) -> Database:
    for path in settings.atlas_db_path.parent.glob("carte.sqlite*"):
        path.unlink()
    return prepare(settings)


# --- A. crowded zones --------------------------------------------------------------------------------------
def test_crowded_zone_stays_under_the_ceiling(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    add_sites(db, *({"name": f"Crowdplant{i:04d} Chemical Industrial Company Limited", "city": f"Crowdtown{i:04d}",
                     "operator": f"Crowdholder{i:04d} Petrochemical Group Company Limited"} for i in range(1500)))
    put_report(settings, report("Fait sur le méthanol. " * 1800))
    backend = ReplayBatchBackend()
    assert run_next(settings, monkeypatch, backend) == ["Lancer ? (o/N) "]
    [[(_, params)]] = backend.batches.values()
    assert structuring.worst_case_usd(params) <= structuring.USD_MAX_PER_REPORT


def test_request_holds_only_the_sites_the_report_may_name(settings: Settings,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    by_number, by_second_number, by_town, by_word, by_chinese, _ = add_sites(
        db, {"name": "Alpha", "city": "Ville-A"}, {"name": "Beta", "city": "Ville-B"},
        {"name": "Gamma", "city": "Zibo"}, {"name": "Delta", "operator": "Lanternes Chemicals"},
        {"name": "榆林甲醇厂"}, {"name": "Unrelated Works", "operator": "Nobody Holding", "city": "Faraway"})
    put_report(settings, report(f"Voir les sites {by_number} et {by_second_number}. Une usine à Zibo, une autre de "
                                "Lanterne. Aussi 榆林甲醇厂"))
    backend = ReplayBatchBackend()
    run_next(settings, monkeypatch, backend)
    assert listed(sent_text(backend)) == [by_number, by_second_number, by_town, by_word, by_chinese]


def test_brief_lists_the_makers_and_points_to_the_other_sites(settings: Settings,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    maker, other = add_sites(db, {"name": "Usine qui en fait"}, {"name": "Usine voisine", "product": "ammonia"})
    with db.transaction() as conn:
        add_test_capacity(conn, maker, 100, "kt/y")
    run_next(settings, monkeypatch, ReplayBatchBackend())
    brief = (settings.atlas_dir / "consignes" / "methanol-china.md").read_text(encoding="utf-8")
    assert f"{maker} | Usine qui en fait" in brief and "Usine voisine" not in brief
    assert "carte/consignes/connus/china.md" in brief and "sans lire le fichier en entier" in brief
    others = (settings.atlas_dir / "consignes" / "connus" / "china.md").read_text(encoding="utf-8")
    assert f"{other} | Usine voisine | " in others
    add_sites(db, {"name": "Arrivée ensuite"})
    run_next(settings, monkeypatch, ReplayBatchBackend())
    assert "Arrivée ensuite" in (settings.atlas_dir / "consignes" / "connus" / "china.md").read_text(encoding="utf-8")


def test_list_of_known_sites_is_never_taken_for_a_brief(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                        capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    add_sites(db, {"name": "Usine"})
    run_next(settings, monkeypatch, ReplayBatchBackend(), count=1)
    [name] = briefs(settings)
    zone = name.removesuffix(".md").split("-")[1]
    run_next(settings, monkeypatch, ReplayBatchBackend(), count=1)
    assert (settings.atlas_dir / "consignes" / "connus" / f"{zone}.md").is_file()
    assert briefs(settings) == [name] and "Consignes en attente : 1" in capsys.readouterr().out


def test_brief_and_prompt_ask_the_number_with_the_name(settings: Settings) -> None:
    prepare(settings)
    brief = research.render_brief(product(settings, "methanol"), "china", [], TODAY, first=False)
    assert "site 42, Example Chemical Ningbo" in brief
    prompt = (Path(research.__file__).parents[2] / "prompts" / "atlas_structure_v1.md").read_text(encoding="utf-8")
    assert "ne correspond pas" in prompt


# --- B1, B2. a rebuilt map is the same map -----------------------------------------------------------------
def test_rebuilt_map_is_built_in_the_order_the_answers_came(settings: Settings,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    first = put_report(settings, report("Une usine Premiere à Ningbo"), "methanol-china-2026-12-22.md")
    backend = ReplayBatchBackend(responses={first: message(output(site("Premiere", city="Ningbo")))})
    run_next(settings, monkeypatch, backend)
    run_next(settings, monkeypatch, backend)
    number = one(db, "SELECT id FROM atlas_sites")
    # A later answer, on a report of an earlier day, cites the site the first one created.
    second = put_report(settings, report(f"Le site {number}, Premiere"), "methanol-china-2026-12-21.md")
    backend.responses[second] = message(output(site("Premiere", known_id=str(number), province="Zhejiang")))
    run_next(settings, monkeypatch, backend)
    run_next(settings, monkeypatch, backend)
    stamps = [json.loads(p.read_text(encoding="utf-8"))["collected_at"] for p in structures(settings)]
    assert stamps[1] <= stamps[0]  # names sort by day: 21 before 22, answered the other way round
    before = rows(db, "SELECT name, province FROM atlas_sites")
    db = rebuild(settings)
    run_next(settings, monkeypatch, ReplayBatchBackend())
    assert rows(db, "SELECT name, province FROM atlas_sites") == before == [{"name": "Premiere",
                                                                             "province": "Zhejiang"}]


def test_report_waits_when_a_cited_site_is_not_on_the_map(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                          capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    [known] = add_sites(db, {"name": "Usine du registre", "city": "Ningbo"})
    cid = put_report(settings, report(f"Le site {known}, Usine du registre, et une neuve"))
    backend = ReplayBatchBackend(responses={cid: message(output(site("Neuve"), site(known_id=str(known))))})
    run_next(settings, monkeypatch, backend)
    run_next(settings, monkeypatch, backend)
    db = rebuild(settings)
    capsys.readouterr()
    run_next(settings, monkeypatch, ReplayBatchBackend())
    out = capsys.readouterr().out
    assert "Usine du registre" in out and "Ningbo" in out and "atlas registries" in out
    assert one(db, "SELECT COUNT(*) FROM atlas_sites") == 0
    add_sites(db, {"name": "Usine du registre", "city": "Ningbo"})
    run_next(settings, monkeypatch, ReplayBatchBackend())
    assert one(db, "SELECT COUNT(*) FROM atlas_sites") == 2 and spend_rows(db) == 0


IDENTITY = {"name": "Usine", "operator": "Example Chemical", "town": "Ningbo", "country": "CN", "registry": {}}


@pytest.mark.parametrize(("base", "identity", "found"), [
    # the registry number wins over the name
    ([{"name": "Autre nom", "ids": {"eu": "E1"}}, {"name": "Usine", "city": "Ningbo"}],
     {**IDENTITY, "registry": {"eu": "E1"}}, 0),
    ([{"name": "USINE", "city": "Níngbo"}], IDENTITY, 0),
    ([{"name": "Usine", "city": "Yulin"}], IDENTITY, None),
    ([{"name": "Usine", "city": "Yulin", "operator": "Example Chemical"}], {**IDENTITY, "town": ""}, 0),
    ([{"name": "Usine", "city": "Yulin", "operator": "Other"}], {**IDENTITY, "town": ""}, None),
    ([{"name": "Usine", "city": "Ningbo", "operator": "Other"},
      {"name": "Usine", "city": "Ningbo", "operator": "Example Chemical"}], IDENTITY, 1),
    ([{"name": "Usine", "city": "Ningbo"}, {"name": "Usine", "city": "Ningbo"}], IDENTITY, "same number"),
    # neither town nor operator: the only site of that name and country
    ([{"name": "Usine", "city": "Yulin", "operator": "Other"}], {**IDENTITY, "town": "", "operator": ""}, 0),
    ([{"name": "Usine", "city": "Yulin"}, {"name": "Usine", "city": "Ningbo", "operator": "Other"}],
     {**IDENTITY, "town": "", "operator": ""}, None),
])
def test_known_site_is_found_again(settings: Settings, base: list[dict[str, Any]], identity: dict[str, Any],
                                   found: int | str | None) -> None:
    db = prepare(settings)
    with db.transaction() as conn:
        numbers = []
        for spec in base:
            spec = dict(spec)
            ids = spec.pop("ids", {})
            numbers.append(add_test_site(conn, **{"country": "CN", **spec}))
            conn.execute("UPDATE atlas_sites SET registry_ids_json = ? WHERE id = ?", (json.dumps(ids), numbers[-1]))
    old = numbers[1] if found == "same number" else 999
    with db.connect() as conn:
        resolved, missing = research_import.resolve_known_ids(conn, output(site(known_id=str(old))),
                                                              {str(old): identity})
    if found is None:
        assert missing == [(identity["name"], identity["town"])]
    else:
        assert not missing
        assert resolved["sites"][0]["known_id"] == str(old if found == "same number" else numbers[int(found)])


# --- B3, B4. the Batch API ---------------------------------------------------------------------------------
class FakeApi:
    """The Message Batches endpoints behind the real SDK client."""

    def __init__(self, answer: Callable[[str], dict[str, Any]] | None = None) -> None:
        self.answer = answer or (lambda _: message(output(site())))
        self.batches: dict[str, list[str]] = {}
        self.posts = 0
        self.fail: dict[str, int] = {}  # batch id -> HTTP status; 0: connection cut
        self.gone_results: set[str] = set()
        self.running: set[str] = set()
        self.on_create = "ok"  # "lost": created, answer lost; "never": not received; "overloaded"

    def backend(self, settings: Settings) -> MapBatchBackend:
        client = build_client(load_allowlist(settings.config_dir), transport=httpx2.MockTransport(self.handle))
        return MapBatchBackend(make_anthropic_client("test-key", client))

    def about(self, batch_id: str) -> dict[str, Any]:
        ended = batch_id not in self.running
        url = f"https://api.anthropic.com/v1/messages/batches/{batch_id}/results"
        counts = {"processing": 0, "succeeded": 0, "errored": 0, "canceled": 0, "expired": 0}
        return {"id": batch_id, "type": "message_batch", "processing_status": "ended" if ended else "in_progress",
                "request_counts": counts, "created_at": "2099-01-01T00:00:00Z", "expires_at": "2099-01-02T00:00:00Z",
                "ended_at": None, "archived_at": None, "cancel_initiated_at": None,
                "results_url": url if ended and batch_id not in self.gone_results else None}

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        parts = request.url.path.strip("/").split("/")[3:]
        quick = {"retry-after-ms": "1"}
        if request.method == "POST":
            self.posts += 1
            if self.on_create == "overloaded":
                return httpx2.Response(529, json={"type": "error"}, headers=quick)
            if self.on_create == "never":
                raise httpx2.ConnectError("cut", request=request)
            batch_id = f"msgbatch_{len(self.batches) + 1}"
            self.batches[batch_id] = [r["custom_id"] for r in json.loads(request.content)["requests"]]
            if self.on_create == "lost":
                raise httpx2.ReadError("cut", request=request)
            return httpx2.Response(200, json=self.about(batch_id))
        if not parts:
            data = [self.about(b) for b in reversed(self.batches)]
            return httpx2.Response(200, json={"data": data, "has_more": False, "first_id": None, "last_id": None})
        batch_id = parts[0]
        if batch_id in self.fail:
            if not self.fail[batch_id]:
                raise httpx2.ConnectError("cut", request=request)
            return httpx2.Response(self.fail[batch_id], json={"type": "error"}, headers=quick)
        if len(parts) == 1:
            return httpx2.Response(200, json=self.about(batch_id))
        lines = [json.dumps({"custom_id": c, "result": {"type": "succeeded", "message": {
            "type": "message", "role": "assistant", "stop_sequence": None, **self.answer(c)}}})
            for c in self.batches[batch_id]]
        return httpx2.Response(200, content="\n".join(lines).encode(), headers={"content-type": "application/x-jsonl"})


def next_with(api: FakeApi, settings: Settings, monkeypatch: pytest.MonkeyPatch, answer: str = "o") -> list[str]:
    asked: list[str] = []

    def reply(question: str) -> str:
        asked.append(question)
        return answer

    monkeypatch.setattr("builtins.input", reply)
    from goulot.cli import atlas as atlas_cli
    from goulot.cli import main as cli

    monkeypatch.setattr(atlas_next, "_batch_backend", api.backend)
    atlas_cli.cmd_atlas(settings, cli.build_parser().parse_args(["atlas", "next"]))
    return asked


@pytest.mark.parametrize("failure", ["overloaded", "lost"])
def test_sending_is_never_retried_by_itself(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                            failure: str) -> None:
    prepare(settings)
    put_report(settings)
    api = FakeApi()
    api.on_create = failure
    next_with(api, settings, monkeypatch)
    assert api.posts == 1


def test_lost_sending_is_found_and_collected_not_paid_again(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                            capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    put_report(settings)
    api = FakeApi()
    api.on_create = "lost"
    next_with(api, settings, monkeypatch)
    api.on_create, api.running = "ok", {"msgbatch_1"}
    for _ in range(2):  # found while still running: nothing is asked, then or at the next run
        assert next_with(api, settings, monkeypatch) == []
    api.running = set()
    assert next_with(api, settings, monkeypatch) == []
    assert api.posts == 1 and spend_rows(db) == 1 and one(db, "SELECT state FROM atlas_reports") == "imported"
    assert one(db, "SELECT id FROM llm_batches") == "msgbatch_1"
    assert "console" not in capsys.readouterr().out


def test_sending_that_never_arrived_is_asked_again(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    prepare(settings)
    put_report(settings)
    api = FakeApi()
    api.on_create = "never"
    next_with(api, settings, monkeypatch)
    api.on_create = "ok"
    capsys.readouterr()
    assert next_with(api, settings, monkeypatch, answer="n") == ["Lancer ? (o/N) "]
    out = capsys.readouterr().out
    assert "jamais arrivé" in out and "console" not in out


def two_sent(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> tuple[Database, FakeApi]:
    db = prepare(settings)
    api = FakeApi()
    api.running = {"msgbatch_1", "msgbatch_2"}
    put_report(settings)
    next_with(api, settings, monkeypatch)
    put_report(settings, report("Une usine à Rotterdam"), "ammonia-europe-2026-12-20.md")
    api.answer = lambda _: message(output(site(country_iso2="NL")))
    next_with(api, settings, monkeypatch)
    api.running = set()
    assert list(api.batches) == ["msgbatch_1", "msgbatch_2"]
    return db, api


@pytest.mark.parametrize("status", [0, 500])
def test_one_batch_in_error_does_not_stop_the_others(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                     capsys: pytest.CaptureFixture[str], status: int) -> None:
    db, api = two_sent(settings, monkeypatch)
    api.fail = {"msgbatch_1": status}
    capsys.readouterr()
    assert next_with(api, settings, monkeypatch) == []
    out = capsys.readouterr().out
    assert "n'a pas répondu" in out and "Consignes en attente" in out
    assert rows(db, "SELECT file, state FROM atlas_reports ORDER BY file") == [
        {"file": "ammonia-europe-2026-12-20.md", "state": "imported"}, {"file": REPORT_NAME, "state": "submitted"}]


@pytest.mark.parametrize("dead", ["not found", "no results"])
def test_gone_batch_frees_its_reports(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str], dead: str) -> None:
    db, api = two_sent(settings, monkeypatch)
    if dead == "not found":
        api.fail = {"msgbatch_1": 404}
    else:
        api.gone_results = {"msgbatch_1"}
    capsys.readouterr()
    assert next_with(api, settings, monkeypatch, answer="n") == ["Lancer ? (o/N) "]
    assert "plus disponible" in capsys.readouterr().out
    assert one(db, "SELECT status FROM llm_batches WHERE id = 'msgbatch_1'") == "failed"
    assert one(db, "SELECT state FROM atlas_reports WHERE file = ?", REPORT_NAME) == "refused"
    assert one(db, "SELECT state FROM atlas_reports WHERE file LIKE 'ammonia%'") == "imported"


# --- B5 and the wave ---------------------------------------------------------------------------------------
class Running(ReplayBatchBackend):
    def ended(self, batch_id: str) -> bool:
        return False


def test_money_already_engaged_counts_in_the_check_and_the_quote(settings: Settings,
                                                                monkeypatch: pytest.MonkeyPatch,
                                                                capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    put_report(settings)
    backend = Running()
    run_next(settings, monkeypatch, backend)
    use_up(db, 9.60)  # 0.40 left, 0.20 of it engaged by the report in flight
    put_report(settings, report("Une usine à Rotterdam"), "ammonia-europe-2026-12-20.md")
    put_report(settings, report("Une usine à Houston"), "caustic_soda-americas-2026-12-20.md")
    capsys.readouterr()
    run_next(settings, monkeypatch, backend)
    out = capsys.readouterr().out
    assert "dont 0,20 $ déjà engagés" in out and "attend" in out
    assert [len(requests) for requests in backend.batches.values()] == [1, 1]


def test_wave_sends_what_fits_and_says_what_waits(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    use_up(db, 9.60)
    for name in ("ammonia-europe", "caustic_soda-americas", "methanol-china"):
        put_report(settings, report(f"Une usine pour {name}"), f"{name}-2026-12-20.md")
    backend = ReplayBatchBackend()
    assert run_next(settings, monkeypatch, backend) == ["Lancer ? (o/N) "]
    [requests] = backend.batches.values()
    out = capsys.readouterr().out
    assert len(requests) == 2 and "2 rapports à mettre en forme" in out
    assert "methanol-china-2026-12-20.md : attend" in out
    assert one(db, "SELECT COUNT(*) FROM atlas_reports") == 2


# --- B6 to B14 ---------------------------------------------------------------------------------------------
def test_next_zones_take_each_countrys_latest_share(settings: Settings) -> None:
    db = prepare(settings)
    shares = [{"country_iso2": c, "share_pct": s, "year": y, "refs": ["src1"]}
              for c, s, y in (("CN", 60, 2025), ("US", 14, 2024), ("SA", 9, 2023))]
    import_(db, output(country_shares=shares))
    with db.connect() as conn:
        assert research.next_zones(conn, product(settings, "methanol")) == ["china", "americas", "middle_east"]


def capacities(db: Database) -> list[dict[str, Any]]:
    return rows(db, "SELECT value, value_low, value_high, unit, process, confidence, issues_json FROM atlas_capacities")


def test_lines_of_one_site_are_added(settings: Settings) -> None:
    db = prepare(settings)
    lines = [cap(300, process="gaz"), cap(0.4, "Mt/y", process="charbon", refs=["src2"])]
    report_ = import_(db, output(site(operator="Lantern Works", capacities=lines)))  # example.org is no own domain
    [row] = capacities(db)
    assert (row["value"], row["unit"], row["process"], report_.capacities) == (700, "kt/y", "gaz ; charbon", 1)
    assert row["confidence"] == "low"
    [note] = json.loads(row["issues_json"])
    assert note["code"] == "sum_of_lines" and note["detail"] == "300 kt/y (gaz) + 0.4 Mt/y (charbon)"
    assert len(note["source_ids"]) == 2 and note["batch_id"]


def test_lines_beside_a_total_are_only_noted(settings: Settings) -> None:
    db = prepare(settings)
    import_(db, output(site(capacities=[cap(300, process="gaz"), cap(750), cap(400, process="charbon")])))
    [row] = capacities(db)
    assert (row["value"], row["process"]) == (750, "")
    [note] = json.loads(row["issues_json"])
    assert note["code"] == "sum_of_lines" and note["detail"] == "300 kt/y (gaz) + 400 kt/y (charbon)"


@pytest.mark.parametrize("lines", [
    [cap(300, process="gaz"), cap(None, low=100, high=200, process="charbon")],
    [cap(300, process="gaz"), cap(4000, "b/d", process="charbon")],
    [cap(300, process="gaz"), cap(400, process="Gaz")],
])
def test_lines_that_cannot_be_added_keep_the_contradiction(settings: Settings, lines: list[dict[str, Any]]) -> None:
    db = prepare(settings)
    import_(db, output(site(capacities=lines)))
    [row] = capacities(db)
    assert row["value"] == 300 and [n["code"] for n in json.loads(row["issues_json"])] == ["contradiction"]


def test_contradiction_note_writes_both_ranges_whole(settings: Settings) -> None:
    db = prepare(settings)
    import_(db, output(site(capacities=[cap(None, low=100, high=200), cap(None, low=150, high=250.1234567)])))
    [note] = json.loads(capacities(db)[0]["issues_json"])
    assert note["detail"] == "value : 100–200 kt/y / 150–250.1234567 kt/y"


@pytest.mark.parametrize("address", [
    "官网https://news.example.cn/a?id=42", "voirwww.example.org/b", "le site example.org/page", "见example.com.cn/x/y",
])
def test_glued_or_bare_address_never_leaves(address: str) -> None:
    text, found = research.read_session_report(
        f"Fait {address} [src1].{TABLE}| src1 | https://www.sse.com.cn/a | {address} | 2026-12-20 |\n", TODAY)
    for part in (text, found[0].publisher):
        assert "example" not in part and "[adresse]" in part


def test_bare_domain_alone_stays() -> None:
    assert research.scrub("Example.com, 3 Mt/y et t/y.") == "Example.com, 3 Mt/y et t/y."


@pytest.mark.parametrize(("written", "unit"), [
    ("million de tonnes par an", "Mt/y"), ("millions de tonnes métriques par an", "Mt/y"),
    ("million tonne per year", "Mt/y"), ("millier de tonnes par an", "kt/y"),
    ("thousand metric ton per year", "kt/y"), ("millier de tonnes métriques par jour", "kt/d"),
    ("milliard de mètres cubes par an", "bcm/y"), ("billion cubic meter per year", "bcm/y"),
    ("million de mètres cubes par jour", "mcm/d"), ("million de barils par jour", "MMb/d"),
    ("millier de barils par jour", "kb/d"), ("thousand barrel per day", "kb/d"),
    ("million de livres par an", "MMlb/y"), ("milliard de livres par an", "Blb/y"),
    ("milliard de pieds cubes par jour", "bcf/d"), ("million cubic foot per day", "MMcf/d"),
])
def test_multipliers_read_in_singular_and_plural(written: str, unit: str) -> None:
    assert parse_unit(written) == unit


def test_first_sourced_state_fills_an_unknown_one(settings: Settings) -> None:
    db = prepare(settings)
    import_(db, output(site(status="")))
    number = str(one(db, "SELECT id FROM atlas_sites"))
    import_(db, output(site(known_id=number, status="closed")))
    [row] = rows(db, "SELECT status, issues_json FROM atlas_sites")
    assert (row["status"], json.loads(row["issues_json"])) == ("closed", [])


def test_registry_numbers_the_map_reads_are_never_taken_from_a_report(settings: Settings) -> None:
    db = prepare(settings)
    written = ("tri", "TRI ID", "EPA TRI", "tri_facility", "N.P.R.I.", "NPRI", "npi", "NPI ID", "gem", "GEM ID")
    ids = [{"registry": name, "id": "X1"} for name in written]
    import_(db, output(site(registry_ids=[*ids, {"registry": "CNPJ", "id": "9"}])))
    assert json.loads(one(db, "SELECT registry_ids_json FROM atlas_sites")) == {"cnpj": "9"}


def test_two_addresses_of_one_publisher_are_not_two_publishers(settings: Settings) -> None:
    db = prepare(settings)
    text = (f"A [src1][src2].{TABLE}| src1 | https://www.reuters.com/a | Reuters | 2026-12-20 |\n"
            "| src2 | https://m.reuters.com/b | Reuters mobile | 2026-12-20 |\n")
    found = research.read_session_report(text, TODAY)[1]
    with db.transaction() as conn:
        research_import.import_structured(conn, output(site(refs=["src1", "src2"])), found, "methanol", "china",
                                          "ab" * 32, NOW)
    assert one(db, "SELECT confidence FROM atlas_sites") == "medium"


# --- C -----------------------------------------------------------------------------------------------------
def test_file_names_are_printed_on_one_line(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    prepare(settings)
    put_report(settings, REPORT, "mauvais\nImporté : tout va bien.md")
    run_next(settings, monkeypatch, ReplayBatchBackend())
    out = capsys.readouterr().out
    assert "\nImporté : tout va bien" not in out and "mauvais Importé" in out


def test_link_folder_or_unreadable_file_is_said_and_never_followed(
        settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        tmp_path: Path) -> None:
    prepare(settings)
    secret = tmp_path / "ailleurs.txt"
    secret.write_text(REPORT, encoding="utf-8")
    atlas_dir = settings.atlas_dir
    for name in ("structures", "consignes"):
        (atlas_dir / name).mkdir(exist_ok=True)
    os.symlink(secret, atlas_dir / "rapports" / REPORT_NAME)
    (atlas_dir / "rapports" / "ammonia-europe-2026-12-20.md").mkdir()
    os.symlink(secret, atlas_dir / "structures" / "methanol-china-2026-12-19.json")
    os.symlink(secret, atlas_dir / "consignes" / "caustic_soda-americas.md")
    closed = atlas_dir / "rapports" / "crude_oil-middle_east-2026-12-20.md"
    closed.write_text(REPORT, encoding="utf-8")
    closed.chmod(0)
    backend = ReplayBatchBackend()
    assert run_next(settings, monkeypatch, backend) == [] and backend.batches == {}
    out = capsys.readouterr().out
    for name in (REPORT_NAME, "ammonia-europe-2026-12-20.md", "methanol-china-2026-12-19.json",
                 "caustic_soda-americas.md", "crude_oil-middle_east-2026-12-20.md"):
        assert f"{name} : " in out and "ignoré" in out, name
    assert secret.read_text(encoding="utf-8") == REPORT


@pytest.mark.parametrize("edit", ["known list", "huge number", "huge year", "deep"])
def test_hand_edited_structure_with_impossible_values_is_said(
        settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], edit: str) -> None:
    db = prepare(settings)
    cid = put_report(settings)
    backend = ReplayBatchBackend(responses={cid: message(output(site()))})
    run_next(settings, monkeypatch, backend)
    run_next(settings, monkeypatch, backend)
    [path] = structures(settings)
    record = json.loads(path.read_text(encoding="utf-8"))
    if edit == "known list":
        record["known"] = [["1", "x"]]
    elif edit == "huge number":
        record["output"]["sites"][0]["capacities"][0]["value"] = 10 ** 400
    elif edit == "huge year":
        record["output"]["sites"][0]["start_year"] = 10 ** 400
        record["output"]["sites"][0]["capacities"][0]["year"] = 10 ** 400
        record["output"]["sites"][0]["lat"] = 10 ** 400
        record["output"]["sites"][0]["lon"] = 1
    text = json.dumps(record) if edit != "deep" else "[" * 100_000
    path.write_text(text, encoding="utf-8")
    db = rebuild(settings)
    capsys.readouterr()
    run_next(settings, monkeypatch, ReplayBatchBackend(), answer="n")
    out = capsys.readouterr().out
    assert path.name in out and "Consignes en attente" in out
    assert one(db, "SELECT COUNT(*) FROM atlas_sites") == 0


def test_same_content_under_two_names_is_said(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    prepare(settings)
    put_report(settings)
    put_report(settings, REPORT, "methanol-china-2026-12-21.md")
    backend = ReplayBatchBackend()
    run_next(settings, monkeypatch, backend)
    out = capsys.readouterr().out
    assert f"methanol-china-2026-12-21.md : même contenu que {REPORT_NAME}" in out
    assert [len(r) for r in backend.batches.values()] == [1]


def test_known_site_with_a_town_is_placed_only_from_that_town(settings: Settings) -> None:
    db = prepare(settings)
    [number] = add_sites(db, {"name": "Usine", "city": "Suzhou"})
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET lat = NULL, lon = NULL, precision = 'country'")
    import_(db, output(site(known_id=str(number), city="Yulin", city_local="榆林")))
    [row] = rows(db, "SELECT lat, lon, issues_json FROM atlas_sites")
    assert (row["lat"], row["lon"]) == (None, None)
    assert "city : Suzhou / 榆林" in [n["detail"] for n in json.loads(row["issues_json"])]


def test_precision_becomes_region_with_a_province(settings: Settings) -> None:
    db = prepare(settings)
    [number] = add_sites(db, {"name": "Usine"})
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_sites SET lat = NULL, lon = NULL, city = '', province = '', precision = 'country'")
    import_(db, output(site(known_id=str(number), province="Shaanxi")))
    assert rows(db, "SELECT province, precision FROM atlas_sites") == [{"province": "Shaanxi", "precision": "region"}]


# --- what was left: errors, lost sendings, notes and local names -------------------------------------------
def test_database_error_is_never_an_unreadable_answer(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    first = put_report(settings)
    second = put_report(settings, report("Une usine à Rotterdam"), "ammonia-europe-2026-12-20.md")
    backend = ReplayBatchBackend(responses={first: message(output(site())),
                                            second: message(output(site(country_iso2="NL")))})
    run_next(settings, monkeypatch, backend)
    tried: list[str] = []
    real = research_import.import_structured

    def locked(*args: Any) -> Any:
        tried.append(args[3])
        raise sqlite3.OperationalError("database is\nlocked")

    monkeypatch.setattr(research_import, "import_structured", locked)
    capsys.readouterr()
    run_next(settings, monkeypatch, backend)
    out = capsys.readouterr().out
    assert ("La carte n'a pas pu enregistrer « ammonia-europe-2026-12-20.md » (database is locked). Rien n'est "
            "perdu : relancez `./bin/goulot atlas next`.") in out
    assert "Supprimez" not in out and "illisible" not in out
    assert tried == ["ammonia"] and len(structures(settings)) == 2  # the imports of this run stop there
    assert [r["state"] for r in rows(db, "SELECT state FROM atlas_reports")] == ["structured", "structured"]
    monkeypatch.setattr(research_import, "import_structured", real)
    run_next(settings, monkeypatch, backend)
    assert [r["state"] for r in rows(db, "SELECT state FROM atlas_reports")] == ["imported", "imported"]


def test_foreign_batch_never_keeps_a_lost_report_submitted(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    db = prepare(settings)
    put_report(settings)
    api = FakeApi()
    api.on_create = "never"
    next_with(api, settings, monkeypatch)
    api.on_create = "ok"
    api.batches["msgbatch_other"] = ["atlas_other"]  # a sending of the workspace that is not this report's
    capsys.readouterr()
    assert next_with(api, settings, monkeypatch, answer="n") == ["Lancer ? (o/N) "]
    assert "jamais arrivé" in capsys.readouterr().out
    assert one(db, "SELECT state FROM atlas_reports") == "refused" and spend_rows(db) == 1
    next_with(api, settings, monkeypatch, answer="n")
    assert spend_rows(db) == 1  # its cost counts once
    assert rows(db, "SELECT id, status FROM llm_batches") == [{"id": "msgbatch_other", "status": "ended"}]


def test_lost_report_waits_while_a_batch_that_may_hold_it_runs(settings: Settings,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    put_report(settings)
    api = FakeApi()
    api.on_create = "never"
    next_with(api, settings, monkeypatch)
    api.on_create, api.running = "ok", {"msgbatch_other"}
    api.batches["msgbatch_other"] = ["atlas_other"]
    for _ in range(2):
        assert next_with(api, settings, monkeypatch) == []
    assert one(db, "SELECT state FROM atlas_reports") == "submitted"


def test_sum_that_contradicts_an_older_figure_is_noted_once(settings: Settings) -> None:
    db = prepare(settings)
    import_(db, output(site(capacities=[cap(500)])))
    number = str(one(db, "SELECT id FROM atlas_sites"))
    import_(db, output(site(known_id=number, capacities=[cap(300, process="gaz"), cap(400, process="charbon")])))
    [row] = capacities(db)
    [note] = json.loads(row["issues_json"])
    assert row["value"] == 500 and note["code"] == "contradiction"
    assert note["detail"] == "value : 500 kt/y / 700 kt/y = 300 kt/y (gaz) + 400 kt/y (charbon)"


@pytest.mark.parametrize("obstacle", ["file", "link"])
def test_known_list_is_never_written_through_a_file_or_a_link(
        settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
        obstacle: str) -> None:
    db = prepare(settings)
    add_sites(db, {"name": "Usine"})
    elsewhere = tmp_path / "ailleurs"
    elsewhere.mkdir()
    known = settings.atlas_dir / "consignes" / "connus"
    if obstacle == "file":
        known.write_text("x", encoding="utf-8")
    else:
        os.symlink(elsewhere, known)
    run_next(settings, monkeypatch, ReplayBatchBackend())
    out = capsys.readouterr().out
    assert "consignes/connus : " in out and "Consignes en attente" in out and briefs(settings)
    assert list(elsewhere.iterdir()) == []


def test_local_names_of_a_known_site_are_read_and_written(settings: Settings,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    db = prepare(settings)
    number, _ = add_sites(db, {"name": "Example Chemical Ningbo", "local_names": ("示例化工", "示例宁波", "示例三")},
                          {"name": "Unrelated", "operator": "Nobody"})
    put_report(settings, report("Une extension chez 示例宁波"))
    backend = ReplayBatchBackend()
    run_next(settings, monkeypatch, backend)
    assert listed(sent_text(backend)) == [number]
    assert f"{number} | Example Chemical Ningbo (示例化工, 示例宁波) | " in sent_text(backend)
    with db.connect() as conn:
        assert "Example Chemical Ningbo (示例化工, 示例宁波)" in research.known_list(conn, "china")


@pytest.mark.parametrize(("total", "said"), [
    (cap(700), "700 kt/y ; lignes : "), (cap(0.6, "Mt/y"), "0.6 Mt/y = "),
])
def test_equals_sign_only_for_the_computed_sum(settings: Settings, total: dict[str, Any], said: str) -> None:
    db = prepare(settings)
    import_(db, output(site(capacities=[cap(500)])))
    number = str(one(db, "SELECT id FROM atlas_sites"))
    lines = [cap(300, process="gaz"), total, cap(300, process="charbon")]
    import_(db, output(site(known_id=number, capacities=lines)))
    [note] = json.loads(capacities(db)[0]["issues_json"])
    assert note["detail"] == f"value : 500 kt/y / {said}300 kt/y (gaz) + 300 kt/y (charbon)"


@pytest.mark.parametrize(("local", "text", "found"), [
    ("PAN", "A company expansion", False), ("PAN", "The Pan works grow", True),
    ("Werk Süd", "Le werk sud grandit", True), ("示例", "扩建示例工厂", True),
])
def test_latin_local_name_is_looked_for_as_whole_words(local: str, text: str, found: bool) -> None:
    known = research.KnownSite(1, "Alpha", "", "", (local,))
    assert bool(research.mentioned_sites(text, [known])) is found


def test_one_letter_local_name_is_never_looked_for() -> None:
    known = research.KnownSite(1, "Alpha", "", "", ("A", "B."))
    assert research.mentioned_sites("A company builds a new unit, plan b.", [known]) == []
