"""The weekly review of the map: ten sites are drawn, the person says of each whether it is right. An error takes the
site, or the figure, out of the export and, when the reading is in doubt, sends its whole batch to be read again.

The draw depends on the base and on the week only, never on chance: whoever computes it gets the same. The queries
name their columns: the installed app reads a base that a newer working copy may have migrated further."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from sqlite3 import Connection
from typing import Any, Literal

from goulot.atlas import checks, store
from goulot.atlas.plants import confirmed_sites
from goulot.atlas.text import one_line
from goulot.chain.countries import name_fr
from goulot.db.connection import utcnow
from goulot.security.clock import Clock

DRAW_SIZE = 10
NOTE_CHARS = 500
ERROR_CODE = checks.REVIEW_ERROR
READ_KINDS = frozenset({"research", "energy", "manual"})  # read by an AI or by hand: they are reviewed first

Verdict = Literal["ok", "error", "unsure"]


class UnknownCard(Exception):
    """No card of that number."""


class AlreadyAnswered(Exception):
    """A card is answered once."""


class WrongCapacity(ValueError):
    """The capacity is not one of the card's site, or the answer names none."""


def iso_week(d: date) -> str:
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"


def current_week(clock: Clock) -> str:
    """The week of the Mac's local date."""
    return iso_week(datetime.fromtimestamp(clock.time(), UTC).astimezone().date())


# --- the draw ---------------------------------------------------------------------------------------------
def _drawable(conn: Connection) -> set[int]:
    """The sites the person may be asked about: checked, not merged, confirmed."""
    checked = {row[0] for row in conn.execute(
        "SELECT id FROM atlas_sites WHERE check_state = 'ok' AND merged_into IS NULL")}
    return checked & confirmed_sites(conn)


def _batch_sites(conn: Connection, batch_id: int) -> set[int]:
    return {row[0] for row in conn.execute(
        "SELECT id FROM atlas_sites WHERE batch_id = ? UNION SELECT site_id FROM atlas_capacities WHERE batch_id = ?",
        (batch_id, batch_id))}


def _last_error(conn: Connection, batch_id: int) -> str:
    """When the batch was last found wrong; "" for never."""
    return str(conn.execute(
        "SELECT MAX(r.answered_at) FROM atlas_reviews r JOIN atlas_sites s ON s.id = r.site_id "
        "LEFT JOIN atlas_capacities c ON c.id = r.capacity_id "
        "WHERE r.verdict = 'error' AND COALESCE(c.batch_id, s.batch_id) = ?", (batch_id,)).fetchone()[0] or "")


def _owed(conn: Connection, batch_id: int, drawable: set[int]) -> set[int]:
    """The sites of a batch being read again that no « ok » has covered since its last error."""
    since = _last_error(conn, batch_id)
    right = {row[0] for row in conn.execute(
        "SELECT site_id FROM atlas_reviews WHERE verdict = 'ok' AND answered_at > ?", (since,))}
    return (_batch_sites(conn, batch_id) & drawable) - right


def _ranked(conn: Connection, week: str) -> list[int]:
    """Every drawable site, in the order of the week's draw: those of a batch to read again not asked since its error,
    then those never reviewed (a figure out of line never asked about first), then those reviewed, the longest ago
    answered first. « Je ne sais pas » is not a review, but it is an answer: it never keeps a site ahead, or the same
    ones would come back every week."""
    drawable = _drawable(conn)
    owed: set[int] = set()
    for row in conn.execute("SELECT id FROM atlas_batches WHERE review_state = 'rereview'").fetchall():
        asked = {r[0] for r in conn.execute(
            "SELECT site_id FROM atlas_reviews WHERE verdict IS NOT NULL AND answered_at > ?",
            (_last_error(conn, row[0]),))}
        owed |= _owed(conn, row[0], drawable) - asked
    answered = {r[0] for r in conn.execute("SELECT site_id FROM atlas_reviews WHERE verdict IS NOT NULL")}
    reviewed = dict(conn.execute(  # the week of the last answer of each site judged once at least
        "SELECT site_id, MAX(week) FROM atlas_reviews WHERE verdict IS NOT NULL GROUP BY site_id "
        "HAVING SUM(verdict <> 'unsure') > 0").fetchall())
    kinds = dict(conn.execute(
        "SELECT s.id, b.kind FROM atlas_sites s JOIN atlas_batches b ON b.id = s.batch_id").fetchall())
    with_volume = {row[0] for row in conn.execute(
        "SELECT site_id FROM atlas_capacities "
        "WHERE value IS NOT NULL OR value_low IS NOT NULL OR value_high IS NOT NULL")}

    odd = checks.out_of_line(conn)
    odd_sites = {site for capacity, site in conn.execute("SELECT id, site_id FROM atlas_capacities") if capacity in odd}

    def rank(site: int) -> tuple[int, str, str]:
        order = hashlib.sha256(f"{week}:{site}".encode()).hexdigest()
        if site in owed:
            return 0, "", order
        if site in reviewed:
            return 2, reviewed[site], order
        if site in odd_sites and site not in answered:
            return 1, "0", order
        return 1, "1" if kinds[site] in READ_KINDS else "2" if site in with_volume else "3", order

    return sorted(drawable, key=rank)


def _drawn(conn: Connection, week: str) -> list[int]:
    return [row[0] for row in conn.execute("SELECT site_id FROM atlas_reviews WHERE week = ? ORDER BY id", (week,))]


def draw_week(conn: Connection, week: str, size: int = DRAW_SIZE) -> list[int]:
    """The sites of the week, drawn once. In the caller's write transaction, so that two calls give one draw."""
    if drawn := _drawn(conn, week):
        return drawn
    chosen = _ranked(conn, week)[:size]
    stamp = utcnow()
    conn.executemany("INSERT INTO atlas_reviews (week, site_id, drawn_at) VALUES (?, ?, ?)",
                     [(week, site, stamp) for site in chosen])
    return chosen


def pending_count(conn: Connection, week: str, size: int = DRAW_SIZE) -> int:
    """What is left of the week's draw, or the size of the draw to come. Reads only, so it also answers for a base
    that has no table of reviews yet."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'atlas_reviews'").fetchone():
        drawn, left = conn.execute("SELECT COUNT(*), COUNT(*) - COUNT(verdict) FROM atlas_reviews WHERE week = ?",
                                   (week,)).fetchone()
        if drawn:
            return int(left)
    return min(size, len(_drawable(conn)))


# --- an answer --------------------------------------------------------------------------------------------
def _set_issue(conn: Connection, table: str, row_id: int, note: str) -> None:
    """`table` comes from this module only. The checks keep this issue, and the row out of the export."""
    stored = conn.execute(f"SELECT issues_json FROM {table} WHERE id = ?",  # noqa: S608 # nosec B608
                          (row_id,)).fetchone()[0]
    issues = [i for i in json.loads(stored) if i.get("code") != ERROR_CODE]
    issues.append({"code": ERROR_CODE, "detail": note})
    conn.execute(f"UPDATE {table} SET check_state = 'failed', confidence = 'low', issues_json = ? "  # noqa: S608 # nosec B608
                 "WHERE id = ?", (json.dumps(issues, ensure_ascii=False), row_id))


def _read_again(conn: Connection, batch_id: int) -> None:
    conn.execute("UPDATE atlas_batches SET review_state = 'rereview' WHERE id = ?", (batch_id,))
    conn.execute("UPDATE atlas_sites SET confidence = 'low' WHERE batch_id = ?", (batch_id,))
    conn.execute("UPDATE atlas_capacities SET confidence = 'low' WHERE batch_id = ?", (batch_id,))


def _restore_confidence(conn: Connection, batch_id: int) -> None:
    """From the sources again, by the rule of the checks; what failed stays low."""
    words = checks.product_words(conn)
    sites = conn.execute("SELECT id, operator, group_name FROM atlas_sites WHERE batch_id = ? "
                         "AND check_state <> 'failed'", (batch_id,)).fetchall()
    for site in sites:
        urls = [row[0] for row in conn.execute(
            "SELECT DISTINCT s.url FROM atlas_site_sources l JOIN atlas_sources s ON s.id = l.source_id "
            "WHERE l.site_id = ?", (site["id"],))]
        conn.execute("UPDATE atlas_sites SET confidence = ? WHERE id = ?",
                     (checks.confidence(urls, site["operator"], site["group_name"], words), site["id"]))
    capacities = conn.execute(
        "SELECT c.id, s.url, t.operator, t.group_name FROM atlas_capacities c "
        "JOIN atlas_sources s ON s.id = c.source_id JOIN atlas_sites t ON t.id = c.site_id "
        "WHERE c.batch_id = ? AND c.check_state <> 'failed'", (batch_id,)).fetchall()
    for row in capacities:
        conn.execute("UPDATE atlas_capacities SET confidence = ? WHERE id = ?",
                     (checks.confidence([row["url"]], row["operator"], row["group_name"], words), row["id"]))


def _close_read_batches(conn: Connection, site_id: int) -> None:
    """A batch being read again is reviewed once each of its sites has been answered « ok » since its last error."""
    drawable = _drawable(conn)
    for row in conn.execute("SELECT id FROM atlas_batches WHERE review_state = 'rereview'").fetchall():
        if site_id in _batch_sites(conn, row[0]) and not _owed(conn, row[0], drawable):
            conn.execute("UPDATE atlas_batches SET review_state = 'reviewed' WHERE id = ?", (row[0],))
            _restore_confidence(conn, row[0])


def _reading_in_doubt(conn: Connection, batch_id: int) -> bool:
    """Whether an error says something of the whole batch. What an AI or a hand read is in doubt at once. A registry
    is read by code, so a wrong declaration is its author's: only a second site in error puts the reading in doubt."""
    if conn.execute("SELECT kind FROM atlas_batches WHERE id = ?", (batch_id,)).fetchone()[0] != "registry":
        return True
    return bool(conn.execute(
        "SELECT COUNT(DISTINCT r.site_id) FROM atlas_reviews r JOIN atlas_sites s ON s.id = r.site_id "
        "LEFT JOIN atlas_capacities c ON c.id = r.capacity_id "
        "WHERE r.verdict = 'error' AND COALESCE(c.batch_id, s.batch_id) = ?", (batch_id,)).fetchone()[0] > 1)


def answer(conn: Connection, review_id: int, verdict: Verdict, capacity_id: int | None, note: str,
           now: datetime) -> None:
    """In the caller's write transaction. `capacity_id` goes with « error » only: that figure alone is wrong."""
    found = conn.execute(
        "SELECT r.site_id, r.verdict, s.batch_id FROM atlas_reviews r JOIN atlas_sites s ON s.id = r.site_id "
        "WHERE r.id = ?", (review_id,)).fetchone()
    if found is None:
        raise UnknownCard
    if found["verdict"] is not None:
        raise AlreadyAnswered
    site_id, batch_id = found["site_id"], found["batch_id"]
    if capacity_id is not None:
        capacity = conn.execute("SELECT batch_id FROM atlas_capacities WHERE id = ? AND site_id = ?",
                                (capacity_id, site_id)).fetchone()
        if verdict != "error" or capacity is None:
            raise WrongCapacity
        batch_id = capacity["batch_id"]
    note = one_line(note, NOTE_CHARS)
    conn.execute("UPDATE atlas_reviews SET verdict = ?, capacity_id = ?, note = ?, answered_at = ? WHERE id = ?",
                 (verdict, capacity_id, note, store.timestamp(now), review_id))
    if verdict == "ok":
        conn.execute("UPDATE atlas_batches SET review_state = 'reviewed' WHERE id = ? AND review_state = 'new'",
                     (batch_id,))
        _close_read_batches(conn, site_id)
    elif verdict == "error":
        table, row_id = ("atlas_sites", site_id) if capacity_id is None else ("atlas_capacities", capacity_id)
        _set_issue(conn, table, row_id, note)
        if _reading_in_doubt(conn, batch_id):
            _read_again(conn, batch_id)


# --- the screen -------------------------------------------------------------------------------------------
def _card(conn: Connection, review_id: int, site_id: int, verdict: str | None,
          odd: dict[int, int]) -> dict[str, Any]:
    site = conn.execute("SELECT name, operator, country_iso2, city, lat, lon, precision, status, kind "
                        "FROM atlas_sites WHERE id = ?", (site_id,)).fetchone()
    capacities = []
    # A figure out of the map is not asked about again.
    for row in conn.execute(
            "SELECT c.id, c.product_key, p.names_json, c.value, c.value_low, c.value_high, c.unit, c.year, c.basis, "
            "c.process FROM atlas_capacities c JOIN atlas_products p ON p.key = c.product_key "
            "WHERE c.site_id = ? AND c.check_state <> 'failed' ORDER BY c.product_key, c.year, c.id", (site_id,)):
        item = dict(row)
        key = item.pop("product_key")
        item["product"] = json.loads(item.pop("names_json")).get("fr", key)
        item["times_next"] = odd.get(item["id"])
        capacities.append(item)
    sources = [dict(row) for row in conn.execute(
        "SELECT url, publisher, read_on, reliability FROM atlas_sources WHERE id IN "
        "(SELECT source_id FROM atlas_site_sources WHERE site_id = ? "
        "UNION SELECT source_id FROM atlas_capacities WHERE site_id = ? AND check_state <> 'failed') "
        "ORDER BY reliability DESC, url, read_on", (site_id, site_id))]
    card = {key: site[key] for key in ("name", "operator", "city", "lat", "lon", "precision", "status", "kind")}
    return {"review_id": review_id, "id": site_id, **card, "country": name_fr(site["country_iso2"]),
            "capacities": capacities, "sources": sources, "verdict": verdict}


def week_review(conn: Connection, week: str) -> dict[str, Any]:
    """The cards of the week's draw as the screen shows them, with the mentions the licences ask for."""
    rows = conn.execute("SELECT id, site_id, verdict FROM atlas_reviews WHERE week = ? ORDER BY id", (week,)).fetchall()
    odd = checks.out_of_line(conn)
    cards = [_card(conn, row["id"], row["site_id"], row["verdict"], odd) for row in rows]
    notices = [entry["attribution"] for entry in store.atlas_config()["sources"] if "attribution" in entry]
    return {"week": week, "answered": sum(card["verdict"] is not None for card in cards), "sites": cards,
            "notices": notices}
