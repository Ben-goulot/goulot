"""Weekly health point of the watch (design of 13 December 2026, step 0).

No alert per source any more. Every Monday from 08:00 (local time of the Mac), or at the first pass after (the Mac
may sleep), one message written by the code, without AI, tells how the past week went: the share of successful
passes, the sources that answer, those to repair under their readable name, and the month's AI spending. Each week
is sent once (its key). The « Santé de la veille » panel of the settings shows the same in detail.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta

from goulot.alerts.service import Alert
from goulot.collect.health import FAMILY_LABELS, SourceHealth, cycle_rate, source_health

WEEKLY_KIND = "health_week"
SEND_DAY, SEND_HOUR = 0, 8  # Monday morning, local time, like the weekly digest
SUNDAY = 6
MONTHS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
          "novembre", "décembre")


def _day(d: date) -> str:
    return "1er" if d.day == 1 else str(d.day)


def period_label(monday: date) -> str:
    """« du 14 au 20 décembre », « du 28 décembre au 3 janvier »: the week from Monday to Sunday, without the year."""
    sunday = monday + timedelta(days=6)
    if monday.month == sunday.month:
        return f"du {_day(monday)} au {_day(sunday)} {MONTHS[sunday.month - 1]}"
    return f"du {_day(monday)} {MONTHS[monday.month - 1]} au {_day(sunday)} {MONTHS[sunday.month - 1]}"


def usd(value: float) -> str:
    return f"{value:.2f}".replace(".", ",") + " $"


def _silent_line(s: SourceHealth, now: datetime) -> str:
    days = max(1, (now - s.since).days) if s.since else 1
    return f"{s.name} (ne répond plus depuis {days} jour{'s' if days > 1 else ''})"


def compose(conn: sqlite3.Connection, now: datetime, spend: Mapping[str, tuple[float, float]],
            map_sites: int = 0) -> Alert | None:
    """The point due now, about the week that ended on the previous Sunday; None on Sunday and on Monday before
    08:00. `spend`: {"watch": (spent, cap), "reconstruction": (spent, cap)} of the current month, and "atlas" on a
    Mac that has a world map. `map_sites`: the sites of that map left to review."""
    local = now.astimezone()
    if local.weekday() == SUNDAY or (local.weekday() == SEND_DAY and local.hour < SEND_HOUR):
        return None
    monday = local.date() - timedelta(days=local.weekday() + 7)
    # Local midnights, each with its own offset: a week that changes to or from summer time keeps its 7 days.
    start = datetime.combine(monday, time()).astimezone()
    end = datetime.combine(monday + timedelta(days=7), time()).astimezone()
    ok, total = cycle_rate(conn, start, end)
    sources = source_health(conn, now)
    lines = [f"Goulot · santé de la veille, semaine {period_label(monday)}"]
    if total:
        lines.append(f"Veille réussie à {math.floor(100 * ok / total)} % des passages où le Mac était allumé "
                     f"({ok} sur {total}).")
    else:
        lines.append("Le Mac n'a lancé aucun passage de veille cette semaine.")
    if sources:
        answering = sum(s.answering for s in sources)
        families = list(dict.fromkeys(s.family for s in sources))  # display order: the sources come sorted
        mute = [f for f in families if not any(s.answering for s in sources if s.family == f)]
        tail = ("chaque famille en a au moins une." if not mute else "aucune ne répond pour : "
                + ", ".join(FAMILY_LABELS.get(f, "autres sources").lower() for f in mute) + ".")
        lines.append(f"Sources : {answering} sur {len(sources)} {'répond' if answering <= 1 else 'répondent'} ; "
                     f"{tail}")
    else:
        lines.append("Sources : aucune n'a tourné ces 30 derniers jours.")
    repair = ([_silent_line(s, now) for s in sources if s.state == "silent"]
              + [f"{s.name} (clé à enregistrer)" for s in sources if s.state == "missing_key"])
    lines.append(f"À réparer : {' ; '.join(repair) if repair else 'rien'}.")
    (watch_spent, watch_cap), (rebuild_spent, rebuild_cap) = spend["watch"], spend["reconstruction"]
    spending = (f"Dépense IA du mois : veille {usd(watch_spent)} sur {usd(watch_cap)} ; "
                f"reconstructions {usd(rebuild_spent)} sur {usd(rebuild_cap)}")
    if "atlas" in spend:
        map_spent, map_cap = spend["atlas"]
        spending += f" ; carte mondiale {usd(map_spent)} sur {usd(map_cap)}"
    lines.append(spending + ".")
    if map_sites:
        lines.append(f"Carte mondiale : {map_sites} site{'s' if map_sites > 1 else ''} à relire.")
    lines.append("Détail dans Réglages, « Santé de la veille ».")
    year, week, _ = monday.isocalendar()
    return Alert(WEEKLY_KIND, f"health-{year}-W{week:02d}", "\n".join(lines))
