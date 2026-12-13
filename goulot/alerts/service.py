"""Alerts (docs/SPEC.md, section 9): what triggers them, how they are worded, grouped and sent.

Triggers: a verdict change; a new confirmed event of severity hint ≥ 3; AI spending at 80 % and 100 % of the watch
cap (with the offer to raise it when a severity-3 event is under way); a security event; and one health alert, when
no pass succeeded for 12 hours and at least 5 passes failed in a row (about 12 hours of Mac switched on), once per
outage and for every material, instead of announcing each one's « Non vérifié », and its return to « Rien à
signaler » when it was already calm before (the end of a « Problème potentiel » or « Anticiper stock » is still said).
That alert and the Monday point are sent again at the next pass when sending failed. No alert per source: their state
is in the Monday point (weekly_health.py) and the « Santé de la veille » panel. At most one alert per material and per
hour, except « Anticiper stock ».
During the break-in, verdict alerts end with « (rodage) ». « Alertes discrètes »: no material name at all.
Texts are written by the code; titles that come from articles are clipped and neutralized; no link, no private data.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from goulot.alerts.defang import defang
from goulot.db.connection import Database, get_setting
from goulot.llm.budget import CRISIS, ECONOMY, RULES_ONLY, WatchMode

log = logging.getLogger("goulot.alerts")

THROTTLE = timedelta(hours=1)
UNVERIFIED_LIMIT = timedelta(hours=12)
UNVERIFIED_CYCLES = 5  # failed passes in a row: about 12 hours of Mac switched on, at one pass every 3 hours
UNVERIFIED_TEXT = ("Goulot : la veille ne voit plus rien depuis plus de 12 heures, alors que le Mac est allumé. "
                   "Tant que cela dure, « Rien à signaler » devient « Non vérifié ». "
                   "Le détail est dans Réglages, « Santé de la veille ».")
TITLE_CHARS = 120
RESENT_KINDS = ("unverified", "health_week")  # one message per outage or per week: a failed send is tried again
SECURITY_KINDS = {
    "unlock_blocked": "Ouverture du coffre bloquée après des échecs répétés.",
    "passkey_registered": "Une nouvelle clé d'accès a été enregistrée sur le coffre.",
    "passkey_enrollment_refused": "Tentative d'enregistrement d'une clé d'accès refusée.",
    "llm_circuit_open": "Appels à l'IA mis en pause une heure (disjoncteur).",
}


@dataclass
class Alert:
    kind: str
    dedupe_key: str
    text: str
    material_id: str | None = None
    urgent: bool = False
    # What the database keeps when it must say less than the message sent: a personal action window is a private
    # field (docs/SECURITY.md, vault), never written in clear (audit 2026-11, S-06).
    stored_text: str | None = None


Sender = Callable[[str], None]


def _name(conn: sqlite3.Connection, material_id: str) -> str:
    row = conn.execute("SELECT name FROM materials WHERE id = ?", (material_id,)).fetchone()
    return str(row[0]) if row else "une matière"


def _before_outage(conn: sqlite3.Connection, material_id: str, scope: str) -> str | None:
    """The verdict the material had before « Non vérifié »: the latest earlier one that is not « Non vérifié »."""
    row = conn.execute("SELECT verdict FROM verdicts WHERE material_id = ? AND scope = ? AND current = 0 "
                       "AND verdict != 'unverified' ORDER BY created_at DESC LIMIT 1", (material_id, scope)).fetchone()
    return str(row[0]) if row else None


def verdict_alerts(conn: sqlite3.Connection, changed: Sequence[tuple[str, object]], at: datetime) -> list[Alert]:
    out = []
    for material_id, v in changed:
        verdict = getattr(v, "verdict", "")
        previous = conn.execute(
            "SELECT verdict FROM verdicts WHERE material_id = ? AND scope = 'market' AND current = 0 "
            "ORDER BY created_at DESC LIMIT 1", (material_id,)).fetchone()
        if previous is None and verdict == "ras":
            continue  # a first « Rien à signaler » is not news
        if verdict == "unverified":
            continue  # said once, for every material, by health_alerts
        if (verdict == "ras" and previous[0] == "unverified"
                and _before_outage(conn, material_id, "market") in (None, "ras")):
            continue  # the watch is back and nothing else changed; the end of a problem during the outage is said
        row = conn.execute("SELECT break_in FROM verdicts WHERE material_id = ? AND scope = 'market' "
                           "AND current = 1", (material_id,)).fetchone()
        text = f"Goulot · {_name(conn, material_id)} : {getattr(v, 'label', verdict)}."
        window = getattr(v, "window_weeks", None)
        if verdict in ("ant", "pot") and window is not None:
            text += f" Fenêtre d'action : {max(window, 0):.0f} semaine{'s' if window >= 2 else ''}"
            text += " (délai fournisseur supposé)." if getattr(v, "window_assumed", True) else "."
        text += " Détail dans l'app."
        if row and row[0]:
            text += " (rodage)"
        out.append(Alert("verdict", f"verdict-{material_id}-{at:%Y%m%dT%H%M%S}", text, material_id,
                         urgent=verdict == "ant"))
    return out


def personal_alerts(conn: sqlite3.Connection, changed: Sequence[tuple[str, object]], at: datetime) -> list[Alert]:
    """A personal verdict is announced by the material, the verdict and the action window, with « motif dans
    l'app »: never X (with the window it would reveal the contractual lead time), never a supplier, share, stock,
    price or signal (docs/SPEC.md, section 9)."""
    out = []
    for material_id, p in changed:
        v = getattr(p, "verdict", None)
        verdict = getattr(v, "verdict", "")
        previous = conn.execute(
            "SELECT verdict FROM verdicts WHERE material_id = ? AND scope = 'personal' AND current = 0 "
            "ORDER BY created_at DESC LIMIT 1", (material_id,)).fetchone()
        if (previous is None and verdict == "ras") or verdict == "unverified":
            continue  # a first calm is not news; « non vérifié » is said once, for every material, by health_alerts
        if (verdict == "ras" and previous[0] == "unverified"
                and _before_outage(conn, material_id, "personal") in (None, "ras")):
            continue  # nor is the return of the watch, unless it ends a problem
        label = {"ant": "Anticiper stock", "pot": "Problème potentiel", "ras": "Rien à signaler"}[verdict]
        head = f"Goulot · {_name(conn, material_id)} : {label} (pour ton approvisionnement)."
        window = getattr(v, "window_weeks", None)
        window_text = ""
        if verdict in ("ant", "pot") and window is not None:
            window_text = (" Fenêtre d'action dépassée." if window < 0 else
                           f" Fenêtre d'action : {window:.0f} semaine{'s' if window >= 2 else ''}.")
        tail = " Motif dans l'app."
        row = conn.execute("SELECT break_in FROM verdicts WHERE material_id = ? AND scope = 'personal' "
                           "AND current = 1", (material_id,)).fetchone()
        if row and row[0]:
            tail += " (rodage)"
        # Sent with the window; kept without it: the window stays in the encrypted personal verdict.
        out.append(Alert("verdict", f"personal-{material_id}-{at:%Y%m%dT%H%M%S}", head + window_text + tail,
                         material_id, urgent=verdict == "ant",
                         stored_text=(head + " Fenêtre d'action dans le coffre." + tail) if window_text else None))
    return out


def reminder_alerts(expired_signals: int, at: datetime) -> list[Alert]:
    """Supplier signals at 90 days: a reminder without material, site or signal type."""
    if expired_signals <= 0:
        return []
    return [Alert("reminder", f"reminder-signals-{at:%G-W%V}",
                  "Goulot : un rappel t'attend dans l'app (coffre). Confirme ou clos ce qui doit l'être.")]


def legal_alerts(new_notices: int, at: datetime) -> list[Alert]:
    """A legal notice that concerns, or may concern, a supplier of Ma chaîne: neither the material, nor the company,
    nor the kind of judgment (with the day's public bulletin they would name the supplier). The explanation and the
    deadlines are in the vault."""
    if new_notices <= 0:
        return []
    return [Alert("legal", f"legal-{at:%Y%m%dT%H%M%S}",
                  "Goulot : une annonce légale du Bulletin officiel concerne peut-être un de tes fournisseurs. Ce "
                  "qu'elle implique, et les délais à respecter, sont dans l'app (coffre).", urgent=True)]


def event_alerts(conn: sqlite3.Connection) -> list[Alert]:
    out = []
    for e in conn.execute("SELECT id, material_id, title, place FROM public_events WHERE confirmation = 'confirmed' "
                          "AND severity_hint >= 3 AND origin IN ('news', 'policy', 'hazard', 'logistics')"):
        # public events only: an event of Ma chaîne acts through the verdict, never alone
        title = defang(str(e["title"]))[:TITLE_CHARS]
        place = f" ({defang(str(e['place']))[:60]})" if e["place"] and e["place"] != "unknown" else ""
        out.append(Alert("event", f"event-{e['id']}", f"Goulot · {_name(conn, e['material_id'])} : nouvel "
                         f"événement confirmé, {title}{place}. Détail dans l'app.", e["material_id"]))
    return out


def budget_alerts(conn: sqlite3.Connection, mode: WatchMode, at: datetime, serious_ongoing: bool,
                  headroom: float) -> list[Alert]:
    month = at.strftime("%Y-%m")
    out = []
    if mode.mode in (ECONOMY, CRISIS):
        out.append(Alert("budget", f"budget-80-{month}", f"Goulot : 80 % du plafond de veille atteint "
                         f"({mode.spent:.2f} $ sur {mode.cap:.2f} $). Mode économie : seuls les événements "
                         "corroborés sont analysés."))
    if mode.mode == RULES_ONLY:
        text = (f"Goulot : plafond de veille atteint ({mode.spent:.2f} $ sur {mode.cap:.2f} $). La veille continue "
                "par règles seules, sans IA.")
        if serious_ongoing and headroom > 0:
            text += (f" Un événement grave est en cours : tu peux relever le plafond de ce mois dans l'app "
                     f"(jusqu'à {headroom:.2f} $ de plus).")
        out.append(Alert("budget", f"budget-100-{month}", text))
    return out


def health_alerts(conn: sqlite3.Connection, at: datetime) -> list[Alert]:
    """The only immediate health alert: the whole watch sees nothing while the Mac is switched on. No pass succeeded
    for more than 12 hours (since the first pass, if none ever did), and at least UNVERIFIED_CYCLES passes failed
    since the last success: a Mac asleep all night, whose first pass on waking fails, says nothing. The key is the
    last success, so each outage is said once."""
    last_ok, first = conn.execute("SELECT MAX(CASE WHEN ok = 1 THEN started_at END), MIN(started_at) "
                                  "FROM cycles").fetchone()
    since = last_ok or first
    if since is None or at - datetime.fromisoformat(since) <= UNVERIFIED_LIMIT:
        return []
    failed = conn.execute("SELECT COUNT(*) FROM cycles WHERE ok = 0 AND started_at > ?", (last_ok or "",)).fetchone()[0]
    if failed < UNVERIFIED_CYCLES:
        return []
    return [Alert("unverified", f"unverified-{last_ok or 'never'}", UNVERIFIED_TEXT)]


def security_alerts(conn: sqlite3.Connection, since_id: int) -> list[Alert]:
    return [Alert("security", f"security-{r['id']}", f"Goulot, sécurité : {SECURITY_KINDS[r['kind']]}", urgent=True)
            for r in conn.execute("SELECT id, kind FROM audit_log WHERE id > ? ORDER BY id", (since_id,))
            if r["kind"] in SECURITY_KINDS]


def dispatch(db: Database, alerts: list[Alert], sender: Sender | None, at: datetime) -> int:
    """Record and send new alerts (once per dedupe key), at most one per material per hour unless urgent. The
    outage alert and the Monday point, whose send failed (the Mac wakes before its network), are tried again."""
    sent = 0
    with db.transaction() as conn:
        discreet = get_setting(conn, "alerts_discreet") == "1"
    for alert in alerts:
        with db.transaction() as conn:
            stored = conn.execute("SELECT sent_at, error FROM alerts WHERE dedupe_key = ?",
                                  (alert.dedupe_key,)).fetchone()
            if stored is not None and not (alert.kind in RESENT_KINDS and stored[0] is None and stored[1]):
                continue
            if alert.material_id and not alert.urgent:
                recent = conn.execute("SELECT 1 FROM alerts WHERE material_id = ? AND created_at >= ? AND sent_at "
                                      "IS NOT NULL", (alert.material_id, (at - THROTTLE).isoformat())).fetchone()
                if recent:
                    continue  # grouped: the app shows it; the next alert will carry the latest state
            text = "Goulot : un verdict a changé, ouvre l'app." if discreet and alert.material_id else alert.text
            text = defang(text)
            kept = text if discreet and alert.material_id else defang(alert.stored_text or alert.text)
            if stored is None:
                conn.execute("INSERT INTO alerts (kind, material_id, dedupe_key, text, created_at) "
                             "VALUES (?, ?, ?, ?, ?)", (alert.kind, alert.material_id, alert.dedupe_key, kept,
                                                       at.isoformat()))
            else:  # a retry: the text sent now is the one kept
                conn.execute("UPDATE alerts SET text = ? WHERE dedupe_key = ?", (kept, alert.dedupe_key))
        error = ""
        if sender is not None:
            try:
                sender(text)
            except Exception as exc:
                error = type(exc).__name__
                log.warning("alert not sent: %s", error)
        with db.transaction() as conn:
            conn.execute("UPDATE alerts SET sent_at = ?, error = ? WHERE dedupe_key = ?",
                         (at.isoformat() if sender is not None and not error else None, error, alert.dedupe_key))
        sent += int(sender is not None and not error)
    return sent
