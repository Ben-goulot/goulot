"""Phase 3, lot 5: price readers, storage, best series, proxy index, statistics and their use downstream."""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from typing import Any

import httpx2
import pytest

from goulot.api.context import AppContext
from goulot.ledger import chain
from goulot.ledger.rules import Series
from goulot.net.allowlist import Allowlist
from goulot.net.client import build_client
from goulot.pipeline import assess
from goulot.prices import collect, sources, stats
from goulot.prices import store as prices
from tests.test_collect import NOW, validated_chain

CENSUS_HEAD = ["GEN_VAL_MO", "GEN_QY1_MO", "UNIT_QY1", "CTY_CODE", "I_COMMODITY", "I_COMMODITY_LDESC", "COMM_LVL",
               "time"]


def census_rows(rows: list[tuple[str, str, str, str, float, float]]) -> list[list[str]]:
    """The Census Bureau's answer at the ten-digit level, totals only: (code, description, unit, month, value, qty)."""
    return [CENSUS_HEAD] + [[str(v), str(q), unit, "-", code, desc, "HS10", month]
                            for code, desc, unit, month, v, q in rows]


def client(handler: Any, seen: list[httpx2.Request] | None = None) -> httpx2.Client:
    def wrapped(request: httpx2.Request) -> httpx2.Response:
        if seen is not None:
            seen.append(request)
        return handler(request)

    return build_client(Allowlist(set()), transport=httpx2.MockTransport(wrapped))


def business_days(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


# --- readers ----------------------------------------------------------------------------------------------
def test_readers() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        host = request.url.host
        if host == "api.eia.gov":
            return httpx2.Response(200, json={"response": {"data": [{"period": "2026-10-16", "value": "71.2"},
                                                                    {"period": "2026-10-17", "value": None}]}})
        if host == "api.stlouisfed.org":
            return httpx2.Response(200, json={"observations": [{"date": "2026-09-01", "value": "205.1"},
                                                               {"date": "2026-10-01", "value": "."}]})
        if host == "api.bls.gov":
            return httpx2.Response(200, json={"status": "REQUEST_SUCCEEDED", "Results": {"series": [
                {"seriesID": "WPU0614", "data": [{"year": "2026", "period": "M09", "value": "310.5"},
                                                 {"year": "2025", "period": "M13", "value": "300"}]}]}})
        if host == "api.census.gov":
            return httpx2.Response(200, json=census_rows([("2926100000", "ACRYLONITRILE", "KG", "2026-07", 2000000,
                                                           1000000), ("2926100000", "ACRYLONITRILE", "KG", "2026-08", 0, 0)]))
        if host == "ec.europa.eu":
            return httpx2.Response(200, json={"id": ["freq", "time"], "size": [1, 2], "value": {"0": 108.2, "1": 109.0},
                                              "dimension": {"time": {"category": {"index": {"2026-07": 0,
                                                                                            "2026-08": 1}}}}})
        if host == "query1.finance.yahoo.com":
            stamp = int(datetime(2026, 10, 16, 14, 30, tzinfo=NOW.tzinfo).timestamp())
            return httpx2.Response(200, json={"chart": {"result": [{"timestamp": [stamp, stamp + 86400],
                                                                    "indicators": {"quote": [{"close": [35.1, None]}]}}]}})
        if host == "stooq.com":
            return httpx2.Response(200, content=b"Date,Open,High,Low,Close,Volume\n2026-10-16,1,1,1,2.5,0\nbad,,,,,\n")
        return httpx2.Response(404)

    c = client(handler, seen)
    assert sources.eia(c, "k" * 20, "RBRTE", date(2026, 1, 1)) == [(date(2026, 10, 16), 71.2)]
    assert sources.fred(c, "k" * 20, "WPU0614", date(2026, 1, 1)) == [(date(2026, 9, 1), 205.1)]
    assert sources.bls(c, "blskey" * 4, ["WPU0614"], 2025, 2026) == {"WPU0614": [(date(2026, 9, 1), 310.5)]}
    bls_request = next(r for r in seen if r.url.host == "api.bls.gov")
    assert bls_request.method == "POST" and "blskey" not in str(bls_request.url)  # key in the body only
    assert sources.census_unit_prices(c, "c" * 40, "292610", date(2026, 1, 1)) == [(date(2026, 7, 1), 2.0, 1000000.0)]
    assert sources.eurostat(c, "sts_inpp_m", {"geo": "EU27_2020"}) == [(date(2026, 7, 1), 108.2), (date(2026, 8, 1), 109.0)]
    assert sources.yahoo(c, "TTF=F") == [(date(2026, 10, 16), 35.1)]
    assert sources.stooq(c, "cl.f") == [(date(2026, 10, 16), 2.5)]
    assert all(r.url.scheme == "https" for r in seen)


def test_customs_prices_are_read_at_ten_digits_for_the_material_itself(ctx: AppContext) -> None:
    """Checked from the Mac on 30 November 2026: at six digits the Census Bureau gives values only (quantity 0, unit
    « - »), so no unit price could ever be computed. At ten digits, one code may mix metals: only those whose
    description names the material are kept, in the unit that carries the value."""
    seen: list[httpx2.Request] = []
    gallium = [("8112921000", "UNWROUGHT GALLIUM INCL POWDERS", "KG", "2025-06", 326510, 650),
               ("8112924000", "UNWROUGHT NIOBIUM (COLUMBIUM) INCL POWDERS", "KG", "2025-06", 14985533, 294007),
               ("8112926000", "GERMANIUM UNWROUGHT", "KG", "2025-06", 1733066, 484)]
    methanol = [("2905112010", "METHANOL (METHYL ALCOHOL) IMPORTED FOR USE IN CHEMICAL PRODUCTION", "L", "2025-06",
                 9000000, 30000000), ("2905112085", "METHANOL (METHYL ALCOHOL), NESOI", "L", "2025-06", 1000000,
                                      2000000), ("2905119000", "METHANOL BLENDS", "KG", "2025-06", 10, 1)]

    def handler(request: httpx2.Request) -> httpx2.Response:
        code = request.url.params["I_COMMODITY"]
        if "key" not in request.url.params:
            return census_page("Missing Key")
        if code == "811292*":
            return httpx2.Response(200, json=census_rows(gallium))
        if code == "290511*":
            return httpx2.Response(200, json=census_rows(methanol))
        if code == "282500*":
            return httpx2.Response(204)
        return httpx2.Response(200, json=[CENSUS_HEAD, ["5", "0", "-", "-", f"{code[:6]}0000", "X", "HS10", "2025-06"]])

    c = client(handler, seen)
    info: dict[str, Any] = {}
    points = sources.census_unit_prices(c, "c" * 40, "811292", date(2025, 1, 1), ("gallium",), info)
    assert points == [(date(2025, 6, 1), 326510 / 650, 650.0)]  # about 502 USD/kg, gallium alone
    assert info == {"unit": "USD/KG", "codes": ["8112921000"], "labels": ["UNWROUGHT GALLIUM INCL POWDERS"],
                    "named": True}
    params = seen[-1].url.params
    assert params["COMM_LVL"] == "HS10" and params["CTY_CODE"] == "-" and "I_COMMODITY_LDESC" in params["get"]
    # Litres never mix with kilos: the unit that carries the value wins.
    info = {}
    (point,) = sources.census_unit_prices(c, "c" * 40, "290511", date(2025, 1, 1), ("Methanol", "méthanol"), info)
    assert point == (date(2025, 6, 1), 10000000 / 32000000, 32000000.0) and info["unit"] == "USD/L"
    # No import recorded, no quantity published, no key: said, never a silent empty series.
    info = {}
    assert sources.census_unit_prices(c, "c" * 40, "282500", date(2025, 1, 1), (), info) == []
    assert info["status"] == "aucune importation publiée à ce code"
    info = {}
    assert sources.census_unit_prices(c, "c" * 40, "281511", date(2025, 1, 1), (), info) == []
    assert info["status"] == "quantités non publiées pour ce code"
    try:
        sources.census_unit_prices(c, None, "292610", date(2025, 1, 1))
    except sources.PriceSourceError as exc:
        assert str(exc) == "missing key" and collect.status_of(exc).startswith("clé absente")
    else:
        raise AssertionError("a missing key must be an error")
    # A dropped connection is asked once more.
    calls: list[int] = []

    def flaky(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx2.ReadError("dropped")
        return httpx2.Response(200, json=census_rows(gallium[:1]))

    sources.CENSUS_RETRY_PAUSE_S, pause = 0.0, sources.CENSUS_RETRY_PAUSE_S
    try:
        assert len(sources.census_unit_prices(client(flaky), "c" * 40, "811292", date(2025, 1, 1))) == 1
    finally:
        sources.CENSUS_RETRY_PAUSE_S = pause
    assert len(calls) == 2


def test_an_empty_series_says_why_on_its_sheet(ctx: AppContext) -> None:
    material_id = validated_chain(ctx)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "api.census.gov":
            return httpx2.Response(204)
        if request.url.host == "api.eia.gov":
            return httpx2.Response(200, json={"response": {"data": [{"period": "2026-10-16", "value": 70}]}})
        return httpx2.Response(404)

    collect.run(ctx.db, client(handler), {"eia": "e" * 20}.get, NOW)  # no Census key in this keychain
    with ctx.db.connect() as conn:
        state = dict(conn.execute("SELECT id, last_status FROM instruments WHERE source IN ('us_census_trade', 'eia')"))
    assert state["us_census_trade:292610"].startswith("clé absente") and state["eia:RBRTE"] == ""
    collect.run(ctx.db, client(handler), {"eia": "e" * 20, "census": "c" * 40}.get, NOW + timedelta(days=8))
    with ctx.db.connect() as conn:
        assert conn.execute("SELECT last_status FROM instruments WHERE id = 'us_census_trade:292610'").fetchone()[0] \
            == "aucune importation publiée à ce code"
    from goulot.api.watch_routes import _link_state

    with ctx.db.connect() as conn:
        shown = _link_state(conn, "us_census_trade:292610")
    assert shown["points"] == 0 and shown["status"] == "aucune importation publiée à ce code"
    assert material_id


# --- storage, best series, proxy ---------------------------------------------------------------------------
def fill(conn: Any, iid: str, start: date, values: list[float], volume: float | None = None) -> None:
    days = business_days(start, len(values))
    prices.upsert(conn, iid, [(d, v, volume) if volume is not None else (d, v) for d, v in zip(days, values, strict=True)])


def test_best_series_and_proxy(ctx: AppContext) -> None:
    material_id = validated_chain(ctx)
    with ctx.db.transaction() as conn:
        kinds = {(r["role"], r["validated"]) for r in prices.links(conn, material_id)}
        assert ("customs", 0) in kinds and ("factor", 1) in kinds  # proposed at validation
        assert prices.best_series(conn, material_id) is None  # nothing fetched yet, no input series
        a = prices.ensure_instrument(conn, "fred", "A", "Propylène", rank=1, frequency="daily")
        b = prices.ensure_instrument(conn, "fred", "B", "Ammoniac", rank=1, frequency="daily")
        prices.link(conn, material_id, a, "input", proposed_by="user", validated=True, node_key="propylene")
        prices.link(conn, material_id, b, "input", proposed_by="user", validated=True, node_key="ammonia")
        fill(conn, a, date(2026, 1, 5), [100.0] * 10 + [110.0] * 10)
        fill(conn, b, date(2026, 1, 5), [50.0] * 20)
        proxy = prices.best_series(conn, material_id)
        assert proxy is not None and proxy.rank == 5 and proxy.points[0][1] == 100
        assert math.isclose(proxy.points[-1][1], 105.0)  # +10 % on one of two equal-weight inputs
        # A customs series with a real volume outranks the proxy; a thin one is only a weak index (rank 4).
        customs = f"us_census_trade:{'292610'}"
        fill(conn, customs, date(2025, 1, 1), [2.0] * 12, volume=0.5)
        assert prices.best_series(conn, material_id).rank == 4  # type: ignore[union-attr]
        fill(conn, customs, date(2025, 1, 1), [2.0] * 12, volume=5000)
        assert prices.best_series(conn, material_id).rank == 3  # type: ignore[union-attr]


def test_statistics() -> None:
    days = business_days(date(2025, 1, 1), 300)
    values = [100 * (1 + 0.01 * math.sin(i / 3)) for i in range(299)] + [120.0]
    s = Series(list(zip(days, values, strict=True)), 1, "daily", "test")
    st = stats.horizon_stats(s, 1)
    assert st is not None and st["materiality_pct"] > 0 and 0 < st["base_rate_up"] < 0.5
    assert stats.anomaly_z(s) is not None and stats.anomaly_z(s) > 3  # type: ignore[operator]
    ctx = stats.market_context("x", s, "USD/t", days[-6])
    assert ctx["change_5_sessions_pct"] > 15 and set(ctx["horizons"]) == {"1d", "5d", "20d"}


def test_daily_collection_and_silence(ctx: AppContext) -> None:
    validated_chain(ctx)
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "api.eia.gov":
            return httpx2.Response(200, json={"response": {"data": [{"period": "2026-10-16", "value": 70}]}})
        if request.url.host == "api.census.gov":
            return httpx2.Response(200, json=census_rows([("2926100000", "ACRYLONITRILE", "KG", "2026-07", 900, 450)]))
        return httpx2.Response(404)

    secret = {"eia": "e" * 20, "census": "c" * 40}.get
    written = collect.run(ctx.db, client(handler, seen), secret, NOW)
    assert written["eia:RBRTE"] == 1 and written["us_census_trade:292610"] == 1
    again = collect.run(ctx.db, client(handler, seen), secret, NOW + timedelta(hours=3))
    assert {k for k in again if k not in collect.SHARED_SOURCES} == set()  # not due yet
    # The exchange quote proposed for the propylene input fills its history in batches: still due meanwhile.
    assert set(again) <= {ex.source for ex in collect.EXCHANGES}
    with ctx.db.connect() as conn:
        assert "eia:RBRTE" in prices.silent_instruments(conn, date(2026, 10, 25))
        assert "us_census_trade:292610" not in prices.silent_instruments(conn, date(2026, 9, 1))


def test_market_context_reaches_the_analysis_and_outcomes(ctx: AppContext) -> None:
    from tests.test_assess import suez_event

    event_id = suez_event(ctx)
    with ctx.db.transaction() as conn:
        mid = conn.execute("SELECT material_id FROM events WHERE id = ?", (event_id,)).fetchone()[0]
        a = prices.ensure_instrument(conn, "fred", "ACN", "Acrylonitrile (test)", rank=1, frequency="daily",
                                     unit="USD/t")
        prices.link(conn, mid, a, "direct", proposed_by="user", validated=True)
        fill(conn, a, date(2025, 6, 2), [1400.0 + (i % 7) for i in range(320)])
    from goulot.llm.batch import ReplayBatchBackend

    backend = ReplayBatchBackend()
    assess.run_analyses(ctx.db, ctx.budget, None, backend, NOW, assess.Allowance())
    params = next(iter(backend.batches.values()))[0][1]
    text = params["messages"][0]["content"]
    assert "fred:ACN" in text and "materiality_pct" in text and "Aucun instrument" not in text
    # Outcomes are resolved on the best series, from the ledger alone.
    with ctx.db.transaction() as conn:
        chain.append(conn, "verdict", {"verdict": "ras", "x_weeks": None}, material_id=mid,
                     at=datetime(2026, 1, 5, 12, tzinfo=NOW.tzinfo))
    assert assess.resolve_outcomes(ctx.db, datetime(2026, 9, 1, tzinfo=NOW.tzinfo)) >= 1
    with ctx.db.connect() as conn:
        outcome = chain.entries(conn, kinds=("outcome",))[0]
    assert outcome["result"] == "correct_calm" and outcome["series"] == "Acrylonitrile (test)"
    assert json.dumps(outcome)


def test_eia_is_asked_under_the_http_library_s_name() -> None:
    """Its firewall refuses requests signed with the app's name, once the key is accepted (24 December 2026)."""
    def handler(request: httpx2.Request) -> httpx2.Response:
        if "Goulot" in request.headers["user-agent"]:
            return httpx2.Response(403, text="<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD></HTML>")
        return httpx2.Response(200, json={"response": {"data": [{"period": "2026-12-21", "value": "62.1"}]}})

    seen: list[httpx2.Request] = []
    assert sources.eia(client(handler, seen), "e" * 20, "RBRTE", date(2026, 12, 1)) == [(date(2026, 12, 21), 62.1)]
    assert [r.headers["user-agent"] for r in seen] == [f"python-httpx2/{httpx2.__version__}"]


def test_a_refused_key_is_told_from_a_refused_request() -> None:
    def said(text: str) -> str:
        return collect.status_of(sources.PriceSourceError(text))

    assert said("HTTP 403 : API_KEY_INVALID : An invalid api_key was supplied.") == "clé refusée (« ./bin/goulot setup »)"
    assert said("HTTP 401 : API_KEY_DISABLED") == "clé refusée (« ./bin/goulot setup »)"
    assert said("HTTP 403 : Access Denied") == "refus du service (HTTP 403)"
    assert said("HTTP 500 : API_KEY_INVALID") == "refus du service (HTTP 500)"


def census_page(title: str) -> httpx2.Response:
    """The Census Bureau's page about a key, its first bytes as served (read on 27 December 2026)."""
    head = (b'<html style="font-size: 14px;">\n\n<head>\n    <title>' + title.encode() + b'</title>\n'
            b'    <link rel="icon" type="image/x-icon" href="favicon.ico">\n')
    return httpx2.Response(200, content=head + b"</head>\n</html>\n", headers={"content-type": "text/html"})


def test_a_key_the_census_bureau_refuses_is_said_as_such() -> None:
    key = "c" * 40
    with pytest.raises(sources.PriceSourceError) as caught:
        sources.census_unit_prices(client(lambda r: census_page("Invalid Key")), key, "811292", date(2025, 1, 1))
    assert str(caught.value) == "refused key"
    assert collect.status_of(caught.value) == "clé refusée (« ./bin/goulot setup »)"


def test_eia_history_is_read_page_by_page() -> None:
    """The EIA API returns 5,000 rows at most per request: Brent since 1987 takes several pages."""
    days = business_days(date(1987, 5, 20), 6200)
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        offset, length = int(request.url.params["offset"]), int(request.url.params["length"])
        rows = [{"period": d.isoformat(), "value": 18.0 + i * 0.001} for i, d in enumerate(days)][offset:offset + length]
        return httpx2.Response(200, json={"response": {"data": rows}})

    points = sources.eia(client(handler, seen), "e" * 20, "RBRTE", date(1987, 1, 1))
    assert len(points) == 6200 and points[0][0] == date(1987, 5, 20) and points[-1][0] == days[-1]
    assert [r.url.params["offset"] for r in seen] == ["0", "5000"]


def test_error_reasons_are_shown_without_any_key() -> None:
    key = "FAKE" + "x" * 28  # obviously not a key: built, so that no scanner takes it for one
    assert sources.reason(b'{"error": {"code": "API_KEY_INVALID", "message": "bad"}}') == "API_KEY_INVALID : bad"
    assert sources.reason(f"Invalid Key: {key}".encode()) == "Invalid Key: …"
    assert key not in sources.reason(f'{{"error": "api_key {key} is not activated"}}'.encode())
    assert sources.reason(b"<html><body><h1>Missing Key</h1></body></html>") == "Missing Key"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(403, json={"error": f"api_key {key} not activated"})

    try:
        sources.eia(client(handler), key, "RBRTE", date(1987, 1, 1))
    except sources.PriceSourceError as exc:
        assert str(exc).startswith("HTTP 403") and key not in str(exc) and "not activated" in str(exc)
    else:
        raise AssertionError("an HTTP 403 must raise")
