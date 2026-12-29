"""The watch cycle, about every 3 hours. One cycle at a time:

collection and rule filter → prices → events from measurements → triage (Batch) → grouping and corroboration
→ impact analyses (Batch, or standard when serious) → market verdicts → outcomes in the ledger → analyst of each
material (Batch, lot 10) → alerts → weekly digest → external heartbeat → purge of old irrelevant articles.

The watch budget sets what the AI may do (CLAUDE.md, Budget): normal; economy at 80 % (corroborated severity ≥ 2
only, one Batch a day, the analyst only for a changed verdict); crisis reserve at 90 % (severity ≥ 3 only, no
analyst); rules only at 100 %. Without an API key, the AI steps wait and verdicts are computed from what exists.

A 10-minute tick starts a cycle when the last finished one is older than 2 h 45 (docs/DECISIONS.md, 27 October
2026): the tick is checked against the wall clock, so a Mac that slept gets its cycle within 10 minutes of waking.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import anthropic

from goulot.alerts import digest, service, weekly_health
from goulot.alerts.channels import send_email, send_telegram
from goulot.api.context import AppContext, MissingAPIKey
from goulot.atlas import spend as atlas_spend
from goulot.collect.runner import DISRUPTION_TERMS, CycleResult, freshness, run_cycle
from goulot.db.connection import Database, get_setting, set_setting
from goulot.llm.budget import (
    CRISIS,
    ECONOMY,
    RULES_ONLY,
    BudgetExceeded,
    CircuitOpen,
    WatchMode,
    raise_headroom,
    watch_mode,
)
from goulot.net.allowlist import load_allowlist
from goulot.net.client import build_client, fetch
from goulot.pipeline import analyst, assess, grouping, triage
from goulot.pipeline.assess import Allowance
from goulot.pipeline.visibility import serious_event
from goulot.prices import collect as price_collect
from goulot.private import legal as private_legal
from goulot.private import local_events, matching, records
from goulot.private import refresh as private_refresh
from goulot.private import service as private_service
from goulot.private.personal import expiring
from goulot.private.watch import PrivateWatch
from goulot.private.watch import build as build_private_watch
from goulot.security.secrets import get_secret
from goulot.vault.keys import VaultError

log = logging.getLogger("goulot.pipeline")
_lock = threading.Lock()
DUE_AFTER = timedelta(hours=2, minutes=45)
RETRY_AFTER = timedelta(minutes=30)  # a cycle that crashed before finishing is retried, but not every tick


def allowance_for(mode: str) -> Allowance:
    if mode == RULES_ONLY:
        return Allowance(analyze=False, rules_only=True)
    if mode == CRISIS:
        return Allowance(min_severity=3, one_batch_a_day=True)
    if mode == ECONOMY:
        return Allowance(min_severity=2, one_batch_a_day=True)
    return Allowance()


def _batch_today(ctx: AppContext, purpose: str, now: datetime) -> bool:
    with ctx.db.connect() as conn:
        row = conn.execute("SELECT MAX(submitted_at) FROM llm_batches WHERE purpose = ?", (purpose,)).fetchone()
    if not row[0]:
        return False
    last = datetime.fromisoformat(row[0])
    return now - (last if last.tzinfo else last.replace(tzinfo=UTC)) < timedelta(hours=24)


def sender(ctx: AppContext) -> service.Sender | None:
    """The owner's channel, or None when none is configured (alerts are then only kept in the app)."""
    with ctx.db.connect() as conn:
        channel = get_setting(conn, "alert_channel")
        chat_id = get_setting(conn, "telegram_chat_id") or ""
        smtp = {k: get_setting(conn, f"smtp_{k}") or "" for k in ("host", "port", "user")}
        to = get_setting(conn, "alert_email_to") or ""
    if channel == "telegram":
        token = get_secret("telegram_bot")
        if not token or not chat_id:
            return None

        def telegram(text: str) -> None:
            client = ctx.http_client()
            try:
                send_telegram(client, token, chat_id, text)
            finally:
                client.close()

        return telegram
    if channel == "email":
        password = get_secret("smtp_password")
        if not (password and smtp["host"] and to):
            return None

        def email(text: str) -> None:
            send_email(smtp["host"], int(smtp["port"] or 465), smtp["user"], password, to, "Goulot", text)

        return email
    return None


def heartbeat(ctx: AppContext) -> None:
    """Optional external heartbeat (docs/SPEC.md, section 9): a call without any data to a secret address."""
    with ctx.db.connect() as conn:
        if get_setting(conn, "heartbeat_enabled") != "1":
            return
    url = get_secret("healthcheck")
    host = urlsplit(url or "").hostname
    if not url or not host or not url.startswith("https://"):
        return
    client = build_client(load_allowlist(ctx.settings.config_dir, [host]))  # its host only once enabled
    try:
        fetch(client, url, max_bytes=10_000)
    except Exception as exc:
        log.warning("heartbeat failed: %s", type(exc).__name__)
    finally:
        client.close()


def process(ctx: AppContext, now: datetime) -> None:
    """Everything after collection; a missing key or budget pauses the AI steps, never the rest."""
    mode = watch_mode(ctx.budget)
    allowance = allowance_for(mode.mode)
    with ctx.db.transaction() as conn:
        grouping.events_from_measurements(conn, now)
        local_events.group_private_articles(conn)  # found only through Ma chaîne: judged on the Mac, never by AI
    try:
        std = ctx.llm_backend()
    except MissingAPIKey:
        std = None
    backend = None
    try:
        backend = ctx.llm_batch()
        triage.collect_pending(ctx.db, ctx.budget, backend)
        if not allowance.rules_only and not (allowance.one_batch_a_day and _batch_today(ctx, "triage", now)):
            triage.submit_pending(ctx.db, ctx.budget, backend)
    except (MissingAPIKey, BudgetExceeded, CircuitOpen) as exc:
        log.warning("triage skipped: %s", type(exc).__name__)
    except anthropic.APIError as exc:
        log.warning("triage batch failed: %s", type(exc).__name__)
    with ctx.db.transaction() as conn:
        grouping.group_triaged(conn)
    with ctx.db.connect() as conn:
        models = private_service.safe_models(conn, ctx.vault)  # empty when the vault key cannot be read
    weighs: set[str] = set()
    if models:
        with ctx.db.transaction() as conn:
            weighs = matching.refresh(conn, ctx.vault, models, now)
    try:
        if allowance.one_batch_a_day and _batch_today(ctx, "impact", now):
            allowance = Allowance(analyze=False, rules_only=allowance.rules_only)
        assess.run_analyses(ctx.db, ctx.budget, std, backend, now, allowance, weighs=weighs)
    except (BudgetExceeded, CircuitOpen) as exc:
        log.warning("analyses skipped: %s", type(exc).__name__)
    except anthropic.APIError as exc:
        log.warning("analysis batch failed: %s", type(exc).__name__)
    fresh = freshness(ctx.db, now)
    changed = assess.refresh_verdicts(ctx.db, ctx.vault, now, verified=fresh["verified"],
                                      last_ok_cycle=fresh["last_ok_cycle"], rules_only=allowance.rules_only)
    personal: list[tuple[str, object]] = []
    legal_new = 0
    if private_service.usable(ctx.vault):
        personal = list(private_refresh.refresh(
            ctx.db, ctx.vault, now, models, verified=fresh["verified"], last_ok_cycle=fresh["last_ok_cycle"],
            rules_only=allowance.rules_only, break_in=assess.in_break_in(ctx.db, now)))
        if models:
            try:
                with ctx.db.transaction() as conn:
                    legal_new = private_legal.announce(conn, ctx.vault, models, now)
            except VaultError:
                log.warning("vault key unavailable: legal notices not announced")
    assess.resolve_outcomes(ctx.db, now, ctx.vault)
    try:
        if backend is not None:
            digest.collect(ctx.db, ctx.budget, backend)  # a digest batch sent before lot 10, still in flight
        analyst.run(ctx.db, ctx.budget, backend, now, watch_mode(ctx.budget).mode)
    except (BudgetExceeded, CircuitOpen, anthropic.APIError) as exc:
        log.warning("analyst batch skipped: %s", type(exc).__name__)
    digest.submit(ctx.db, now)
    notify(ctx, now, changed, mode, personal, legal_new)
    if fresh["verified"]:
        heartbeat(ctx)
    with ctx.db.transaction() as conn:
        triage.purge_irrelevant(conn, now.isoformat(timespec="seconds"))


def notify(ctx: AppContext, now: datetime, changed: Sequence[tuple[str, object]], mode: WatchMode,
           personal: Sequence[tuple[str, object]] = (), legal_new: int = 0) -> int:
    spend = {b: (ctx.budget.spent(b), ctx.budget.cap(b)) for b in ("watch", "reconstruction")}
    map_spend = atlas_spend.month_spend(ctx.settings, ctx.clock)  # the map's own base, read only
    if map_spend is not None:
        spend["atlas"] = map_spend
    map_sites = atlas_spend.sites_to_review(ctx.settings, ctx.clock)
    with ctx.db.transaction() as conn:
        last_audit = int(get_setting(conn, "alerts_last_audit_id") or 0)
        serious = serious_event(conn)
        alerts = [
            *service.security_alerts(conn, last_audit),
            *service.verdict_alerts(conn, changed, now),
            *service.personal_alerts(conn, personal, now),
            *service.reminder_alerts(private_reminders(ctx, now), now),
            *service.legal_alerts(legal_new, now),
            *service.event_alerts(conn),
            *service.budget_alerts(conn, mode, now, serious, raise_headroom(ctx.budget)),
            *service.health_alerts(conn, now),
        ]
        weekly = weekly_health.compose(conn, now, spend, map_sites)  # the Monday health point, once a week
        if weekly is not None:
            alerts.append(weekly)
        top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit_log").fetchone()[0]
        set_setting(conn, "alerts_last_audit_id", str(top))
    composed = digest.compose(ctx.db, now)
    if composed is not None:
        week, text = composed
        alerts.append(service.Alert("digest", f"digest-{week}", text))
    return service.dispatch(ctx.db, alerts, sender(ctx), now)


def private_reminders(ctx: AppContext, now: datetime) -> int:
    """Supplier signals that reached 90 days: the count only, the reminder says nothing more."""
    if not private_service.usable(ctx.vault):
        return 0
    try:
        with ctx.db.connect() as conn:
            return len(expiring(records.read_all(conn, ctx.vault, "signal"), now.date()))
    except VaultError:
        return 0


def private_watch(ctx: AppContext) -> PrivateWatch | None:
    """In-memory rules and queries of Ma chaîne for this cycle; None when the vault key cannot be read."""
    with ctx.db.connect() as conn:
        if not private_service.usable(ctx.vault):
            return None
        try:
            chains = {mid: doc for mid, (_, doc) in private_service.latest_all(conn, ctx.vault).items()}
        except VaultError:
            return None
        return build_private_watch(conn, chains, DISRUPTION_TERMS)


def due(db: Database, now: datetime) -> bool:
    """True when the last finished cycle started more than DUE_AFTER ago (wall clock), or there is none."""
    with db.connect() as conn:
        done, tried = conn.execute(
            "SELECT MAX(CASE WHEN finished_at IS NOT NULL THEN started_at END), MAX(started_at) FROM cycles").fetchone()
    if tried and now - datetime.fromisoformat(tried) < RETRY_AFTER:
        return False
    return done is None or now - datetime.fromisoformat(done) >= DUE_AFTER


def tick(ctx: AppContext) -> CycleResult | None:
    """Scheduler entry point, every 10 minutes: a cycle only when one is due."""
    return run(ctx, only_if_due=True)


def run(ctx: AppContext, only_if_due: bool = False) -> CycleResult | None:
    if not _lock.acquire(blocking=False):
        log.info("cycle skipped: another one is running")
        return None
    try:
        now = datetime.fromtimestamp(ctx.clock.time(), UTC)
        # Checked under the lock: a tick that waited on a running cycle sees it finished and does not start another.
        if only_if_due and not due(ctx.db, now):
            return None
        http = ctx.http_client()
        try:
            result = run_cycle(ctx.db, http, get_secret, now, private=private_watch(ctx))
            price_collect.run(ctx.db, http, get_secret, now)
        finally:
            http.close()
        process(ctx, now)
        return result
    except Exception:
        log.exception("watch cycle crashed")
        return None
    finally:
        _lock.release()
