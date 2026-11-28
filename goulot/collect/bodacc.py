"""French legal notices of collective proceedings (BODACC), read in full every working day (docs/SPEC.md, section 11,
« Annonces légales des fournisseurs »).

The State publishes, for every company placed under safeguard, receivership or liquidation, the court's judgment in
the Bulletin officiel des annonces civiles et commerciales, under the Licence Ouverte. Credit agencies watch their
clients' counterparties from it. Goulot downloads the whole day's bulletin of collective proceedings (some 800
notices a day), keeps it in the base, and matches it on the Mac with the suppliers of Ma chaîne
(`goulot/private/legal.py`). Nothing of Ma chaîne is ever sent: the question asked is « every collective proceeding
published on this day ».

Open data API of the DILA on Opendatasoft (`annonces-commerciales`), no key. A day is asked once, and again while it
is recent; the past 45 days are filled in a few days at a time. Some 1,000 notices a day, Sundays included;
sole traders and incidental decisions are not kept. `listepersonnes` and `jugement` are JSON inside a
string.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx2

from goulot.collect.base import clean_text, fold, iso
from goulot.collect.sources import SourceError, _json
from goulot.db.connection import Database

log = logging.getLogger("goulot.collect")

SOURCE = "bodacc"
RECORDS = "https://bodacc-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/annonces-commerciales/records"
PAGE = 100
MAX_OFFSET = 9900  # the service refuses an offset past 10,000: a day never has that many notices
RECENT_DAYS = 4  # a day is read again while it is this recent: notices of the day may come late
REREAD_AFTER = timedelta(hours=6)
HISTORY_DAYS = 45  # the deadlines a judgment sets run 2 and 3 months: its first weeks matter most
BACKFILL_PER_CYCLE = 5
RETENTION_DAYS = 50  # some 700 notices a day: a year would weigh 230 MB; a supplier's own notices are kept
                     # in the vault, encrypted, for a year (`goulot/private/legal.py`)
SILENT_DAYS = 7  # a week read and not one notice: the source is silent, not the economy
DETAIL_CHARS = 400

KINDS = ("safeguard", "receivership", "liquidation", "sale", "plan", "ended", "plan_failed", "closed", "claims",
         "other")
# Kept in the base: what changes, or describes, the course of a proceeding. Incidental decisions (bans on managing,
# orders) are left out, and so are sole traders: a natural person's insolvency is no business of a buyer's watch,
# and the base holds no data on private individuals.
MONTHS = {"janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6, "juillet": 7, "aout": 8,
          "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12}


# Words that say what kind of company it is, not which one: « ARKEMA FRANCE SA » and « Arkema » are the same name.
LEGAL_WORDS = frozenset({
    "sa", "sas", "sasu", "sarl", "eurl", "snc", "sca", "sci", "scop", "scea", "sel", "selarl", "selas", "sem", "gie",
    "ei", "eirl", "societe", "ste", "anonyme", "simplifiee", "responsabilite", "limitee", "actions", "par",
    "unipersonnelle", "cooperative", "compagnie", "cie", "groupe", "group", "holding", "france", "the", "et", "a",
    "de", "du", "des", "la", "le", "les", "l", "d", "en", "nom", "collectif", "inc", "ltd", "llc", "gmbh", "ag", "bv",
    "nv", "spa", "srl", "plc", "corp", "corporation", "company", "co",
})
MIN_KEY = 4


def name_key(name: str) -> str:
    """A company name reduced to what tells it apart, for matching by equality: « SAS Chimie de l'Est » → « chimie
    est ». Empty when nothing distinctive is left (« SAS »), so that it never matches."""
    text = re.sub(r"(?<![a-z])((?:[a-z]\.){2,}[a-z]?)", lambda m: m.group(1).replace(".", ""), fold(name))  # S.A.R.L.
    words = [w for w in re.findall(r"[a-z0-9]+", text) if w not in LEGAL_WORDS]
    key = " ".join(words)
    return key if len(key.replace(" ", "")) >= MIN_KEY else ""


@dataclass(frozen=True)
class Notice:
    id: str
    published: str
    kind: str
    notice_type: str
    nature: str
    judgment_date: str | None
    detail: str
    siren: str
    name: str
    name_key: str
    legal_form: str
    activity: str
    city: str
    postcode: str
    tribunal: str
    url: str


def kind_of(famille: str, nature: str) -> str:
    """The category of a judgment, from its own wording. Order matters: « conversion en liquidation de la procédure
    de redressement » is a liquidation, « plan de cession » a sale, « arrêtant le plan de redressement » a plan."""
    t = fold(f"{famille} {nature}")
    if "cloture" in t:
        return "closed"
    if "plan de cession" in t:
        return "sale"
    if "liquidation" in t:
        return "liquidation"
    if "resolution du plan" in t:
        return "plan_failed"
    if "mettant fin a la procedure" in t:
        return "ended"
    if "plan" in t and ("arret" in t or "adopt" in t or "modifi" in t or "jugement de plan" in t):
        return "plan"
    if "redressement" in t and ("ouverture" in t or "prononc" in t):
        return "receivership"
    if "sauvegarde" in t and ("ouverture" in t or "prononc" in t):
        return "safeguard"
    if "etat des creances" in t or "etat de collocation" in t:
        return "claims"
    return "other"


def cessation_date(detail: str) -> date | None:
    """« date de cessation des paiements le 18 Mai 2025 » → 2025-05-18."""
    m = re.search(r"cessation des paiements (?:le|au) (\d{1,2})(?:er)? ([a-z]+) (\d{4})", fold(detail))
    if not m or m.group(2) not in MONTHS:
        return None
    try:
        return date(int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)))
    except ValueError:
        return None


def _inner(value: Any) -> dict[str, Any]:
    """`listepersonnes`, `jugement`: JSON inside a string, or already an object, or nothing."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def _siren(record: dict[str, Any], person: dict[str, Any]) -> str:
    candidates: list[str] = []
    registre = record.get("registre")
    if isinstance(registre, list):
        candidates += [str(r) for r in registre]
    elif isinstance(registre, str):
        candidates.append(registre)
    ident = person.get("numeroImmatriculation")
    if isinstance(ident, dict):
        candidates.append(str(ident.get("numeroIdentification") or ""))
    for c in candidates:
        digits = re.sub(r"\D", "", c)
        if len(digits) == 9:
            return digits
    return ""


def parse(record: dict[str, Any], now: datetime) -> Notice | None:
    """One record of the service, or None when it is not a notice we keep: no identifier or day, a natural person
    (sole trader), or an incidental decision."""
    notice_id = str(record.get("id") or "")
    published = str(record.get("dateparution") or "")
    if not re.fullmatch(r"[A-Z0-9]{4,30}", notice_id) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", published):
        return None
    judgment = _inner(record.get("jugement"))
    people = _inner(record.get("listepersonnes")).get("personne")
    if isinstance(people, list):
        people = people[0] if people else {}
    person: dict[str, Any] = people if isinstance(people, dict) else {}
    if str(person.get("typePersonne") or "").lower() == "pp":
        return None
    found = person.get("adresseSiegeSocial") or person.get("adressePP")
    address: dict[str, Any] = found if isinstance(found, dict) else {}
    nature = clean_text(str(judgment.get("nature") or ""), 300)
    famille = clean_text(str(judgment.get("famille") or ""), 120)
    name = clean_text(str(person.get("denomination") or person.get("nomUsage") or record.get("commercant") or ""), 200)
    day = str(judgment.get("date") or "")
    url = str(record.get("url_complete") or "")
    kind = kind_of(famille, nature)
    if kind == "other":
        return None
    return Notice(
        id=notice_id, published=published, kind=kind,
        notice_type=clean_text(str(record.get("typeavis") or ""), 30), nature=nature or famille,
        judgment_date=day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else None,
        detail=clean_text(str(judgment.get("complementJugement") or ""), DETAIL_CHARS),
        siren=_siren(record, person), name=name, name_key=name_key(name),
        legal_form=clean_text(str(person.get("formeJuridique") or ""), 80),
        activity=clean_text(str(person.get("activite") or ""), 200),
        city=clean_text(str(record.get("ville") or address.get("ville") or ""), 80),
        postcode=re.sub(r"\D", "", str(record.get("cp") or address.get("codePostal") or ""))[:5],
        tribunal=clean_text(str(record.get("tribunal") or ""), 120),
        url=url if url.startswith("https://www.bodacc.fr/") else "")


def fetch_day(client: httpx2.Client, day: date, now: datetime) -> list[Notice]:
    """Every collective proceeding published on that day. An answer that cannot be read is an error."""
    where = f"familleavis=\"collective\" and dateparution=date'{day.isoformat()}'"
    out: list[Notice] = []
    offset = 0
    while True:
        data = _json(client, RECORDS, {"where": where, "limit": str(PAGE), "offset": str(offset), "order_by": "id"})
        results = data.get("results") if isinstance(data, dict) else None
        total = data.get("total_count") if isinstance(data, dict) else None
        if not isinstance(results, list) or not isinstance(total, int):
            raise SourceError("réponse sans liste d'annonces")
        if total > MAX_OFFSET + PAGE:
            raise SourceError(f"{total} annonces en un jour : plus que ce que le service laisse lire")
        out += [n for n in (parse(r, now) for r in results if isinstance(r, dict)) if n is not None]
        offset += PAGE
        if offset >= total or not results:
            return out


def _store(conn: sqlite3.Connection, day: date, notices: list[Notice], now: datetime) -> None:
    conn.executemany(
        "INSERT INTO legal_notices (id, published, kind, notice_type, nature, judgment_date, detail, siren, name, "
        "name_key, legal_form, activity, city, postcode, tribunal, url, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET kind = excluded.kind, "
        "notice_type = excluded.notice_type, nature = excluded.nature, judgment_date = excluded.judgment_date, "
        "detail = excluded.detail, siren = excluded.siren, name = excluded.name, name_key = excluded.name_key, "
        "legal_form = excluded.legal_form, "
        "activity = excluded.activity, city = excluded.city, postcode = excluded.postcode, "
        "tribunal = excluded.tribunal, url = excluded.url",
        [(n.id, n.published, n.kind, n.notice_type, n.nature, n.judgment_date, n.detail, n.siren, n.name, n.name_key,
          n.legal_form, n.activity, n.city, n.postcode, n.tribunal, n.url, iso(now)) for n in notices])
    conn.execute("INSERT INTO legal_days (day, notices, fetched_at) VALUES (?, ?, ?) ON CONFLICT (day) DO UPDATE "
                 "SET notices = excluded.notices, fetched_at = excluded.fetched_at",
                 (day.isoformat(), len(notices), iso(now)))


def due_days(conn: sqlite3.Connection, today: date, now: datetime) -> list[date]:
    """The recent days not read in the last 6 hours, then the oldest of the missing days of the past year."""
    read = {r["day"]: datetime.fromisoformat(r["fetched_at"]) for r in conn.execute(
        "SELECT day, fetched_at FROM legal_days WHERE day >= ?", ((today - timedelta(days=HISTORY_DAYS)).isoformat(),))}
    recent = [today - timedelta(days=d) for d in range(RECENT_DAYS)]
    out = [d for d in recent if d.isoformat() not in read or now - read[d.isoformat()] >= REREAD_AFTER]
    missing = [today - timedelta(days=d) for d in range(HISTORY_DAYS, RECENT_DAYS - 1, -1)
               if (today - timedelta(days=d)).isoformat() not in read]
    return out + missing[:BACKFILL_PER_CYCLE]  # the bulletin is published on Sundays too


def silent(conn: sqlite3.Connection, today: date) -> bool:
    """True when the last week was read in full and every day of it came back empty: the bulletin publishes some
    thousand notices a day, Sundays included."""
    rows = conn.execute("SELECT day, notices FROM legal_days WHERE day < ? AND day >= ? ORDER BY day DESC",
                        (today.isoformat(), (today - timedelta(days=SILENT_DAYS)).isoformat())).fetchall()
    return len(rows) == SILENT_DAYS and not any(r["notices"] for r in rows)


def collect(db: Database, client: httpx2.Client, now: datetime | None = None) -> int:
    """One cycle: the days due, then pruning past a little more than a year. Returns the notices read."""
    now = now or datetime.now(UTC)
    today = now.date()
    with db.connect() as conn:
        days = due_days(conn, today, now)
    read = 0
    for day in days:
        notices = fetch_day(client, day, now)
        with db.transaction() as conn:
            _store(conn, day, notices, now)
        read += len(notices)
    with db.transaction() as conn:
        limit = (today - timedelta(days=RETENTION_DAYS)).isoformat()
        conn.execute("DELETE FROM legal_notices WHERE published < ?", (limit,))
        conn.execute("DELETE FROM legal_days WHERE day < ?", (limit,))
        if silent(conn, today):
            raise SourceError("aucune annonce depuis une semaine : source muette")
    log.info("bodacc: days=%s notices=%s", len(days), read)
    return read
