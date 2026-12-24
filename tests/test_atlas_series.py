"""Price series of the map: what each source really answers, and which series serves a product."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest

from goulot.atlas import store
from goulot.atlas.products import AtlasProduct, SeriesSpec
from goulot.atlas.series import SeriesCheck, best_series, check_series
from goulot.cli import atlas as atlas_cli
from goulot.cli import main as cli
from goulot.db.connection import Database
from goulot.prices import nbs, sources
from goulot.prices.sources import EIA_ROUTES
from goulot.settings import Settings
from tests.atlas_helpers import NOW, atlas_db
from tests.test_prices import census_rows, client

TODAY = NOW.date()  # Wednesday 23 December 2026
KEYS = {"eia": "e" * 20, "bls": "b" * 20, "census": "c" * 40}


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "CENSUS_RETRY_PAUSE_S", 0.0)


def spec(rank: int, source: str, series: str, rhythm: str = "daily") -> SeriesSpec:
    return SeriesSpec(rank, source, series, rhythm, source in ("czce", "shfe_ine", "dce", "gfex", "stooq"))


def product(key: str, *specs: SeriesSpec) -> AtlasProduct:
    return AtlasProduct(key=key, cas=None, names={"fr": f"nom {key}", "en": key}, hs=(), unit="t/y", registries={},
                        series=specs, family="base", priority=3, target_pct=None, main_zone="europe",
                        share_basis="own", form="", form_factors={})


def base(tmp_path: Path, *products: AtlasProduct) -> Database:
    db = atlas_db(tmp_path)
    with db.transaction() as conn:
        store.sync_products(conn, products, NOW)
    return db


def run(db: Database, handler: Any, seen: list[httpx2.Request] | None = None,
        keys: dict[str, str] | None = None) -> dict[tuple[str, str], SeriesCheck]:
    found = check_series(db, client(handler, seen), (KEYS if keys is None else keys).get, NOW)
    return {(c.product_key, c.series): c for c in found}


def see(db: Database, key: str, source: str, status: str | None, first: str | None = None,
        last: str | None = None) -> None:
    """What a check left in the base."""
    with db.transaction() as conn:
        conn.execute("UPDATE atlas_series SET last_status = ?, first_date = ?, last_date = ? "
                     "WHERE product_key = ? AND source = ?", (status, first, last, key, source))


def best(db: Database, key: str, at: date | None = None) -> str | None:
    with db.connect() as conn:
        found = best_series(conn, key, at)
    return None if found is None else found.source


def eia_answer(*days: date) -> httpx2.Response:
    return httpx2.Response(200, json={"response": {"data": [{"period": d.isoformat(), "value": "1.5"}
                                                            for d in days]}})


def czce_file(*codes: str) -> str:
    return "Contract|Prev|Open|High|Low|Close|Settle|C1|C2|Volume|OI\n" + "".join(
        f"{code}701|1|1|1|1|1|2500|0|0|10|900\n" for code in codes)


def release(year: int, month: int, part: str, *names: str) -> str:
    rows = "".join(f"<tr><td>{n}（优等品）</td><td>吨</td><td>2500</td><td>1</td><td>0</td></tr>" for n in names)
    return f"<title>{year}年{month}月{part}旬{nbs.TITLE}</title><table>{rows}</table>"


def release_link(year: int, month: int, part: str) -> str:
    return (f'<a href="./{year}{month:02d}/t{year}{month:02d}_{"上中下".index(part) + 1}.html">'
            f"{year}年{month}月{part}旬{nbs.TITLE}</a>")


# --- choosing ---------------------------------------------------------------------------------------------
def test_best_series_prefers_lowest_rank_that_answers(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "A"), spec(2, "nbs_china_prices", "methanol", "tenday")))
    see(db, "x", "eia", "refus du service (HTTP 403)")
    see(db, "x", "nbs_china_prices", "ok")
    with db.connect() as conn:
        assert best_series(conn, "x") == spec(2, "nbs_china_prices", "methanol", "tenday")
    assert best(db, "unknown") is None


def test_fallback_series_only_when_nothing_else(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "A"), spec(5, "proxy", "y"), spec(6, "stooq", "s")))
    see(db, "x", "eia", "service injoignable")
    see(db, "x", "stooq", "ok")
    see(db, "x", "proxy", "ok")
    assert best(db, "x") == "proxy"
    see(db, "x", "proxy", "aucun intrant lisible")
    assert best(db, "x") == "stooq"


def test_best_series_at_past_date_needs_history(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "A"), spec(3, "us_census_trade", "999901", "customs")))
    see(db, "x", "eia", "ok", "2023-01-02", "2026-12-22")
    see(db, "x", "us_census_trade", "ok", "2010-01-01", "2026-10-01")
    assert best(db, "x", date(2021, 2, 15)) == "us_census_trade"
    assert best(db, "x", date(2024, 2, 15)) == "eia"
    assert best(db, "x", date(2009, 12, 31)) is None
    see(db, "x", "eia", "ok", None, "2026-12-22")  # an unknown first day is never chosen for the past
    assert best(db, "x", date(2024, 2, 15)) == "us_census_trade"


def test_best_series_ties_do_not_depend_on_row_order(tmp_path: Path) -> None:
    specs = (spec(1, "czce", "MA"), spec(1, "eia", "B"), spec(1, "eia", "A"), spec(1, "nbs_china_prices", "urea"))
    for index, order in enumerate((specs, specs[::-1])):
        db = base(tmp_path / str(index), product("x", *order))
        for source in ("czce", "eia", "nbs_china_prices"):
            see(db, "x", source, "ok")
        with db.connect() as conn:  # not internal first; then source and series in alphabetical order
            assert best_series(conn, "x") == spec(1, "eia", "A")
        see(db, "x", "nbs_china_prices", "ok", "2015-01-10", "2026-12-20")
        assert best(db, "x") == "nbs_china_prices"  # the earliest first day, unknown ones last


# --- checking ---------------------------------------------------------------------------------------------
def test_eia_spot_routes_for_propane_and_diesel() -> None:
    assert EIA_ROUTES["EER_EPLLPA_PF4_Y44MB_DPG"] == EIA_ROUTES["EER_EPD2DXL0_PF4_Y35NY_DPG"] == "petroleum/pri/spt"


def test_check_series_statuses_from_simulated_transport(tmp_path: Path) -> None:
    codes = ("100001", "100002", "100003", "100004", "100005")
    db = base(tmp_path, *[product(f"p{c[-1]}", spec(3, "us_census_trade", c, "customs")) for c in codes])

    def handler(request: httpx2.Request) -> httpx2.Response:
        code = request.url.params["I_COMMODITY"][:-1]
        if code == "100001":
            return httpx2.Response(200, json=census_rows([("1000010000", "NOM P1", "KG", "2026-09", 10, 5),
                                                          ("1000010000", "NOM P1", "KG", "2026-10", 10, 5)]))
        if code == "100002":
            return httpx2.Response(204)
        if code == "100003":
            return httpx2.Response(404)
        if code == "100004":
            raise httpx2.ConnectTimeout("too slow")
        return httpx2.Response(200, json=census_rows([("1000050000", "X", "-", "2026-10", 10, 0)]))

    found = run(db, handler)
    assert [found[f"p{c[-1]}", c].status for c in codes] == [
        "ok", "aucune importation publiée à ce code", "refus du service (HTTP 404)", "service injoignable",
        "quantités non publiées pour ce code"]
    ok = found["p1", "100001"]
    assert (ok.rank, ok.source, ok.first_date, ok.last_date) == (3, "us_census_trade", date(2026, 9, 1),
                                                                  date(2026, 10, 1))
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM atlas_series WHERE series = '100001'").fetchone()
        assert (row["last_status"], row["first_date"], row["last_date"]) == ("ok", "2026-09-01", "2026-10-01")
        assert row["checked_at"].startswith("2026-12-23")


def test_sources_without_a_reader_are_not_asked(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "acer_lng", "a"), spec(1, "gfex", "b"), spec(1, "comtrade", "c"),
                                spec(1, "eu_oil_bulletin", "d", "weekly")))
    seen: list[httpx2.Request] = []
    found = run(db, lambda request: httpx2.Response(500), seen)
    assert [found["x", s].status for s in "abcd"] == ["à brancher"] * 3 + ["format"] and seen == []


def test_dalian_is_asked_for_its_home_page_only(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "dce", "BZ")), product("y", spec(1, "dce", "PP")))
    seen: list[httpx2.Request] = []
    found = run(db, lambda request: httpx2.Response(200, text="<html></html>"), seen)
    assert found["x", "BZ"].status == found["y", "PP"].status == "à brancher"
    assert [str(r.url) for r in seen] == ["https://www.dce.com.cn/"]
    assert run(db, lambda request: httpx2.Response(412))["x", "BZ"].status == "refus du service (HTTP 412)"


def test_proxy_series_ok_when_one_input_has_a_real_series(tmp_path: Path) -> None:
    db = base(tmp_path, product("a", spec(3, "comtrade", "1", "monthly")),
              product("b", spec(2, "eia", "RBRTE"), spec(1, "eia", "RWTC")),
              product("x", spec(5, "proxy", "a+b")))

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.params["facets[series][]"] == "RBRTE":
            return eia_answer(date(2001, 1, 2), date(2026, 12, 21))
        return eia_answer(date(2010, 1, 4), date(2026, 12, 22))

    proxy = run(db, handler)["x", "a+b"]
    assert (proxy.status, proxy.first_date, proxy.last_date) == ("ok", date(2001, 1, 2), date(2026, 12, 21))


def test_proxy_is_read_after_its_inputs(tmp_path: Path) -> None:
    db = base(tmp_path, product("a", spec(3, "us_census_trade", "9999010000", "customs")),
              product("x", spec(5, "proxy", "a")))
    rows = census_rows([("9999010000", "X", "KG", "2026-10", 10, 5)])
    assert run(db, lambda request: httpx2.Response(200, json=rows))["x", "a"].status == "ok"


def test_proxy_refuses_an_input_of_rank_4(tmp_path: Path) -> None:
    db = base(tmp_path, product("a", spec(4, "eia", "RBRTE")), product("x", spec(5, "proxy", "a")))
    found = run(db, lambda request: eia_answer(date(2026, 12, 21)))
    assert found["a", "RBRTE"].status == "ok" and found["x", "a"].status == "aucun intrant lisible"


def test_proxy_never_reads_another_proxy(tmp_path: Path) -> None:
    db = base(tmp_path, product("a", spec(3, "eia", "RBRTE")), product("b", spec(5, "proxy", "a")),
              product("c", spec(6, "eia", "RWTC")), product("x", spec(5, "proxy", "b+c")))
    found = run(db, lambda request: eia_answer(date(2026, 12, 21)))
    assert found["b", "a"].status == "ok"
    assert found["x", "b+c"].status == "aucun intrant lisible" and found["x", "b+c"].first_date is None


def test_proxy_naming_an_unknown_product_is_reported(tmp_path: Path) -> None:
    db = base(tmp_path, product("a", spec(3, "eia", "RBRTE")), product("x", spec(5, "proxy", "a+unobtainium")))
    found = run(db, lambda request: eia_answer(date(2026, 12, 21)))
    assert found["x", "a+unobtainium"].status == "intrant inconnu : unobtainium"


def test_xlsx_series_reported_as_format_until_the_reader_exists(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "world_bank_pink_sheet", "Urea", "monthly")))
    seen: list[httpx2.Request] = []
    assert run(db, lambda request: httpx2.Response(200), seen)["x", "Urea"].status == "format" and seen == []


def test_history_asked_from_the_start(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE"), spec(3, "us_census_trade", "999901", "customs")))
    seen: list[httpx2.Request] = []
    run(db, lambda request: httpx2.Response(204), seen)
    asked = {r.url.host: r.url.params for r in seen}
    assert asked["api.eia.gov"]["start"] == "1987-01-01"
    assert asked["api.census.gov"]["time"] == "from 2013-01"


def test_a_pause_comes_before_each_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE"), spec(3, "us_census_trade", "999901", "customs"),
                                spec(6, "stooq", "s"), spec(1, "czce", "MA"), spec(4, "bls_ppi", "W"),
                                spec(2, "nbs_china_prices", "urea"), spec(1, "dce", "BZ")))
    events: list[str] = []
    monkeypatch.setattr(sources, "pause", lambda: events.append("pause"))

    def handler(request: httpx2.Request) -> httpx2.Response:
        events.append("request")
        return httpx2.Response(404)

    run(db, handler)
    assert events.count("request") >= 7 and events == ["pause", "request"] * (len(events) // 2)


def test_daily_file_is_read_once_for_every_product(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "czce", "MA")), product("y", spec(1, "czce", "UR")))
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if "20261223" in request.url.path:
            return httpx2.Response(404)  # not published yet
        return httpx2.Response(200, text=czce_file("MA", "UR"))

    found = run(db, handler, seen)
    assert found["x", "MA"].status == found["y", "UR"].status == "ok"
    assert found["x", "MA"].last_date == date(2026, 12, 22)
    paths = [r.url.path for r in seen]
    assert len(paths) == len(set(paths)) == 2 + 11  # today, yesterday, one day a year from 2016 to 2026


def test_first_date_of_a_quote_is_the_first_probed_day_that_lists_it(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "czce", "MA")), product("y", spec(1, "czce", "PL")))
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        year = int(request.url.path.split("/")[-2][:4])
        return httpx2.Response(200, text=czce_file("MA", "PL") if year >= 2024 else czce_file("MA"))

    found = run(db, handler, seen)
    assert found["y", "PL"].first_date == date(2024, 3, 15) and found["x", "MA"].first_date == date(2016, 3, 15)
    assert any("20200316" in r.url.path for r in seen)  # 15 March 2020 is a Sunday


def test_unreadable_daily_files_are_said_so(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "czce", "MA")))
    seen: list[httpx2.Request] = []
    assert run(db, lambda request: httpx2.Response(200, text="<html>no</html>"), seen)["x", "MA"].status \
        == "réponse illisible"
    assert run(db, lambda request: httpx2.Response(404))["x", "MA"].status == "aucune donnée"


@pytest.mark.parametrize(("away", "status"), [(10, "ok"), (20, "aucune donnée")])
def test_closed_exchange_is_not_a_stopped_one(tmp_path: Path, away: int, status: str) -> None:
    db = base(tmp_path, product("x", spec(1, "czce", "MA")))
    closed_since = TODAY - timedelta(days=away)

    def handler(request: httpx2.Request) -> httpx2.Response:
        day = date.fromisoformat(request.url.path.split("/")[-2])
        return httpx2.Response(404) if day > closed_since else httpx2.Response(200, text=czce_file("MA"))

    see(db, "x", "czce", "ok", "2016-03-15", "2026-12-01")
    found = run(db, handler)["x", "MA"]
    assert found.status == status
    assert found.first_date == date(2016, 3, 15) and found.last_date is not None
    assert found.last_date >= date(2026, 12, 1)
    if away == 20:
        assert found.last_date == date(2026, 12, 1)  # left as it was


def test_bls_series_are_asked_in_one_request(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(4, "bls_ppi", "WPU06", "monthly")),
              product("y", spec(4, "bls_ppi", "WPU06", "monthly"), spec(4, "bls_ppi", "WPU07", "monthly")))
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"status": "REQUEST_SUCCEEDED", "Results": {"series": [
            {"seriesID": "WPU06", "data": [{"year": "2026", "period": "M11", "value": "3"},
                                           {"year": "2017", "period": "M01", "value": "2"}]},
            {"seriesID": "WPU07", "data": []}]}})

    found = run(db, handler, seen)
    assert [json.loads(r.content) for r in seen] == [
        {"seriesid": ["WPU06", "WPU07"], "startyear": "2007", "endyear": "2026", "registrationkey": KEYS["bls"]}]
    assert found["x", "WPU06"].status == found["y", "WPU06"].status == "ok"
    assert found["y", "WPU06"].first_date == date(2017, 1, 1) and found["y", "WPU07"].status == "aucune donnée"


def test_bls_without_a_key_asks_twenty_years_in_two_halves(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(4, "bls_ppi", "WPU06", "monthly")))
    seen: list[httpx2.Request] = []
    refused: set[str] = set()

    def handler(request: httpx2.Request) -> httpx2.Response:
        start = json.loads(request.content)["startyear"]
        if start in refused:
            return httpx2.Response(500)
        year = "2008" if start == "2007" else "2026"
        return httpx2.Response(200, json={"status": "REQUEST_SUCCEEDED", "Results": {"series": [
            {"seriesID": "WPU06", "data": [{"year": year, "period": "M11", "value": "3"}]}]}})

    found = run(db, handler, seen, keys={})  # no key is not an error
    assert [(json.loads(r.content)["startyear"], json.loads(r.content)["endyear"]) for r in seen] == [
        ("2007", "2016"), ("2017", "2026")]
    assert (found["x", "WPU06"].first_date, found["x", "WPU06"].last_date) == (date(2008, 11, 1), date(2026, 11, 1))
    for half in ("2007", "2017"):  # never half a history taken for the whole
        refused.clear()
        refused.add(half)
        assert run(db, handler, keys={})["x", "WPU06"].status == "refus du service (HTTP 500)"


def test_bls_splits_what_the_service_would_refuse(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", *[spec(4, "bls_ppi", f"S{i:02}", "monthly") for i in range(30)]))
    seen: list[httpx2.Request] = []
    run(db, lambda request: httpx2.Response(200, json={"status": "REQUEST_SUCCEEDED"}), seen, keys={})
    assert [len(json.loads(r.content)["seriesid"]) for r in seen] == [25, 25, 5, 5]
    seen.clear()
    run(db, lambda request: httpx2.Response(200, json={"status": "REQUEST_SUCCEEDED"}), seen)
    assert len(seen) == 1


def test_nbs_first_date_comes_from_the_oldest_release(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(2, "nbs_china_prices", "methanol", "tenday")),
              product("y", spec(2, "nbs_china_prices", "styrene", "tenday")),
              product("z", spec(2, "nbs_china_prices", "lfp", "tenday")))
    # A list of 30 pages: the price releases are on the first and the second to last, the last one has none.
    pages = {0: release_link(2026, 12, "上") + release_link(2026, 12, "中"),
             28: release_link(2022, 1, "下") + release_link(2022, 1, "中")}
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        name = request.url.path.removeprefix("/sj/zxfb/")
        if name == "202612/t202612_2.html":
            return httpx2.Response(200, text=release(2026, 12, "中", "甲醇", "磷酸铁锂"))
        if name == "202201/t202201_2.html":
            return httpx2.Response(200, text=release(2022, 1, "中", "甲醇", "苯乙烯"))
        number = 0 if not name else int(name.removeprefix("index_").removesuffix(".html"))
        return httpx2.Response(200, text=pages.get(number, "")) if number < 30 else httpx2.Response(404)

    found = run(db, handler, seen)
    methanol, styrene, lfp = found["x", "methanol"], found["y", "styrene"], found["z", "lfp"]
    assert (methanol.status, methanol.first_date, methanol.last_date) == ("ok", date(2022, 1, 20), date(2026, 12, 20))
    assert (styrene.status, styrene.first_date, styrene.last_date) == ("arrêtée", date(2022, 1, 20),
                                                                      date(2022, 1, 20))
    assert (lfp.status, lfp.first_date) == ("ok", date(2026, 12, 20))  # never seen before
    paths = [r.url.path for r in seen]
    assert len(paths) == len(set(paths))


def test_release_without_a_price_table_is_unreadable_not_stopped(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(2, "nbs_china_prices", "methanol", "tenday")))

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=release_link(2026, 12, "中") if request.url.path == "/sj/zxfb/" else "<html>")

    assert run(db, handler)["x", "methanol"].status == "réponse illisible"


@pytest.mark.parametrize(("rhythm", "days"), [("daily", 45), ("weekly", 60), ("tenday", 60), ("monthly", 180),
                                              ("customs", 180)])
def test_series_too_old_for_its_rhythm_is_stopped(tmp_path: Path, rhythm: str, days: int) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE", rhythm)))
    for age, status in ((days, "ok"), (days + 1, "arrêtée")):
        day = TODAY - timedelta(days=age)
        assert run(db, lambda request, day=day: eia_answer(day))["x", "RBRTE"].status == status


def test_stopped_series_serves_the_past_only(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE")))
    old, last = date(2015, 1, 5), TODAY - timedelta(days=300)
    assert run(db, lambda request: eia_answer(old, last))["x", "RBRTE"].status == "arrêtée"
    assert best(db, "x") is None
    assert best(db, "x", date(2020, 1, 1)) == "eia" and best(db, "x", TODAY) is None


def test_failed_check_keeps_the_known_dates(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE")))
    run(db, lambda request: eia_answer(date(2010, 1, 4), date(2026, 12, 21)))
    failed = run(db, lambda request: httpx2.Response(500))["x", "RBRTE"]
    assert (failed.status, failed.first_date, failed.last_date) == ("refus du service (HTTP 500)",
                                                                    date(2010, 1, 4), date(2026, 12, 21))
    later = run(db, lambda request: eia_answer(date(2020, 1, 2), date(2026, 12, 22)))["x", "RBRTE"]
    assert (later.first_date, later.last_date) == (date(2010, 1, 4), date(2026, 12, 22))


def test_missing_key_stops_only_its_source(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE"), spec(6, "stooq", "s")))
    found = run(db, lambda request: httpx2.Response(200, content=b"Date,Close\n2026-12-22,3\n"), keys={})
    assert found["x", "RBRTE"].status == "clé absente (« ./bin/goulot setup »)"
    assert found["x", "s"].status == "ok"


def test_status_never_repeats_the_source_text(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE"), spec(1, "czce", "MA"), spec(3, "us_census_trade", "1"),
                                spec(4, "bls_ppi", "W"), spec(2, "nbs_china_prices", "urea"), spec(6, "stooq", "s")))
    said: list[str] = []
    found = check_series(db, client(lambda request: httpx2.Response(403, text='{"error": "SENTINEL"}')), KEYS.get, NOW,
                         said.append)
    with db.connect() as conn:
        kept = [tuple(r) for r in conn.execute("SELECT * FROM atlas_series")]
    assert len(found) == 6 and all(c.status != "ok" for c in found)
    assert "SENTINEL" not in repr((kept, found, said))
    assert len([line for line in said if line.startswith("Lecture : ")]) == 6  # one line per source


def test_failures_are_said_with_the_class_never_the_message(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE"), spec(2, "nbs_china_prices", "urea"),
                                spec(3, "us_census_trade", "999901", "customs"), spec(4, "bls_ppi", "W")))
    said: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise KeyError("CANARY https://example.org/?api_key=1")

    found = check_series(db, client(handler), KEYS.get, NOW, said.append)
    assert {c.status for c in found} == {"réponse illisible"}
    assert "eia RBRTE : réponse illisible (KeyError)." in said
    assert "us_census_trade 999901 : réponse illisible (KeyError)." in said
    assert "bls_ppi W : réponse illisible (KeyError)." in said
    assert "nbs_china_prices : réponse illisible (KeyError)." in said
    assert "CANARY" not in repr(said)


def test_unread_past_days_and_oldest_release_are_said(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "czce", "MA")), product("y", spec(2, "nbs_china_prices", "methanol")))

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if "FutureDataDaily" in path:
            return httpx2.Response(200, text=czce_file("MA")) if "/2026/202612" in path else httpx2.Response(429)
        if path == "/sj/zxfb/":
            return httpx2.Response(200, text=release_link(2026, 12, "中"))
        if path.endswith("t202612_2.html"):
            return httpx2.Response(200, text=release(2026, 12, "中", "甲醇"))
        return httpx2.Response(429)

    said: list[str] = []
    check_series(db, client(handler), KEYS.get, NOW, said.append)
    assert "Bourse de Zhengzhou : 11 jours passés non lus : refus du service (HTTP 429)." in said
    assert "Statistiques chinoises : plus ancien communiqué non lu : refus du service (HTTP 429)." in said


def test_sources_not_read_yet_are_not_announced_as_read(tmp_path: Path) -> None:
    names = {"world_bank_pink_sheet": "Banque mondiale", "eu_oil_bulletin": "bulletin pétrolier européen",
             "acer_lng": "prix du GNL de l'ACER", "gfex": "bourse de Guangzhou", "comtrade": "comtrade"}
    db = base(tmp_path, product("x", *[spec(1, source, "a") for source in names]))
    said: list[str] = []
    check_series(db, client(lambda request: httpx2.Response(500)), KEYS.get, NOW, said.append)
    assert sorted(said) == sorted(f"Pas encore lisible : {name} (1 série)." for name in names.values())


def test_series_removed_meanwhile_is_skipped(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE"), spec(6, "stooq", "s")))

    def handler(request: httpx2.Request) -> httpx2.Response:
        with db.transaction() as conn:  # « sync-products » in another Terminal
            conn.execute("DELETE FROM atlas_series WHERE source = 'eia'")
        if request.url.host == "api.eia.gov":
            return eia_answer(date(2026, 12, 21))
        return httpx2.Response(200, content=b"Date,Close\n2026-12-22,3\n")

    assert [(c, f.status) for (_, c), f in run(db, handler).items()] == [("s", "ok")]


def test_known_history_only_grows(tmp_path: Path) -> None:
    """A product dropped by the next release keeps the last day it was read."""
    db = base(tmp_path, product("x", spec(2, "nbs_china_prices", "methanol", "tenday")),
              product("y", spec(2, "nbs_china_prices", "lfp", "tenday")))
    listed = [(2026, 12, "中")]

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/sj/zxfb/":
            return httpx2.Response(200, text=release_link(*listed[0]))
        if path == "/sj/zxfb/index_1.html":
            return httpx2.Response(200, text=release_link(2022, 1, "中"))
        if path.endswith("t202201_2.html"):
            return httpx2.Response(200, text=release(2022, 1, "中", "甲醇"))
        if path.endswith("t202612_2.html"):
            return httpx2.Response(200, text=release(2026, 12, "中", "甲醇", "磷酸铁锂"))
        if path.endswith("t202612_3.html"):
            return httpx2.Response(200, text=release(2026, 12, "下", "苯乙烯"))
        return httpx2.Response(404)

    run(db, handler)
    listed[0] = (2026, 12, "下")
    found = run(db, handler)
    methanol, lfp = found["x", "methanol"], found["y", "lfp"]  # the second was never in the oldest release
    assert (methanol.status, methanol.first_date, methanol.last_date) == ("arrêtée", date(2022, 1, 20),
                                                                          date(2026, 12, 20))
    assert (lfp.status, lfp.last_date) == ("arrêtée", date(2026, 12, 20))
    assert best(db, "x", date(2025, 6, 1)) == "nbs_china_prices"


def test_check_time_is_kept_to_the_second(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "gfex", "a")))
    check_series(db, client(lambda request: httpx2.Response(500)), KEYS.get, NOW.replace(microsecond=5))
    with db.connect() as conn:
        assert conn.execute("SELECT checked_at FROM atlas_series").fetchone()[0] == "2026-12-23T09:00:00+00:00"


def test_check_series_never_opens_the_app_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE")))
    opened: list[str] = []
    real = Database._connect

    def spy(self: Database) -> Any:
        opened.append(self.path.name)
        return real(self)

    monkeypatch.setattr(Database, "_connect", spy)
    run(db, lambda request: eia_answer(date(2026, 12, 21)))
    assert opened and set(opened) == {"carte.sqlite"}


def test_no_transaction_is_open_during_a_request(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE"), spec(6, "stooq", "s")))

    def handler(request: httpx2.Request) -> httpx2.Response:
        with db.transaction() as conn:  # would wait, then fail, if the check held one
            conn.execute("UPDATE atlas_series SET internal = internal")
        return eia_answer(date(2026, 12, 21))

    assert run(db, handler)["x", "RBRTE"].status == "ok"


def test_customs_code_covering_several_goods_is_not_a_price(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(3, "us_census_trade", "999901", "customs")))
    see(db, "x", "us_census_trade", "ok", "2014-01-01", "2026-09-01")
    wording = "SENTINEL LIGHT OIL\x1b[31m " + "z" * 100
    rows = census_rows([("9999010010", wording, "KG", "2026-10", 10, 5),
                        ("9999010090", "OTHER OIL", "KG", "2026-10", 90, 5)])
    said: list[str] = []
    (found,) = check_series(db, client(lambda request: httpx2.Response(200, json=rows)), KEYS.get, NOW, said.append)
    assert found.status == "plusieurs produits"
    assert (found.first_date, found.last_date) == (date(2014, 1, 1), date(2026, 9, 1))  # left as they were
    assert best(db, "x") is None and best(db, "x", date(2020, 1, 1)) is None
    clean = "SENTINEL LIGHT OIL[31m " + "z" * 100
    assert said[1:] == [f"  9999010010 · {clean[:80]}", "  9999010090 · OTHER OIL"]
    with db.connect() as conn:
        assert "SENTINEL" not in repr([tuple(r) for r in conn.execute("SELECT * FROM atlas_series")])


def test_customs_code_with_a_single_line_needs_no_name_when_chosen_by_hand(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(3, "us_census_trade", "9999010000", "customs")))
    rows = census_rows([("9999010000", "WORDED OTHERWISE", "KG", "2026-10", 10, 5)])
    said: list[str] = []
    (found,) = check_series(db, client(lambda request: httpx2.Response(200, json=rows)), KEYS.get, NOW, said.append)
    assert found.status == "ok" and found.last_date == date(2026, 10, 1)
    assert said[1:] == ["  9999010000 · WORDED OTHERWISE"]


@pytest.mark.parametrize("lines", [1, 2])
def test_unnamed_single_line_of_a_short_code_is_to_be_checked(tmp_path: Path, lines: int) -> None:
    db = base(tmp_path, product("a", spec(3, "us_census_trade", "999901", "customs")),
              product("x", spec(5, "proxy", "a")))
    rows = [("9999010000", "WORDED OTHERWISE", "KG", "2026-10", 90, 5),
            ("9999010090", "A LIQUID", "L", "2026-10", 10, 5)][:lines]  # only the unit of most value is kept
    said: list[str] = []
    found = check_series(db, client(lambda request: httpx2.Response(200, json=census_rows(rows))), KEYS.get, NOW,
                         said.append)
    assert [c.status for c in found] == ["libellé à vérifier", "aucun intrant lisible"]
    assert "  9999010000 · WORDED OTHERWISE" in said
    assert found[0].last_date is None and best(db, "a") is None


def test_customs_readers_judge_each_product_by_its_own_name(tmp_path: Path) -> None:
    code = spec(3, "us_census_trade", "999901", "customs")
    db = base(tmp_path, product("x", code), product("y", code))
    rows = census_rows([("9999010010", "NOM X PURE", "KG", "2026-09", 10, 5),
                        ("9999010090", "NOM Y PURE", "KG", "2026-10", 10, 5)])
    seen: list[httpx2.Request] = []
    found = run(db, lambda request: httpx2.Response(200, json=rows), seen)
    assert [(found[k, "999901"].status, found[k, "999901"].last_date) for k in "xy"] == [
        ("ok", date(2026, 9, 1)), ("ok", date(2026, 10, 1))]
    assert len(seen) == 2




# --- command ----------------------------------------------------------------------------------------------
@pytest.fixture
def command(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(atlas_cli, "get_secret", lambda name: None)
    monkeypatch.setattr(atlas_cli, "build_client", lambda allowlist: client(lambda request: httpx2.Response(200)))
    return settings


def test_command_asks_for_the_product_list_first(command: Settings) -> None:
    store.open_db(command, create=True)
    with pytest.raises(SystemExit, match=r"Lancez d'abord « \./bin/goulot atlas sync-products »\."):
        cli.main(["atlas", "check-series"])


def test_command_prints_the_summary_then_each_series(command: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    db = store.open_db(command, create=True)
    with db.transaction() as conn:
        store.sync_products(conn, [product("x", spec(1, "gfex", "a"), spec(4, "bls_ppi", "W", "monthly"),
                                           spec(1, "world_bank_pink_sheet", "u", "monthly"))], NOW)
    cli.main(["atlas", "check-series"])
    out = capsys.readouterr().out
    assert "Séries : 0 lisible, 2 à brancher, 1 sans donnée." in out
    assert "nom x\n  rang 1 · gfex · a · à brancher · dates inconnues\n" in out
    assert not command.db_path.exists()
