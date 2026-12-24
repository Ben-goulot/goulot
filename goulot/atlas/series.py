"""Which price series of the map can really be read, and which one serves a product.

The list names the series of each product; only a request says whether one still answers, and since when. The check
keeps a status from a closed list and the known dates, never a price, and never reads the app's base: the series
linked to the user's materials would single them out."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from sqlite3 import Connection
from typing import Any

import httpx2

from goulot.atlas.products import SeriesSpec
from goulot.atlas.store import timestamp
from goulot.db.connection import Database
from goulot.net.client import fetch
from goulot.prices import czce, exchange_files, nbs, shfe, sources
from goulot.prices.collect import HISTORY_START, SecretGetter, status_of
from goulot.prices.sources import PriceSourceError

OK = "ok"
STOPPED = "arrêtée"
NOT_WIRED = "à brancher"
FORMAT = "format"
NO_DATA = "aucune donnée"
# Written by `census_unit_prices` in `info["status"]`, kept as they are.
CENSUS_REASONS = frozenset({"aucune importation publiée à ce code", "quantités non publiées pour ce code"})
SEVERAL_GOODS = "plusieurs produits"
UNCHECKED_WORDING = "libellé à vérifier"  # one tariff line, which does not name the product
NO_INPUT = "aucun intrant lisible"
UNKNOWN_INPUT = "intrant inconnu : "

# A series whose last point is older than this, for its rhythm, has stopped.
STOPPED_AFTER = {rhythm: timedelta(days=days) for rhythm, days in
                 (("daily", 45), ("weekly", 60), ("tenday", 60), ("monthly", 180), ("customs", 180))}
EXCEL_SOURCES = frozenset({"world_bank_pink_sheet", "eu_oil_bulletin"})
# Sources of the plan's list that nothing reads yet; any other source without a reader keeps its own name.
NOT_READ_YET = {"world_bank_pink_sheet": "Banque mondiale", "eu_oil_bulletin": "bulletin pétrolier européen",
                "acer_lng": "prix du GNL de l'ACER", "gfex": "bourse de Guangzhou"}
PROXY = "proxy"
DALIAN_HOME = "https://www.dce.com.cn/"
NEWEST_FILE_DAYS = 15  # longer than the longest closure of the Chinese exchanges
NBS_RECENT_PAGES = 5
BLS_PER_REQUEST = 50  # the service's limit with a key, and half of it without
BLS_PER_REQUEST_NO_KEY = 25
BLS_YEARS = 20  # back to the crises the map measures, and what one request gives with a key
BLS_YEARS_NO_KEY = 10
WORDING_CHARS = 80


@dataclass(frozen=True)
class SeriesCheck:
    product_key: str
    rank: int
    source: str
    series: str
    status: str
    first_date: date | None
    last_date: date | None


@dataclass(frozen=True)
class _Row:
    product_key: str
    rank: int
    source: str
    series: str
    rhythm: str
    names: tuple[str, ...]  # of the product: a customs code may cover several products
    known_last: str | None = None  # the last day an earlier check saw


@dataclass(frozen=True)
class _Seen:
    """What a run saw of one series. No status: the age of the last day decides between `ok` and `arrêtée`."""

    status: str | None = None
    first: date | None = None
    last: date | None = None


@dataclass(frozen=True)
class _Context:
    http: httpx2.Client
    secret: SecretGetter
    today: date
    progress: Callable[[str], None]

    def key(self, name: str) -> str:
        value = self.secret(name)
        if not value:
            raise PriceSourceError("missing key")
        return value

    def page(self, url: str, max_bytes: int) -> str | None:
        """One polite request; None for a page that does not exist (404)."""
        sources.pause()
        result = fetch(self.http, url, max_bytes=max_bytes)
        if result.status == 404:
            return None
        if result.status != 200:
            raise PriceSourceError(f"HTTP {result.status}")
        return result.content.decode("utf-8", errors="replace")


Reader = Callable[[_Context, list[_Row]], dict[_Row, _Seen]]


def _span(days: Iterable[date]) -> _Seen:
    found = list(days)
    return _Seen(first=min(found), last=max(found)) if found else _Seen(NO_DATA)


def _printable(text: str) -> str:
    return "".join(c for c in text if c.isprintable())[:WORDING_CHARS]


def _failed(ctx: _Context, what: str, exc: Exception) -> _Seen:
    """Said on the screen with the class of the exception, never its text: it may carry a key or the source's words."""
    status = status_of(exc)
    ctx.progress(f"{_printable(what)} : {status} ({type(exc).__name__}).")
    return _Seen(status)


def _each(ctx: _Context, rows: list[_Row], group: Callable[[_Row], Any],
          read: Callable[[_Row], _Seen]) -> dict[_Row, _Seen]:
    """One read per group of rows; its failure stops that group only."""
    done: dict[Any, _Seen] = {}
    for row in rows:
        if group(row) not in done:
            try:
                done[group(row)] = read(row)
            except Exception as exc:  # whatever a source sends must not stop the others
                done[group(row)] = _failed(ctx, f"{row.source} {row.series}", exc)
    return {row: done[group(row)] for row in rows}


# --- readers ----------------------------------------------------------------------------------------------
def _eia(ctx: _Context, rows: list[_Row]) -> dict[_Row, _Seen]:
    def read(row: _Row) -> _Seen:
        key = ctx.key("eia")
        sources.pause()
        return _span(day for day, _ in sources.eia(ctx.http, key, row.series, HISTORY_START["daily"]))

    return _each(ctx, rows, lambda row: row.series, read)


def _census(ctx: _Context, rows: list[_Row]) -> dict[_Row, _Seen]:
    def read(row: _Row) -> _Seen:
        key = ctx.key("census")
        sources.pause()
        info: dict[str, Any] = {}
        points = sources.census_unit_prices(ctx.http, key, row.series, HISTORY_START["customs"], row.names, info)
        reason = info.get("status")
        if reason in CENSUS_REASONS:
            return _Seen(reason)
        codes = info.get("codes", [])
        if codes and not info.get("named"):
            for code, label in zip(codes, info["labels"], strict=True):
                ctx.progress(f"  {_printable(code)} · {_printable(label)}")  # shown, never stored
            if not (len(row.series) == 10 and row.series.isdigit()):  # ten digits: the code was chosen by hand
                # The average of several goods is the price of none; a single line may still be another good.
                return _Seen(SEVERAL_GOODS if len(codes) > 1 else UNCHECKED_WORDING)
        return _span(point[0] for point in points)

    return _each(ctx, rows, lambda row: (row.series, row.names), read)


def _stooq(ctx: _Context, rows: list[_Row]) -> dict[_Row, _Seen]:
    def read(row: _Row) -> _Seen:
        sources.pause()
        return _span(day for day, _ in sources.stooq(ctx.http, row.series))

    return _each(ctx, rows, lambda row: row.series, read)


def _bls(ctx: _Context, rows: list[_Row]) -> dict[_Row, _Seen]:
    key = ctx.secret("bls")  # optional: the service answers without one
    codes = sorted({row.series for row in rows})
    size = BLS_PER_REQUEST if key else BLS_PER_REQUEST_NO_KEY
    span = BLS_YEARS if key else BLS_YEARS_NO_KEY
    first_year = ctx.today.year - BLS_YEARS + 1
    seen: dict[str, _Seen] = {}
    for start in range(0, len(codes), size):
        chunk = codes[start:start + size]
        days: dict[str, list[date]] = {code: [] for code in chunk}
        try:
            for year in range(first_year, ctx.today.year + 1, span):
                sources.pause()
                found = sources.bls(ctx.http, key, chunk, year, year + span - 1)
                for code in chunk:
                    days[code] += [day for day, _ in found.get(code, [])]
            seen.update({code: _span(days[code]) for code in chunk})
        except Exception as exc:  # never half a history taken for the whole
            seen.update(dict.fromkeys(chunk, _failed(ctx, f"bls_ppi {', '.join(chunk)}", exc)))
    return {row: seen[row.series] for row in rows}


def _past_days(today: date) -> list[date]:
    """One trading day a year: the 15th of March, or the next weekday."""
    days = []
    for year in range(exchange_files.HISTORY_START.year, today.year + 1):
        day = date(year, 3, 15)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        if day <= today:
            days.append(day)
    return days


def _exchange(ex: exchange_files.Exchange, label: str) -> Reader:
    """One file serves every product: the newest one, then one trading day a year back to 2016."""

    def file_of(ctx: _Context, day: date) -> dict[str, float]:
        text = ctx.page(ex.url.format(ymd=day.strftime("%Y%m%d"), year=day.year), exchange_files.MAX_BYTES)
        return {} if text is None else ex.parse(text)

    def newest(ctx: _Context) -> dict[date, dict[str, float]]:
        unreadable: ValueError | None = None
        for back in range(NEWEST_FILE_DAYS):
            day = ctx.today - timedelta(days=back)
            if day.weekday() >= 5:
                continue
            try:
                found = file_of(ctx, day)
            except ValueError as exc:  # an unreadable file: the day before may be fine
                unreadable = exc
                continue
            if found:
                return {day: found}
        if unreadable is not None:
            raise unreadable
        return {}

    def read(ctx: _Context, rows: list[_Row]) -> dict[_Row, _Seen]:
        files = newest(ctx)
        if not files:  # a closed or silent exchange says nothing about its products: the known dates stay
            return dict.fromkeys(rows, _Seen(NO_DATA))
        unread: list[str] = []
        for day in _past_days(ctx.today):
            if day in files:
                continue
            try:
                files[day] = file_of(ctx, day)
            except Exception as exc:  # a day of the past that fails only shortens the known history
                unread.append(status_of(exc))
        if unread:
            count = "1 jour passé non lu" if len(unread) == 1 else f"{len(unread)} jours passés non lus"
            ctx.progress(f"{label[0].upper()}{label[1:]} : {count} : {', '.join(sorted(set(unread)))}.")
        return {row: _span(day for day, found in files.items() if row.series in found) for row in rows}

    return read


class _NbsList:
    """The list of the Chinese releases, each page asked once."""

    def __init__(self, ctx: _Context) -> None:
        self.ctx = ctx
        self.pages: dict[int, list[tuple[str, date]] | None] = {}

    def releases(self, number: int) -> list[tuple[str, date]] | None:
        """Price releases of a list page, oldest first; None for a page that does not exist."""
        if number not in self.pages:
            url = nbs.BASE if number == 0 else f"{nbs.BASE}index_{number}.html"
            html = self.ctx.page(url, nbs.MAX_PAGE_BYTES)
            if html is None and number == 0:
                raise PriceSourceError("HTTP 404")
            self.pages[number] = None if html is None else nbs.parse_list(html, url)
        return self.pages[number]

    def prices(self, url: str, listed: date) -> tuple[date, dict[str, float]]:
        html = self.ctx.page(url, nbs.MAX_PAGE_BYTES)
        if html is None:
            raise PriceSourceError("HTTP 404")
        period, found = nbs.parse_release(html)
        return period or listed, found

    def newest(self) -> tuple[str, date] | None:
        for number in range(NBS_RECENT_PAGES):
            found = self.releases(number)
            if found is None:
                break
            if found:
                return found[-1]
        return None

    def oldest(self) -> tuple[str, date] | None:
        low, high = nbs.MIN_LIST_PAGES, nbs.MAX_LIST_PAGES - 1
        while low < high:  # the last page that exists, by halving
            middle = (low + high + 1) // 2
            if self.releases(middle) is None:
                high = middle - 1
            else:
                low = middle
        for number in range(low, -1, -1):
            found = self.releases(number)
            if found:
                return found[0]
        return None


def _nbs(ctx: _Context, rows: list[_Row]) -> dict[_Row, _Seen]:
    listing = _NbsList(ctx)
    latest = listing.newest()
    if latest is None:
        return dict.fromkeys(rows, _Seen(NO_DATA))
    last, current = listing.prices(*latest)
    if not current:  # the page changed: not a sign that the products stopped
        raise ValueError("no price table in the newest release")
    first: date | None = None
    earliest: dict[str, float] = {}
    try:
        old = listing.oldest()
        if old is not None and old[0] != latest[0]:
            first, earliest = listing.prices(*old)
    except Exception as exc:  # the newest release stands: only the history stays unknown
        ctx.progress(f"Statistiques chinoises : plus ancien communiqué non lu : {status_of(exc)}.")

    def seen(row: _Row) -> _Seen:
        if row.series in current:
            return _span([first, last] if first and row.series in earliest else [last])
        if row.series in earliest:
            return _Seen(STOPPED, first, first)
        return _Seen(STOPPED if row.known_last else NO_DATA)  # dropped since an earlier check, or never listed

    return {row: seen(row) for row in rows}


def _dalian(ctx: _Context, rows: list[_Row]) -> dict[_Row, _Seen]:
    """No reader yet: the check only says whether the site answers."""
    if ctx.page(DALIAN_HOME, exchange_files.MAX_BYTES) is None:
        raise PriceSourceError("HTTP 404")
    return dict.fromkeys(rows, _Seen(NOT_WIRED))


# source → (French name for the progress line, reader)
READERS: dict[str, tuple[str, Reader]] = {
    "eia": ("EIA", _eia),
    "bls_ppi": ("BLS", _bls),
    "us_census_trade": ("douanes américaines", _census),
    "stooq": ("Stooq", _stooq),
    czce.EXCHANGE.source: ("bourse de Zhengzhou", _exchange(czce.EXCHANGE, "bourse de Zhengzhou")),
    shfe.EXCHANGE.source: ("bourse de Shanghai", _exchange(shfe.EXCHANGE, "bourse de Shanghai")),
    nbs.SOURCE: ("statistiques chinoises", _nbs),
    "dce": ("bourse de Dalian", _dalian),
}


# --- check ------------------------------------------------------------------------------------------------
def _rows(db: Database) -> tuple[list[_Row], set[str]]:
    with db.connect() as conn:
        names = {r["key"]: tuple(json.loads(r["names_json"]).values())
                 for r in conn.execute("SELECT key, names_json FROM atlas_products")}
        rows = [_Row(r["product_key"], r["rank"], r["source"], r["series"], r["rhythm"], names[r["product_key"]],
                     r["last_date"])
                for r in conn.execute("SELECT * FROM atlas_series ORDER BY source, series, product_key")]
    return rows, set(names)


def _dated(row: _Row, seen: _Seen, today: date) -> _Seen:
    if seen.status is not None or seen.last is None:
        return seen
    return replace(seen, status=STOPPED if today - seen.last > STOPPED_AFTER[row.rhythm] else OK)


def _proxy(row: _Row, done: list[tuple[_Row, _Seen]], products: set[str]) -> _Seen:
    """Readable when an input has a real series (ranks 1 to 3) that answered in this run."""
    inputs = row.series.split("+")
    unknown = next((key for key in inputs if key not in products), None)
    if unknown is not None:
        return _Seen(UNKNOWN_INPUT + unknown)
    real = [seen for other, seen in done
            if other.product_key in inputs and other.rank <= 3 and other.source != PROXY and seen.status == OK]
    if not real:
        return _Seen(NO_INPUT)
    longest = min(real, key=lambda seen: seen.first or date.max)
    return _Seen(OK, longest.first, longest.last)


def _day(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None


def _write(db: Database, results: list[tuple[_Row, _Seen]], now: datetime) -> list[SeriesCheck]:
    """The known history only grows: the first day goes back and the last one forward, whatever the status."""
    checks = []
    with db.transaction() as conn:
        for row, seen in results:
            first = seen.first.isoformat() if seen.first else None
            last = seen.last.isoformat() if seen.last else None
            stored = conn.execute(
                "UPDATE atlas_series SET last_status = ?, first_date = MIN(COALESCE(first_date, ?), "
                "COALESCE(?, first_date)), last_date = MAX(COALESCE(last_date, ?), COALESCE(?, last_date)), "
                "checked_at = ? "
                "WHERE product_key = ? AND source = ? AND series = ? RETURNING first_date, last_date",
                (seen.status, first, first, last, last, timestamp(now), row.product_key, row.source, row.series),
            ).fetchone()
            if stored is None:  # removed meanwhile by « sync-products »
                continue
            checks.append(SeriesCheck(row.product_key, row.rank, row.source, row.series, str(seen.status),
                                      _day(stored["first_date"]), _day(stored["last_date"])))
    return checks


def check_series(db: Database, http: httpx2.Client, secret: SecretGetter, now: datetime,
                 progress: Callable[[str], None] = lambda line: None) -> list[SeriesCheck]:
    """Ask every source of the list, write what each answered as soon as it is read, and the proxies last."""
    ctx = _Context(http, secret, now.date(), progress)
    rows, products = _rows(db)
    checks: list[SeriesCheck] = []
    done: list[tuple[_Row, _Seen]] = []
    for source in sorted({row.source for row in rows}, key=lambda s: (s == PROXY, s)):
        group = [row for row in rows if row.source == source]
        label, reader = READERS.get(source, ("indices calculés", None))
        count = f"{len(group)} série{'s' if len(group) > 1 else ''}"
        if reader is None and source != PROXY:
            progress(f"Pas encore lisible : {NOT_READ_YET.get(source, _printable(source))} ({count}).")
        else:
            progress(f"Lecture : {label} ({count})…")
        if source == PROXY:
            seen = {row: _proxy(row, done, products) for row in group}
        elif reader is None:
            seen = dict.fromkeys(group, _Seen(FORMAT if source in EXCEL_SOURCES else NOT_WIRED))
        else:
            try:
                seen = reader(ctx, group)
            except Exception as exc:  # a failure of one source never stops the others
                seen = dict.fromkeys(group, _failed(ctx, source, exc))
        results = [(row, _dated(row, seen[row], ctx.today)) for row in group]
        done += results
        checks += _write(db, results, now)
    return checks


# --- choosing ---------------------------------------------------------------------------------------------
def best_series(conn: Connection, product_key: str, at: date | None = None) -> SeriesSpec | None:
    """The readable series of lowest rank (the fallback, rank 6, is the highest). With `at`, one whose known history
    covers that day, even if it stopped since. Ties: not internal first, then the longest history."""
    usable = (OK,) if at is None else (OK, STOPPED)
    found = []
    for row in conn.execute("SELECT * FROM atlas_series WHERE product_key = ?", (product_key,)):
        first, last = _day(row["first_date"]), _day(row["last_date"])
        if row["last_status"] not in usable:
            continue
        if at is not None and (first is None or last is None or not first <= at <= last):
            continue
        order = (row["rank"], row["internal"], first or date.max, row["source"], row["series"])
        found.append((order, SeriesSpec(row["rank"], row["source"], row["series"], row["rhythm"],
                                        bool(row["internal"]))))
    return min(found, key=lambda item: item[0])[1] if found else None
