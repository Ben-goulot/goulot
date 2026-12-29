"""How much of a product goes from one country to another, from customs figures, and the straits on the way. A flow is
never invented: a quantity the service does not give stays null, a group of countries never becomes a country, and
whatever no source says stays unknown.

Only two services are asked: Eurostat Comext for what the member states declare, always at six digits (beyond them,
Austria's declarations may not be used commercially, nor anything Switzerland and Liechtenstein declare), and the US
Census Bureau, which needs its key and publishes quantities at ten digits only."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from sqlite3 import Connection
from typing import Any
from urllib.parse import urlencode

import httpx2

from goulot.atlas import store
from goulot.atlas.products import AtlasProduct
from goulot.atlas.text import one_line
from goulot.atlas.zones import is_country
from goulot.chain.places import REGION_OF, REGION_OF_ZONE, ROUTES
from goulot.compliance.concentration import EU_MEMBERS
from goulot.db.connection import utcnow
from goulot.net.client import fetch
from goulot.prices import sources
from goulot.prices.collect import status_of
from goulot.prices.sources import PriceSourceError
from goulot.security.secrets import get_secret

COMEXT = "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data/DS-045409"
CENSUS = "https://api.census.gov/data/timeseries/intltrade/{direction}/hs"
# The member states: the only countries whose declarations are asked of Eurostat.
MEMBERS = sorted(EU_MEMBERS)
EUROSTAT_CODES = {"EL": "GR", "XS": "RS"}  # where Eurostat's codes are not those of the borders
COMEXT_FLOWS = {"import": "1", "export": "2"}
COMEXT_VALUE, COMEXT_QUANTITY = "VALUE_IN_EUROS", "QUANTITY_IN_100KG"
# The columns asked in each direction: value, quantity, its unit, country code and name, commodity code, description.
CENSUS_COLUMNS = {
    "import": ("GEN_VAL_YR", "GEN_QY1_YR", "UNIT_QY1", "CTY_CODE", "CTY_NAME", "I_COMMODITY", "I_COMMODITY_LDESC"),
    "export": ("ALL_VAL_YR", "QTY_1_YR", "UNIT_QY1", "CTY_CODE", "CTY_NAME", "E_COMMODITY", "E_COMMODITY_LDESC")}
TONNES_PER_UNIT = {"KG": 0.001, "T": 1.0}  # any other unit of the Census Bureau is no weight
# The official list of the Census Bureau's four-digit country codes: its names are spelled too many ways to be read.
CENSUS_COUNTRIES_FILE = Path(__file__).resolve().parents[1] / "data" / "census_countries.json"


@dataclass(frozen=True)
class _Flow:
    reporter: str
    partner: str
    flow: str
    quantity_t: float | None
    value: float | None
    currency: str


# One request: (its address without any key, the flows it holds, the countries it names that nobody knows).
_Answer = tuple[str, list[_Flow], set[str]]


def straits_between(origin_iso2: str, destination_iso2: str) -> list[str] | None:
    """The straits of the usual sea route, in order; None when the route is not known."""
    origin, destination = REGION_OF.get(origin_iso2), REGION_OF.get(destination_iso2)
    if origin is None or destination is None:
        return None
    if origin == destination:
        return []
    origins, destinations = _route_names(origin), _route_names(destination)
    for start in origins:
        for end in destinations:
            if (start, end) in ROUTES:
                return list(ROUTES[(start, end)])
    for start in origins:
        for end in destinations:
            if (end, start) in ROUTES:
                return ROUTES[(end, start)][::-1]
    return None


def _route_names(region: str) -> list[str]:
    """The names a region has in ROUTES, which writes a destination as a delivery zone: the Mediterranean is
    `europe_med` there."""
    return [region, *(zone for zone, of in REGION_OF_ZONE.items() if of == region and zone != region)]


def latest_complete_year(today: date) -> int:
    """Last year's figures are complete from April on."""
    return today.year - 1 if today.month >= 4 else today.year - 2


def _amount(value: Any) -> float | None:
    number = sources.number(value)
    return number if number is not None and math.isfinite(number) and number >= 0 else None


def _flow(reporter: str, partner: str, flow: str, quantity: float | None, value: float | None,
          currency: str) -> _Flow | None:
    """None when there is no trade to tell. A quantity of 0 for goods worth money is a missing one."""
    if quantity == 0 and value:
        quantity = None
    return _Flow(reporter, partner, flow, quantity, value, currency) if quantity or value else None


def _sum(parts: list[float | None]) -> float | None:
    """A sum with a part missing is no sum: it stays null."""
    known = [part for part in parts if part is not None]
    return sum(known) if len(known) == len(parts) else None


# --- Eurostat ---------------------------------------------------------------------------------------------------
def _comext_flows(data: Any, code: str, year: int, flow: str) -> list[_Flow]:
    """JSON-stat 2.0: `value` holds flat positions, row by row over the dimensions of `id`; the missing are absent."""
    values = data["value"]
    if not values:
        return []
    cells = values.items() if isinstance(values, dict) else enumerate(values)
    ids, sizes = data["id"], data["size"]
    codes = {name: {at: key for key, at in data["dimension"][name]["category"]["index"].items()} for name in ids}
    asked = {"product": code, "flow": COMEXT_FLOWS[flow], "time": str(year)}
    if (any(list(codes[name].values()) != [wanted] for name, wanted in asked.items())
            or any(size != 1 for name, size in zip(ids, sizes, strict=True)
                   if name not in ("reporter", "partner", "indicators"))):
        raise PriceSourceError("ambiguous JSON-stat dimensions")
    # (reporter, partner) -> the service's own pair of codes -> indicator: two codes may be one country.
    found: dict[tuple[str, str], dict[tuple[str, str], dict[str, float | None]]] = {}
    for position, raw in cells:
        rest, at = int(position), {}
        for name, size in zip(reversed(ids), reversed(sizes), strict=True):
            rest, index = divmod(rest, size)
            at[name] = codes[name][index]
        reporter, partner = (EUROSTAT_CODES.get(at[name], at[name]) for name in ("reporter", "partner"))
        indicator = at["indicators"]
        if (reporter in MEMBERS and partner != reporter and is_country(partner)
                and indicator in (COMEXT_VALUE, COMEXT_QUANTITY)):
            parts = found.setdefault((reporter, partner), {})
            parts.setdefault((at["reporter"], at["partner"]), {})[indicator] = _amount(raw)
    flows = []
    for (reporter, partner), parts in found.items():
        values = [amounts.get(COMEXT_VALUE) for amounts in parts.values()]
        # A quantity of 0 for goods worth money is a missing one, in each part.
        hundreds = [None if amounts.get(COMEXT_QUANTITY) == 0 and amounts.get(COMEXT_VALUE)
                    else amounts.get(COMEXT_QUANTITY) for amounts in parts.values()]
        total = _sum(hundreds)
        flows.append(_flow(reporter, partner, flow, None if total is None else total / 10, _sum(values), "EUR"))
    return [f for f in flows if f]


def _comext(http: httpx2.Client, code: str, year: int, flow: str) -> _Answer:
    query = [("format", "JSON"), ("lang", "EN"), ("freq", "A"), *(("reporter", member) for member in MEMBERS),
             ("product", code), ("flow", COMEXT_FLOWS[flow]), ("time", str(year))]
    url = f"{COMEXT}?{urlencode(query)}"
    sources.pause()
    return url, _comext_flows(sources.ok_json(fetch(http, url)), code, year, flow), set()


# --- US customs -------------------------------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _census_countries() -> dict[str, str]:
    """Four-digit code of the Census Bureau -> country code."""
    countries: dict[str, str] = json.loads(CENSUS_COUNTRIES_FILE.read_text(encoding="utf-8"))["countries"]
    return countries


def _census_flows(rows: Any, code: str, flow: str, named: Callable[[str], bool]) -> tuple[list[_Flow], set[str]]:
    """The ten-digit lines of a country added up; only the codes whose description names the product, if any does.
    A sum with a part missing is no sum: it stays null."""
    wanted = CENSUS_COLUMNS[flow]
    if not isinstance(rows, list) or not rows or not all(isinstance(row, list) for row in rows):
        raise PriceSourceError("unexpected columns")
    head = rows[0]
    if not set(wanted) <= set(head):
        raise PriceSourceError("unexpected columns")
    places = [head.index(column) for column in wanted]
    lines = []
    chosen: set[str] = set()  # read on every line: a named code without trade still rules the others out
    for row in rows[1:]:
        if len(row) < len(head):  # cut short: a country would keep a partial sum
            raise PriceSourceError("unexpected columns")
        value, quantity, unit, number, name, ten, desc = (row[place] for place in places)
        value, quantity = _amount(value), _amount(quantity)
        if str(ten).startswith(code) and named(str(desc)):
            chosen.add(str(ten))
        if str(ten).startswith(code) and (value != 0 or quantity):
            lines.append((str(number), str(name), str(ten), str(unit).upper(), value, quantity))
    totals: dict[str, list[tuple[float | None, float | None]]] = {}
    unknown: set[str] = set()
    for number, name, ten, unit, value, quantity in lines:
        # Below 1000 are groups of countries; « - » is the total.
        if (chosen and ten not in chosen) or not (number.isdecimal() and int(number) >= 1000):
            continue
        iso2 = _census_countries().get(number)
        if iso2 is None or not is_country(iso2):
            unknown.add(one_line(name, 60))
            continue
        if iso2 == "US":  # American goods coming back: as for Eurostat, no partner is the reporter itself
            continue
        tonnes = TONNES_PER_UNIT.get(unit)
        weight = None if tonnes is None or quantity is None or (quantity == 0 and value) else quantity * tonnes
        totals.setdefault(iso2, []).append((value, weight))
    flows = []
    for iso2, parts in totals.items():
        flows.append(_flow("US", iso2, flow, _sum([weight for _, weight in parts]),
                           _sum([value for value, _ in parts]), "USD"))
    return [f for f in flows if f], unknown


def _census(http: httpx2.Client, key: str, code: str, year: int, flow: str,
            named: Callable[[str], bool]) -> _Answer:
    """December's year-to-date columns: the whole year."""
    columns = CENSUS_COLUMNS[flow]
    code_column = columns[5]
    url = CENSUS.format(direction=f"{flow}s")
    query = {"get": ",".join(columns), "COMM_LVL": "HS10", code_column: f"{code}*", "time": f"{year}-12"}
    sources.pause()
    rows = sources.census_table(http, url, {**query, "key": key})
    flows, unknown = ([], set[str]()) if rows is None else _census_flows(rows, code, flow, named)
    return f"{url}?{urlencode(query)}", flows, unknown


# --- the import -------------------------------------------------------------------------------------------------
def _write(conn: Connection, product_key: str, code: str, year: int, url: str, source: str,
           flows: list[_Flow]) -> None:
    """A figure already held is left as it is, with its source: the same import twice changes nothing. A revision
    replaces: what a reporter of this answer no longer gives is removed."""
    given: dict[tuple[str, str], set[str]] = {}  # (reporter, direction) -> partners
    for f in flows:
        given.setdefault((f.reporter, f.flow), set()).add(f.partner)
    for (reporter, flow), partners in given.items():
        at_reporter = (product_key, code, year, reporter, flow)
        held = conn.execute("SELECT partner_iso2 FROM atlas_flows WHERE product_key = ? AND hs = ? AND year = ? "
                            "AND reporter_iso2 = ? AND flow = ?", at_reporter).fetchall()
        for partner in {row[0] for row in held} - partners:
            conn.execute("DELETE FROM atlas_flows WHERE product_key = ? AND hs = ? AND year = ? AND reporter_iso2 = ? "
                         "AND flow = ? AND partner_iso2 = ?", (*at_reporter, partner))
    source_id = None
    for f in flows:
        at = (product_key, code, year, f.reporter, f.partner, f.flow)
        old = conn.execute("SELECT quantity_t, value, currency FROM atlas_flows WHERE product_key = ? AND hs = ? "
                           "AND year = ? AND reporter_iso2 = ? AND partner_iso2 = ? AND flow = ?", at).fetchone()
        if old is not None and tuple(old) == (f.quantity_t, f.value, f.currency):
            continue
        if source_id is None:
            source_id = store.add_source(conn, url, store.map_source(source)["publisher"], utcnow()[:10])
        conn.execute(
            "INSERT INTO atlas_flows (product_key, hs, year, reporter_iso2, partner_iso2, flow, quantity_t, value, "
            "currency, source_id, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (product_key, hs, year, reporter_iso2, partner_iso2, flow) DO UPDATE SET "
            "quantity_t = excluded.quantity_t, value = excluded.value, currency = excluded.currency, "
            "source_id = excluded.source_id, recorded_at = excluded.recorded_at",
            (*at, f.quantity_t, f.value, f.currency, source_id, utcnow()))


def import_flows(conn: Connection, http: httpx2.Client, product: AtlasProduct, year: int, *,
                 missing: list[str] | None = None) -> int:
    """The flows of `year` under the product's customs codes; returns how many the sources give. What could not be
    read is added to `missing`, in French, never with the key; of a source's own text, only the names of the
    countries nobody knows are given. Everything is asked first, then written at once."""
    for code in product.hs:
        if not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError(f"Code douanier « {one_line(code, 20)} » : seuls les codes à 6 chiffres sont demandés.")
    said: list[str] = []
    key = get_secret("census")
    named = sources.naming(tuple(product.names.values()))
    answers: list[tuple[str, str, _Answer]] = []  # (source, code, answer)
    for code in product.hs:
        for flow in COMEXT_FLOWS:
            try:
                answers.append(("eurostat_comext", code, _comext(http, code, year, flow)))
            except Exception as exc:  # whatever a source sends must not stop the others
                said.append(f"Eurostat : {status_of(exc)}")
            if not key:  # without it the service answers a page, not figures: nothing is asked
                said.append(f"douanes américaines : {status_of(PriceSourceError('missing key'))}")
                continue
            try:
                answers.append(("us_census_trade", code, _census(http, key, code, year, flow, named)))
            except Exception as exc:
                said.append(f"douanes américaines : {status_of(exc)}")
    unknown = sorted(set().union(*(answer[2] for _, _, answer in answers)))
    if unknown:
        said.append(f"douanes américaines : pays non reconnus, laissés de côté ({', '.join(unknown)})")
    conn.execute("SAVEPOINT flows")
    try:
        for source, code, (url, flows, _) in answers:
            _write(conn, product.key, code, year, url, source, flows)
    except BaseException:
        conn.execute("ROLLBACK TO flows")
        conn.execute("RELEASE flows")
        raise
    conn.execute("RELEASE flows")
    if missing is not None:
        missing.extend(dict.fromkeys(said))
    return sum(len(answer[1]) for _, _, answer in answers)
