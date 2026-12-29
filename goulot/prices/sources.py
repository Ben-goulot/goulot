"""Price series from free sources, called by the allowlist client only (docs/SPEC.md, section 6; CLAUDE.md, rule 6).

Each reader returns `(day, value)` points, or `(day, value, volume)` for customs data. Keys never sit in a log:
EIA and Census put them in the query string (redacted by the log filter), BLS in the POST body.
Not wired yet: the Chinese exchanges and the NBS ten-day prices (pages to check from the Mac), and the World Bank
monthly file (an .xlsx workbook: `goulot.net.xlsx` may read it, docs/SECURITY.md, threat 11, but nothing fetches it).
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import httpx2

from goulot.net.client import fetch, post_json

Point = tuple[date, float]

EIA_ROUTES = {"RBRTE": "petroleum/pri/spt", "RWTC": "petroleum/pri/spt", "RNGWHHD": "natural-gas/pri/fut",
              "EER_EPLLPA_PF4_Y44MB_DPG": "petroleum/pri/spt",  # propane, Mont Belvieu
              "EER_EPD2DXL0_PF4_Y35NY_DPG": "petroleum/pri/spt"}  # diesel, New York
EIA = "https://api.eia.gov/v2/{route}/data/"
# The EIA's firewall answers 403 « Access Denied » to requests signed "Goulot/…", once its gateway has accepted the key
# (tried from the Mac on 24 December 2026). The key says who is asking, and the library's own name is no disguise.
EIA_HEADERS = {"User-Agent": f"python-httpx2/{httpx2.__version__}"}
FRED = "https://api.stlouisfed.org/fred/series/observations"
BLS = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
CENSUS = "https://api.census.gov/data/timeseries/intltrade/imports/hs"
EUROSTAT = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{dataset}"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
STOOQ = "https://stooq.com/q/d/l/"


class PriceSourceError(RuntimeError):
    pass


# Terms of service of the EIA and Census Bureau APIs: requests are throttled (a key that exceeds the tolerances per
# second and per hour is suspended). One second between two requests to a keyed API; the tests set it to 0.
PAUSE_S = 1.0
EIA_PAGE_ROWS = 5000
EIA_MAX_PAGES = 10


def pause() -> None:
    if PAUSE_S > 0:
        time.sleep(PAUSE_S)


TOKEN = re.compile(r"[A-Za-z0-9_\-]{20,}")


def reason(body: bytes) -> str:
    """A short, printable reason from an error body: plain text only, any key-like token masked."""
    text = " ".join(body[:400].decode("utf-8", errors="replace").split())
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            found = data.get("error") or data
            if isinstance(found, dict) and ("code" in found or "message" in found):
                found = " : ".join(str(found[k]) for k in ("code", "message") if found.get(k))
            elif isinstance(found, dict):
                found = found.get("description") or json.dumps(found, ensure_ascii=False)
            text = str(found)
    except json.JSONDecodeError:
        text = re.sub(r"<[^>]+>", " ", text)
    return TOKEN.sub("…", " ".join(text.split()))[:120]


def ok_json(result: Any) -> Any:
    if result.status != 200:
        detail = reason(result.content or b"")
        raise PriceSourceError(f"HTTP {result.status}" + (f" : {detail}" if detail else ""))
    try:
        return json.loads(result.content)
    except json.JSONDecodeError as exc:
        raise PriceSourceError("invalid JSON") from exc


def number(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # NaN is not a price


def eia(client: httpx2.Client, key: str, series: str, start: date) -> list[Point]:
    route = EIA_ROUTES.get(series)
    if route is None:
        raise PriceSourceError("unknown EIA series")
    out = []
    for page in range(EIA_MAX_PAGES):  # the API returns 5,000 rows at most: Brent since 1987 needs 3 pages
        if page:
            pause()
        data = ok_json(fetch(client, EIA.format(route=route), headers=EIA_HEADERS, params={
            "api_key": key, "frequency": "daily", "data[0]": "value", "facets[series][]": series,
            "start": start.isoformat(), "sort[0][column]": "period", "sort[0][direction]": "asc",
            "length": str(EIA_PAGE_ROWS), "offset": str(page * EIA_PAGE_ROWS),
        }))
        rows = (data.get("response") or {}).get("data") or []
        for row in rows:
            v = number(row.get("value"))
            if v is not None and row.get("period"):
                out.append((date.fromisoformat(str(row["period"])[:10]), v))
        if len(rows) < EIA_PAGE_ROWS:
            break
    return out


def fred(client: httpx2.Client, key: str, series: str, start: date) -> list[Point]:
    data = ok_json(fetch(client, FRED, params={
        "series_id": series, "api_key": key, "file_type": "json", "observation_start": start.isoformat()}))
    out = []
    for row in data.get("observations") or []:
        v = number(row.get("value"))  # FRED writes « . » for a missing value
        if v is not None:
            out.append((date.fromisoformat(row["date"]), v))
    return out


def bls(client: httpx2.Client, key: str | None, series: list[str], start_year: int, end_year: int
        ) -> dict[str, list[Point]]:
    payload: dict[str, object] = {"seriesid": series[:50], "startyear": str(start_year), "endyear": str(end_year)}
    if key:
        payload["registrationkey"] = key
    data = ok_json(post_json(client, BLS, payload))
    if data.get("status") not in ("REQUEST_SUCCEEDED", None):
        raise PriceSourceError("BLS request not succeeded")
    out: dict[str, list[Point]] = {}
    for s in (data.get("Results") or {}).get("series") or []:
        points = []
        for row in s.get("data") or []:
            period, v = str(row.get("period", "")), number(row.get("value"))
            if period.startswith("M") and period != "M13" and v is not None:
                points.append((date(int(row["year"]), int(period[1:]), 1), v))
        out[str(s.get("seriesID"))] = sorted(points)
    return out


CENSUS_RETRY_PAUSE_S = 2.0
NO_QUANTITY_UNITS = {"", "-", "X", "NO"}  # « - » and « X »: the Census Bureau publishes no quantity for the code


def census_table(client: httpx2.Client, url: str, params: dict[str, str]) -> Any:
    """One request to the Census Bureau's trade API; None when it records no trade under that code (204)."""
    try:
        result = fetch(client, url, params=params)
    except httpx2.TransportError:  # the service drops a connection now and then: asked once more
        time.sleep(CENSUS_RETRY_PAUSE_S)
        result = fetch(client, url, params=params)
    if result.status == 204:
        return None
    if result.status == 200 and b"Missing Key" in (result.content or b"")[:200]:
        raise PriceSourceError("missing key")
    # A key it does not know: redirected to a page of its own, status 200.
    if result.status == 200 and re.search(rb"<title>\s*Invalid Key\s*</title>", (result.content or b"")[:2000], re.I):
        raise PriceSourceError("refused key")
    return ok_json(result)


def naming(names: tuple[str, ...]) -> Callable[[str], bool]:
    """Whether a customs description names one of `names`: folded, whole words; under four letters, a name says
    nothing."""
    from goulot.collect.base import fold

    wanted = [fold(n) for n in names if len(n.strip()) >= 4]

    def named(desc: str) -> bool:
        text = fold(desc)
        return any(re.search(r"(?<![a-z0-9])" + re.escape(n) + r"(?![a-z0-9])", text) for n in wanted)

    return named


def census_unit_prices(client: httpx2.Client, key: str | None, code: str, start: date,
                       names: tuple[str, ...] = (), info: dict[str, Any] | None = None
                       ) -> list[tuple[date, float, float]]:
    """US imports of a customs code, all origins together: monthly value / quantity, with the quantity as volume.

    The Census Bureau publishes quantities at the ten-digit level only (at six digits: value only, quantity 0, unit
    « - »; checked from the Mac on 30 November 2026). So the ten-digit codes under `code` are asked, totals only
    (`CTY_CODE=-`), with their description. A six-digit code may cover very different products (8112.92: gallium,
    indium, niobium, germanium…): when some descriptions name the material (`names`, folded, whole words), only those
    codes are kept; then only the unit that carries most of the value (KG, L…), so that litres never mix with kilos.
    `info` receives the unit, the codes kept and their descriptions, for the screen."""
    params = {"get": "GEN_VAL_MO,GEN_QY1_MO,UNIT_QY1,CTY_CODE,I_COMMODITY,I_COMMODITY_LDESC", "COMM_LVL": "HS10",
              "I_COMMODITY": f"{code}*", "CTY_CODE": "-", "time": f"from {start:%Y-%m}"}
    if key:
        params["key"] = key
    rows = census_table(client, CENSUS, params)
    if rows is None:  # no import recorded under that code
        if info is not None:
            info["status"] = "aucune importation publiée à ce code"
        return []
    if not isinstance(rows, list) or len(rows) < 2 or not isinstance(rows[0], list):
        return []
    head = rows[0]
    try:
        iv, iq, iu, ic, it = (head.index(n) for n in ("GEN_VAL_MO", "GEN_QY1_MO", "UNIT_QY1", "I_COMMODITY", "time"))
    except ValueError as exc:
        raise PriceSourceError("unexpected columns") from exc
    idesc = head.index("I_COMMODITY_LDESC") if "I_COMMODITY_LDESC" in head else None
    lines = []
    for r in rows[1:]:
        if not isinstance(r, list) or len(r) < len(head):
            continue
        value, qty = number(r[iv]), number(r[iq])
        if value is None or qty is None:
            continue
        lines.append((str(r[ic]), str(r[idesc]) if idesc is not None else "", str(r[iu]).upper(), str(r[it]), value,
                      qty))
    named = naming(names)
    codes = {c for c, d, *_ in lines if named(d)}
    chosen = [ln for ln in lines if ln[0] in codes] if codes else lines
    by_unit: dict[str, float] = {}
    for _, _, unit, _, value, qty in chosen:
        if unit not in NO_QUANTITY_UNITS and qty > 0:
            by_unit[unit] = by_unit.get(unit, 0.0) + value
    if not by_unit:
        if info is not None:
            info["status"] = "quantités non publiées pour ce code"
        return []
    unit = max(by_unit, key=lambda u: by_unit[u])
    months: dict[date, list[float]] = {}
    kept: dict[str, str] = {}
    for c, d, u, t, value, qty in chosen:
        if u != unit or qty <= 0 or not re.fullmatch(r"\d{4}-\d{2}", t):
            continue
        month = date.fromisoformat(t + "-01")
        months.setdefault(month, [0.0, 0.0])
        months[month][0] += value
        months[month][1] += qty
        kept[c] = d
    if info is not None:
        info.update({"unit": f"USD/{unit}", "codes": sorted(kept), "labels": [kept[c][:120] for c in sorted(kept)],
                     "named": bool(codes)})
    return sorted((m, v / q, q) for m, (v, q) in months.items() if q > 0)


def eurostat(client: httpx2.Client, dataset: str, filters: dict[str, str]) -> list[Point]:
    """JSON-stat 2.0 with every dimension but time fixed by `filters`."""
    data = ok_json(fetch(client, EUROSTAT.format(dataset=dataset), params={"format": "JSON", "lang": "EN",
                                                                              **filters}))
    dims = data.get("id") or []
    sizes = data.get("size") or []
    if "time" not in dims or any(s != 1 for d, s in zip(dims, sizes, strict=False) if d != "time"):
        raise PriceSourceError("ambiguous JSON-stat dimensions")
    periods = data["dimension"]["time"]["category"]["index"]
    values = data.get("value") or {}
    out = []
    for period, i in periods.items():
        v = number(values.get(str(i)) if isinstance(values, dict) else (values[i] if i < len(values) else None))
        if v is not None and len(period) == 7:  # 2025-08 (monthly); « 2025M08 » in some datasets
            out.append((date.fromisoformat(period + "-01"), v))
        elif v is not None and "M" in period:
            year, month = period.split("M")
            out.append((date(int(year), int(month), 1), v))
    return sorted(out)


def yahoo(client: httpx2.Client, symbol: str, range_: str = "10y") -> list[Point]:
    data = ok_json(fetch(client, YAHOO.format(symbol=symbol), params={"range": range_, "interval": "1d"}))
    result = ((data.get("chart") or {}).get("result") or [None])[0]
    if not result:
        raise PriceSourceError("no chart result")
    stamps = result.get("timestamp") or []
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    out = []
    for t, c in zip(stamps, closes, strict=False):
        v = number(c)
        if v is not None:
            out.append((datetime.fromtimestamp(int(t), UTC).date(), v))
    return out


def stooq(client: httpx2.Client, symbol: str) -> list[Point]:
    result = fetch(client, STOOQ, params={"s": symbol, "i": "d"})
    if result.status != 200:
        raise PriceSourceError(f"HTTP {result.status}")
    out = []
    for row in csv.DictReader(io.StringIO(result.content.decode("utf-8", "replace"))):
        v = number(row.get("Close"))
        if v is not None and row.get("Date"):
            try:
                out.append((date.fromisoformat(row["Date"]), v))
            except ValueError:
                continue
    return out
