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
            return httpx2.Response(200, json=census_rows([("1000010000", "X", "KG", "2026-09", 10, 5),
                                                          ("1000010000", "X", "KG", "2026-10", 10, 5)]))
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


def test_bls_series_are_asked_in_one_request(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(4, "bls_ppi", "WPU06", "monthly")),
              product("y", spec(4, "bls_ppi", "WPU06", "monthly"), spec(4, "bls_ppi", "WPU07", "monthly")))
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"status": "REQUEST_SUCCEEDED", "Results": {"series": [
            {"seriesID": "WPU06", "data": [{"year": "2026", "period": "M11", "value": "3"},
                                           {"year": "2017", "period": "M01", "value": "2"}]},
            {"seriesID": "WPU07", "data": []}]}})

    found = run(db, handler, seen, keys={})  # no key is not an error
    assert len(seen) == 1
    asked = json.loads(seen[0].content)
    assert asked == {"seriesid": ["WPU06", "WPU07"], "startyear": "2017", "endyear": "2026"}
    assert found["x", "WPU06"].status == found["y", "WPU06"].status == "ok"
    assert found["y", "WPU06"].first_date == date(2017, 1, 1) and found["y", "WPU07"].status == "aucune donnée"


def test_bls_splits_what_the_service_would_refuse(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", *[spec(4, "bls_ppi", f"S{i:02}", "monthly") for i in range(30)]))
    seen: list[httpx2.Request] = []
    run(db, lambda request: httpx2.Response(200, json={"status": "REQUEST_SUCCEEDED"}), seen, keys={})
    assert [len(json.loads(r.content)["seriesid"]) for r in seen] == [25, 5]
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
    assert "SENTINEL" not in repr((kept, found, said)) and len(said) == 6  # one line per source


def test_check_series_never_opens_the_app_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = base(tmp_path, product("x", spec(1, "eia", "RBRTE")))
    opened: list[str] = []
    real = Database.connect

    def spy(self: Database) -> Any:
        opened.append(self.path.name)
        return real(self)

    monkeypatch.setattr(Database, "connect", spy)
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


def test_customs_code_with_a_single_line_needs_no_name(tmp_path: Path) -> None:
    db = base(tmp_path, product("x", spec(3, "us_census_trade", "999901", "customs")))
    rows = census_rows([("9999010000", "WORDED OTHERWISE", "KG", "2026-10", 10, 5)])
    assert run(db, lambda request: httpx2.Response(200, json=rows))["x", "999901"].status == "ok"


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
