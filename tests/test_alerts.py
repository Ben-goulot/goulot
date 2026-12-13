"""Phase 3, lot 7: alert wording, grouping, discreet mode, health and security alerts, weekly digest."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from goulot.alerts import digest, service
from goulot.api.context import AppContext
from goulot.db.connection import set_setting
from goulot.ledger import chain
from goulot.llm.batch import ReplayBatchBackend
from goulot.pipeline import assess
from goulot.security.audit import audit
from goulot.settings import REPO_ROOT
from tests.test_collect import NOW
from tests.test_screens_api import prepared

SUNDAY_EVENING = datetime(2026, 10, 18, 20, tzinfo=UTC)  # after 18:00 local time in Europe and in UTC
MONDAY_MORNING = datetime(2026, 10, 19, 10, tzinfo=UTC)  # after 08:00 local time
EXAMPLE: dict[str, Any] = json.loads(
    (REPO_ROOT / "schemas" / "examples" / "digest_v1.example.json").read_text(encoding="utf-8"))
EXAMPLE_READING: dict[str, Any] = json.loads(
    (REPO_ROOT / "schemas" / "examples" / "analyst_v1.example.json").read_text(encoding="utf-8"))
UNVERIFIED_TEXT = ("Goulot : la veille ne voit plus rien depuis plus de 12 heures, alors que le Mac est allumé. "
                   "Tant que cela dure, « Rien à signaler » devient « Non vérifié ». "
                   "Le détail est dans Réglages, « Santé de la veille ».")
CYCLE = "INSERT INTO cycles (id, started_at, ok) VALUES (?, ?, ?)"


def message(result: dict[str, Any]) -> dict[str, Any]:
    return {"id": "msg_d", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
            "stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "usage": {"input_tokens": 3_000, "output_tokens": 500}}


# --- verdict alerts and dispatch --------------------------------------------------------------------------
def test_verdict_alert_wording_and_break_in(ctx: AppContext) -> None:
    prepared(ctx)
    with ctx.db.transaction() as conn:
        mid = conn.execute("SELECT material_id FROM verdicts WHERE current = 1").fetchone()[0]
        rows = conn.execute("SELECT * FROM verdicts WHERE current = 1").fetchone()
    from goulot.pipeline.verdict import Verdict

    v = Verdict(verdict="pot", pressure=1, x_weeks=6.1, x_low=5.0, x_high=7.0, window_weeks=2.1, window_assumed=True)
    with ctx.db.connect() as conn:
        (alert,) = service.verdict_alerts(conn, [(mid, v)], NOW)
    assert alert.text.startswith("Goulot · acrylonitrile : Problème potentiel à 6 semaines.")
    assert "Fenêtre d'action : 2 semaines (délai fournisseur supposé)." in alert.text
    assert alert.text.endswith("(rodage)") and rows["break_in"] == 1
    assert "http" not in alert.text and not alert.urgent
    first_calm = Verdict(verdict="ras", pressure=0)
    with ctx.db.transaction() as conn:
        conn.execute("DELETE FROM verdicts WHERE current = 0")
        assert service.verdict_alerts(conn, [(mid, first_calm)], NOW) == []  # a first « Rien à signaler »


def test_dispatch_dedupes_groups_and_respects_discreet_mode(ctx: AppContext) -> None:
    sent: list[str] = []
    a = service.Alert("verdict", "k1", "Goulot · acrylonitrile : Problème potentiel.", "m1")
    b = service.Alert("verdict", "k2", "Goulot · acrylonitrile : autre changement.", "m1")
    urgent = service.Alert("verdict", "k3", "Goulot · acrylonitrile : Anticiper stock.", "m1", urgent=True)
    assert service.dispatch(ctx.db, [a, a], sent.append, NOW) == 1  # once per key
    assert service.dispatch(ctx.db, [b], sent.append, NOW + timedelta(minutes=20)) == 0  # one per hour
    assert service.dispatch(ctx.db, [urgent], sent.append, NOW + timedelta(minutes=30)) == 1  # except « Anticiper »
    with ctx.db.transaction() as conn:
        set_setting(conn, "alerts_discreet", "1")
    service.dispatch(ctx.db, [service.Alert("verdict", "k4", "Goulot · acrylonitrile : X", "m2")], sent.append,
                     NOW + timedelta(hours=2))
    assert sent[-1] == "Goulot : un verdict a changé, ouvre l'app." and "acrylonitrile" not in sent[-1]

    def broken(text: str) -> None:
        raise OSError("network down")

    assert service.dispatch(ctx.db, [service.Alert("test", "k5", "x")], broken, NOW) == 0
    with ctx.db.connect() as conn:
        row = conn.execute("SELECT sent_at, error FROM alerts WHERE dedupe_key = 'k5'").fetchone()
    assert row["sent_at"] is None and row["error"] == "OSError"  # kept in the app, the watch goes on


def test_only_one_health_alert_remains(ctx: AppContext) -> None:
    with ctx.db.transaction() as conn:
        run = ("INSERT INTO collect_runs (cycle_id, source, family, started_at, ok, error) "
               "VALUES ('c', ?, 'hazard', ?, 0, ?)")
        for hours in (40, 26, 13, 1):
            conn.execute(run, ("gdacs", (NOW - timedelta(hours=hours)).isoformat(), "ConnectError"))
            conn.execute(run, ("nasa_firms", (NOW - timedelta(hours=hours)).isoformat(), "SourceError: missing key"))
        conn.execute(CYCLE, ("ok", (NOW - timedelta(hours=16)).isoformat(), 1))
        for hours in (15, 12, 9, 6, 3):
            conn.execute(CYCLE, (f"f{hours}", (NOW - timedelta(hours=hours)).isoformat(), 0))
        alerts = service.health_alerts(conn, NOW)
        audit(conn, "unlock_blocked")
        audit(conn, "session_opened")
        security = service.security_alerts(conn, 0)
    (alert,) = alerts
    assert alert.kind == "unverified" and alert.text == UNVERIFIED_TEXT
    assert len(security) == 1 and security[0].urgent and "bloquée" in security[0].text


def test_unverified_waits_for_twelve_hours_of_mac_switched_on(ctx: AppContext) -> None:
    with ctx.db.transaction() as conn:
        conn.execute(CYCLE, ("ok", (NOW - timedelta(hours=14)).isoformat(), 1))
        conn.execute(CYCLE, ("wake", (NOW - timedelta(hours=1)).isoformat(), 0))  # first pass after the night
        assert service.health_alerts(conn, NOW) == []
        for hours in (4, 7, 10, 13):
            conn.execute(CYCLE, (f"f{hours}", (NOW - timedelta(hours=hours)).isoformat(), 0))
        (first,) = service.health_alerts(conn, NOW)
        (again,) = service.health_alerts(conn, NOW + timedelta(days=1))
        conn.execute(CYCLE, ("back", (NOW + timedelta(days=1, hours=1)).isoformat(), 1))
        for i in range(5):
            conn.execute(CYCLE, (f"g{i}", (NOW + timedelta(days=1, hours=4 + 3 * i)).isoformat(), 0))
        (other,) = service.health_alerts(conn, NOW + timedelta(days=2))
    assert again.dedupe_key == first.dedupe_key  # once per outage
    assert other.dedupe_key != first.dedupe_key  # a new outage is said again


def test_unverified_when_the_watch_never_succeeded(ctx: AppContext) -> None:
    with ctx.db.transaction() as conn:
        for minutes in (50, 40, 30, 20, 10):  # five passes in a row just after the setup, none succeeded
            conn.execute(CYCLE, (f"m{minutes}", (NOW - timedelta(minutes=minutes)).isoformat(), 0))
        assert service.health_alerts(conn, NOW) == []  # not 12 hours yet
        (alert,) = service.health_alerts(conn, NOW + timedelta(hours=13))
    assert alert.dedupe_key == "unverified-never"


def test_unverified_is_said_once_for_every_material(ctx: AppContext) -> None:
    prepared(ctx)
    from goulot.pipeline.verdict import Verdict

    with ctx.db.transaction() as conn:
        mid = conn.execute("SELECT material_id FROM verdicts WHERE current = 1").fetchone()[0]
        assert service.verdict_alerts(conn, [(mid, Verdict(verdict="unverified", pressure=0))], NOW) == []
        conn.execute("INSERT INTO verdicts (id, material_id, scope, verdict, pressure, explanation, created_at, "
                     "current) VALUES ('was-unverified', ?, 'market', 'unverified', 0, '', ?, 0)",
                     (mid, (NOW - timedelta(hours=3)).isoformat()))  # the previous verdict was « Non vérifié »
        assert service.verdict_alerts(conn, [(mid, Verdict(verdict="ras", pressure=0))], NOW) == []
        back = Verdict(verdict="pot", pressure=1, x_weeks=6.1, x_low=5.0, x_high=7.0, window_weeks=2.1,
                       window_assumed=True)
        (alert,) = service.verdict_alerts(conn, [(mid, back)], NOW)
    assert "Problème potentiel à 6 semaines" in alert.text


def test_end_of_a_problem_is_still_said_after_unverified(ctx: AppContext) -> None:
    prepared(ctx)
    from goulot.pipeline.verdict import Verdict

    row = ("INSERT INTO verdicts (id, material_id, scope, verdict, pressure, explanation, created_at, current) "
           "VALUES (?, ?, 'market', ?, 0, '', ?, 0)")
    calm = Verdict(verdict="ras", pressure=0)
    with ctx.db.transaction() as conn:
        mid = conn.execute("SELECT material_id FROM verdicts WHERE current = 1").fetchone()[0]
        conn.execute(row, ("m1", mid, "ras", (NOW - timedelta(days=3)).isoformat()))
        conn.execute(row, ("m2", mid, "unverified", (NOW - timedelta(days=2)).isoformat()))
        assert service.verdict_alerts(conn, [(mid, calm)], NOW) == []  # calm before and after the outage
        conn.execute(row, ("m3", mid, "pot", (NOW - timedelta(days=1)).isoformat()))
        conn.execute(row, ("m4", mid, "unverified", (NOW - timedelta(hours=1)).isoformat()))
        (alert,) = service.verdict_alerts(conn, [(mid, calm)], NOW)  # the problem ended during the outage
    assert "Rien à signaler" in alert.text


def test_personal_calm_after_unverified_is_said_only_after_a_problem(ctx: AppContext) -> None:
    from types import SimpleNamespace

    from tests.test_collect import validated_chain

    material_id = validated_chain(ctx)
    calm = SimpleNamespace(verdict=SimpleNamespace(verdict="ras", window_weeks=None))
    row = ("INSERT INTO verdicts (id, material_id, scope, verdict, pressure, explanation, created_at, current) "
           "VALUES (?, ?, 'personal', ?, 0, '', ?, 0)")
    with ctx.db.transaction() as conn:
        conn.execute(row, ("p1", material_id, "ras", (NOW - timedelta(days=3)).isoformat()))
        conn.execute(row, ("p2", material_id, "unverified", (NOW - timedelta(days=2)).isoformat()))
        assert service.personal_alerts(conn, [(material_id, calm)], NOW) == []  # the watch is back: not news
        conn.execute(row, ("p3", material_id, "ant", (NOW - timedelta(days=1)).isoformat()))
        conn.execute(row, ("p4", material_id, "unverified", (NOW - timedelta(hours=1)).isoformat()))
        (alert,) = service.personal_alerts(conn, [(material_id, calm)], NOW)  # « Anticiper stock » is over
    assert "Rien à signaler" in alert.text and "pour ton approvisionnement" in alert.text


def test_a_health_message_that_failed_to_send_is_tried_again(ctx: AppContext) -> None:
    def offline(text: str) -> None:
        raise ConnectionError("network not back yet")

    sent: list[str] = []
    week = "health-2026-W51"
    point = service.Alert("health_week", week, "Goulot · santé de la veille, semaine du 14 au 20 décembre")
    assert service.dispatch(ctx.db, [point], offline, NOW) == 0  # the Mac wakes, the network is not back
    assert service.dispatch(ctx.db, [point], sent.append, NOW + timedelta(hours=3)) == 1  # the next pass sends it
    assert service.dispatch(ctx.db, [point], sent.append, NOW + timedelta(hours=6)) == 0  # once
    budget = service.Alert("budget", "budget-80-2026-10", "Goulot : 80 % du plafond de veille.")
    assert service.dispatch(ctx.db, [budget], offline, NOW) == 0
    assert service.dispatch(ctx.db, [budget], sent.append, NOW + timedelta(hours=3)) == 0  # other alerts unchanged
    with ctx.db.connect() as conn:
        stored = conn.execute("SELECT sent_at, error FROM alerts WHERE dedupe_key = ?", (week,)).fetchone()
    assert sent == [point.text] and stored[0] is not None and stored[1] == ""


# --- weekly digest ----------------------------------------------------------------------------------------
def _weekly_reading(ctx: AppContext, **changes: Any) -> None:
    """The analyst's Sunday reading (lot 10), answered from the schema example."""
    from tests.test_analyst import answer, reading, send

    backend, requests = send(ctx, SUNDAY_EVENING)
    answer(ctx, backend, requests, lambda refs: reading(refs, **changes))


def test_weekly_digest_from_sunday_to_monday(ctx: AppContext) -> None:
    prepared(ctx)
    assert digest.submit(ctx.db, NOW - timedelta(hours=8)) == 0  # Sunday morning
    assert digest.submit(ctx.db, SUNDAY_EVENING) == 1
    _weekly_reading(ctx, verdict_doubt={"doubts": True, "reason": "Les stocks semblent suffire."})
    assert digest.compose(ctx.db, SUNDAY_EVENING) is None  # sent on Monday only
    week, text = digest.compose(ctx.db, MONDAY_MORNING)  # type: ignore[misc]
    assert week == "2026-W42"
    assert "acrylonitrile : Problème potentiel à 6 semaines." in text
    assert EXAMPLE_READING["headline"] in text and EXAMPLE_READING["changes"][0]["text"] in text
    assert "L'analyste doute de ce verdict, qui reste inchangé : Les stocks semblent suffire." in text
    assert "https://" not in text and "Empreinte du registre : " in text
    assert digest.compose(ctx.db, MONDAY_MORNING) is None  # once a week
    with ctx.db.connect() as conn:
        entries = chain.entries(conn, kinds=("verdict",))
        assert chain.verify(conn).ok
        assert conn.execute("SELECT COUNT(*) FROM llm_batches WHERE purpose = 'digest'").fetchone()[0] == 0
    assert entries[-1]["versions"] == {"digest": "2026-W42"}  # the verdict at digest time is in the ledger


def test_digest_written_by_code_without_a_reading(ctx: AppContext) -> None:
    prepared(ctx)  # economy mode, or no reading this week: the code writes the message alone
    assert digest.submit(ctx.db, SUNDAY_EVENING) == 1
    _, text = digest.compose(ctx.db, MONDAY_MORNING)  # type: ignore[misc]
    assert "Synthèse rédigée par le code seul" in text and "Problème potentiel à 6 semaines" in text


def test_rejected_reading_falls_back_to_code(ctx: AppContext) -> None:
    prepared(ctx)
    digest.submit(ctx.db, SUNDAY_EVENING)
    _weekly_reading(ctx, headline=" ".join(["mot"] * 30))  # far too long
    _, text = digest.compose(ctx.db, MONDAY_MORNING)  # type: ignore[misc]
    assert "mot mot mot" not in text and "code seul" in text
    assert assess  # the verdict itself never comes from the analyst


def test_digest_batch_sent_before_lot_10_is_still_collected(ctx: AppContext) -> None:
    prepared(ctx)
    backend = ReplayBatchBackend(responses={"dig_old": message(EXAMPLE)})
    batch_id = backend.submit([("dig_old", {})])
    with ctx.db.transaction() as conn:
        mid = conn.execute("SELECT id FROM materials").fetchone()[0]
        conn.execute("INSERT INTO llm_batches (id, purpose, status, request_count, submitted_at) VALUES "
                     "(?, 'digest', 'submitted', 1, 'now')", (batch_id,))
        conn.execute("INSERT INTO digests (material_id, week, custom_id, state, created_at) VALUES "
                     "(?, '2026-W41', 'dig_old', 'pending', 'now')", (mid,))
    assert digest.collect(ctx.db, ctx.budget, backend) == 1
    with ctx.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_calls WHERE purpose = 'digest'").fetchone()[0] == 1
