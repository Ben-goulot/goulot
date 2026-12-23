"""`goulot dev check-sources`: from the user's Mac, ask each source that Claude Code cannot reach from its sandbox,
through the app's own client (allowlist, HTTPS, DNS checks), and keep what it answers in `.samples/` (git-ignored).

Development only. The answers are public pages and data files; they are saved as files, never executed, and read
later as data to write the readers. No key is sent: every address below is public.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx2

from goulot.net.allowlist import load_allowlist
from goulot.net.client import build_client, fetch
from goulot.net.transport import AllowlistTransport, OutboundBlocked
from goulot.settings import REPO_ROOT, Settings

SAMPLES = REPO_ROOT / ".samples"
MAX_BYTES = 2 * 1024 * 1024
# The USGS world table is about 3 MB: it gets the same cap as the reader of the cross-check (USGS_MAX_BYTES).
# Three files of the map are large too: facility lists of Canada and Australia, and the EIA's data catalogue.
LARGE_TARGETS = {"usgs_mcs_2026_csv": 16 * 1024 * 1024, "piste_nrc_annee": 16 * 1024 * 1024,
                 "carte_inrp_positions": 40 * 1024 * 1024, "carte_npi_installations": 16 * 1024 * 1024,
                 "carte_eia_atlas": 16 * 1024 * 1024}
USGS_FILE = "https://www.sciencebase.gov/catalog/file/get/69837e43b66b01367d7ec7c7?f=__disk__"
# gfex: disabled since 15 October; sciencebase: USGS MCS; the last three: official records, disabled until checked.
EXTRA_HOSTS = ("www.gfex.com.cn", "www.sciencebase.gov", "www2.tceq.texas.gov", "www.presseportal.de",
               "opendart.fss.or.kr", "data.epa.gov", "api.weather.gov", "mesonet.agron.iastate.edu",
               # Candidate sources of 22 November 2026, asked here only until their answers are read.
               "www.mofcom.gov.cn", "nrc.uscg.mil", "waterservices.usgs.gov", "www.federalregister.gov",
               "news.metal.com")  # SMM's home page (25 November 2026), to find the feed it links to
NRC_FILE = "https://nrc.uscg.mil/FOIAFiles/CY26.xlsx"
# The three test materials, in English and Chinese: the names the probe of the new readers looks for.
TEST_NAMES = ["acrylonitrile", "gallium", "lithium carbonate", "丙烯腈", "镓", "碳酸锂"]


def _last_weekday(today: date) -> date:
    d = today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def targets(today: date) -> list[tuple[str, str]]:
    """(name, URL): home pages, then the daily data files whose address is published by each exchange."""
    day = _last_weekday(today)
    ymd = day.strftime("%Y%m%d")
    return [
        ("dce_accueil", "https://www.dce.com.cn/"),
        ("dce_cotations", "https://www.dce.com.cn/publicweb/quotesdata/dayQuotesCh.html"),
        ("czce_accueil", "https://www.czce.com.cn/"),
        ("czce_quotidien", f"https://www.czce.com.cn/cn/DFSStaticFiles/Future/{day.year}/{ymd}/FutureDataDaily.txt"),
        ("gfex_accueil", "https://www.gfex.com.cn/"),
        ("shfe_quotidien", f"https://www.shfe.com.cn/data/tradedata/future/dailydata/kx{ymd}.dat"),
        ("nbs_liste", "https://www.stats.gov.cn/sj/zxfb/"),
        ("ecics_acrylonitrile", "https://ec.europa.eu/taxation_customs/dds2/ecics/chemicalsubstance_list.jsp"
                                "?Lang=en&offset=0&Cas=107-13-1&sortOrder=1"),
        # The Economic Times lists its feeds there: the metals and mining one answered empty on 6 November 2026.
        ("et_liste_flux", "https://economictimes.indiatimes.com/rss.cms"),
        # USGS Mineral Commodity Summaries 2026 data release (doi 10.5066/P1WKQ63T): its file list gives the address
        # of the world production table, to write in `data_url` of `usgs_mcs` (11 November 2026).
        ("usgs_mcs_2026", "https://www.sciencebase.gov/catalog/item/69837e43b66b01367d7ec7c7?format=json"),
        # Its two files, listed by that record on 12 November 2026: the column descriptions (FGDC XML, 13 kB),
        # and the table itself (CSV, 3.1 MB), read to write the reader of the cross-check.
        ("usgs_mcs_2026_xml", USGS_FILE + "59%2F9f%2F78%2F599f78dcdae6cfc820ec8410e8a0e684c28be9d2"),
        ("usgs_mcs_2026_csv", USGS_FILE + "d3%2Fac%2F84%2Fd3ac8466552946c5e8caa2c2c6338d9e1aff655d"),
        # The search the app runs each week for the next edition (goulot/chain/usgs_table.py), on this year's.
        ("usgs_mcs_search", "https://www.sciencebase.gov/catalog/items?q=Mineral+Commodity+Summaries+2026+Data+Release"
                            "&format=json&max=20&fields=title,files"),
        # Official records (pilot of 13 November 2026): the Texas regulator's hourly feed and its search form (for
        # the replay of past events), and a German city's police and fire brigade feed.
        ("tceq_flux", "https://www2.tceq.texas.gov/oce/eer/RSSDataFeed.xml"),
        ("tceq_recherche", "https://www2.tceq.texas.gov/oce/eer/index.cfm"),
        # One declaration's own page (owner, unit, cause, duration), to write its reader.
        ("tceq_fiche", "https://www2.tceq.texas.gov/oce/eer/index.cfm?fuseaction=main.getDetails&target=468147"),
        # Its search, asked by address like the form does: a year of declarations of one owner of the test chain.
        ("tceq_histo", "https://www2.tceq.texas.gov/oce/eer/index.cfm?fuseaction=main.searchresults&newsearch=yes"
                       "&cust_name=ASCEND&usefullwildcard=yes&event_start_beg_dt=11/01/2025"
                       "&event_start_end_dt=11/14/2026"),
        ("presseportal_leverkusen", "https://www.presseportal.de/rss/polizei/r/Leverkusen.rss2"),
        *candidate_targets(today),
    ]


def candidate_targets(today: date) -> list[tuple[str, str]]:
    """Candidate sources of 22 November 2026, to be read before any reader is written. Every address is public and
    asks for test material names only (the three test CAS), never the user's. All named « piste_… »:
    `goulot dev check-sources --only piste` asks them alone. SEC EDGAR and Meteoalarm, asked once on 22 November
    2026, were set aside (see docs/DECISIONS.md)."""
    month_ago = (today - timedelta(days=30)).isoformat()
    federal = ("https://www.federalregister.gov/api/v1/documents.json?per_page=20&order=newest&fields[]=title"
               "&fields[]=publication_date&fields[]=type&conditions[term]=%22acrylonitrile%22%20%7C%20%22gallium%22"
               f"%20%7C%20%22lithium%20carbonate%22&conditions[publication_date][gte]={month_ago}")
    return [
        # Federal Register: the same search as the watch, over 30 days.
        ("piste_federal_register_essai", federal),
        # China's Ministry of Commerce: the home page, which lists the latest announcements, and one announcement's
        # own page (No. 58 of 2026, a suspension of export control measures), to check the reader on it.
        ("piste_mofcom_accueil", "https://www.mofcom.gov.cn/"),
        ("piste_mofcom_annonce", "https://www.mofcom.gov.cn/zwgk/zcfb/art/2026/art_91466027f465467985942a639a9485f4"
                                 ".html"),
        # US National Response Center: the year's file of initial reports (the home page links CY26.xlsx).
        ("piste_nrc_annee", NRC_FILE),
        # SMM (news.metal.com): its English home page, to find a feed it links to, and its older insight feed.
        ("piste_smm_accueil", "https://news.metal.com/"),
        ("piste_smm_insight", "https://rss.metal.com/news/smm_insight.xml"),
        # Mississippi gauges (USGS): St. Louis and Baton Rouge.
        ("piste_mississippi_niveaux", "https://waterservices.usgs.gov/nwis/iv/?format=json&parameterCd=00065"
                                      "&period=P7D&sites=07010000,07374000"),
    ]


def candidate_probe(settings: Settings, client: httpx2.Client | None = None, now: datetime | None = None
                    ) -> list[str]:
    """What the two new readers (Mississippi, Ministry of Commerce) bring today, through the app's own code, with
    the names of the three test materials only. Lines to print; nothing is stored."""

    from goulot.collect import mofcom, sources

    now = now or datetime.now(UTC)
    own = client is None
    client = client or build_client(load_allowlist(settings.config_dir, EXTRA_HOSTS))
    lines: list[str] = []
    try:
        try:
            levels = sources.mississippi(client)
            lines.append(f"  ✅ Mississippi : {len(levels)} station(s) hors des seuils (basses eaux ou crue)")
            lines.extend(f"      · {it.title}" for it in levels)
        except (httpx2.HTTPError, ValueError, sources.SourceError) as exc:
            lines.append(f"  ❌ Mississippi : {type(exc).__name__}, {str(exc)[:120]}")
        try:
            found = mofcom.announcements(client, TEST_NAMES, now)
            lines.append(f"  ✅ MOFCOM : {len(found)} annonce(s) des 45 derniers jours sur la page d'accueil")
            for it in found[:10]:
                day = f"{it.published_at:%d/%m}" if it.published_at else "date ?"
                extra = [f"{len(it.excerpt)} car. de texte", f"{len(it.details['hs_codes'])} code(s) douanier(s)"]
                if it.details["names"]:
                    extra.append("nomme " + ", ".join(it.details["names"]))
                if it.details.get("cites"):
                    extra.append("cite " + ", ".join(it.details["cites"]))
                lines.append(f"      · {day} {it.title[:70]} ({' ; '.join(extra)})")
        except (httpx2.HTTPError, ValueError, sources.SourceError) as exc:
            lines.append(f"  ❌ MOFCOM : {type(exc).__name__}, {str(exc)[:120]}")
    finally:
        if own:
            client.close()
    return lines


def describe_feed(body: bytes) -> str:
    """What a media feed carries, as the watch would read it: how many articles, dated, and with a summary of their
    own (a headline alone is set aside since 4 November 2026). A page that is no feed says so."""
    from goulot.collect.rules import headline_only
    from goulot.collect.sources import feed_entries

    try:
        entries = feed_entries(body, datetime(1970, 1, 1, tzinfo=UTC))
    except ValueError as exc:
        return f"pas un flux lisible ({type(exc).__name__})"
    if not entries:
        return "flux vide (ou page qui n'est pas un flux)"
    dated = [e[3] for e in entries if e[3] is not None]
    summed = sum(1 for title, summary, _, _ in entries if not headline_only(title, summary))
    newest = f", le plus récent du {max(dated):%d/%m/%Y}" if dated else ""
    return f"{len(entries)} articles, {len(dated)} datés{newest}, {summed} avec résumé"


def media_targets() -> list[tuple[str, str]]:
    """The European media feeds of config/sources.yaml, enabled or not: they are enabled once checked here."""
    from goulot.collect.base import load_sources

    return [(sid, str(s["url"])) for sid, s in load_sources().items() if s.get("family") == "media"]


def map_targets() -> list[tuple[str, str]]:
    """Candidate sources of the world map (23 December 2026): public addresses, no key, one test substance only
    (acrylonitrile, a test CAS), read before any reader is written, all named « carte_… »."""
    tri = "https://data.epa.gov/efservice/tri_reporting_form/tri_chem_id/0000107131/reporting_year/2024"
    frs = "frs_public2/frs_rest_services.get_facilities?registry_id=110015778176&output=JSON"
    arcgis = "https://air.discomap.eea.europa.eu/arcgis/rest/services/Air/IED_SiteMap/MapServer/0"
    discodata = "https://discodata.eea.europa.eu/sql?query="
    return [
        ("carte_tri_activite", "https://data.epa.gov/efservice/tri_chem_activity/rows/0:2/JSON"),
        ("carte_tri_formulaires", f"{tri}/JSON"),
        ("carte_tri_fabricants", f"{tri}/tri_chem_activity/produce/1/JSON"),
        ("carte_tri_fabricants_v2", "https://data.epa.gov/dmapservice/tri.tri_reporting_form/tri_chem_id/equals/"
                                    "0000107131/and/reporting_year/equals/2024/join/tri.tri_chem_activity/1:300/json"),
        ("carte_tri_installations", f"{tri}/tri_facility/JSON"),
        ("carte_frs_site", f"https://ofmpub.epa.gov/{frs}"),
        ("carte_frs_site_v2", f"https://frs-public.epa.gov/ords/{frs}"),
        ("carte_inrp_positions", "https://data-donnees.az.ec.gc.ca/api/file?path=%2Fsubstances%2Fplansreports%2F"
                                 "reporting-facilities-pollutant-release-and-transfer-data%2Fbulk-data-files-for-all-"
                                 "years-releases-disposals-transfers-and-facility-locations%2F"
                                 "NPRI-INRP_GeolocationsGeolocalisation_1993-present.csv"),
        ("carte_inrp_notice", "https://open.canada.ca/data/api/action/package_show?"
                              "id=40e01423-7728-429c-ac9d-2954385ccdfb"),
        ("carte_ue_sites_champs", f"{arcgis}?f=json"),
        ("carte_ue_sites_essai", f"{arcgis}/query?where=1%3D1&outFields=*&resultRecordCount=5&returnGeometry=true"
                                 "&f=json"),
        ("carte_ue_discodata_tables", f"{discodata}SELECT%20TABLE_SCHEMA%2C%20TABLE_NAME%20FROM%20%5BIED%5D."
                                      "INFORMATION_SCHEMA.TABLES&p=1&nrOfHits=500"),
        ("carte_ue_discodata_essai", f"{discodata}SELECT%20TOP%205%20%2A%20FROM%20%5BIED%5D.%5Blatest%5D."
                                     "%5BSiteMap%5D&p=1&nrOfHits=5"),
        ("carte_npi_installations", "https://data.gov.au/data/dataset/043f58e0-a188-4458-b61c-04e5b540aea4/resource/"
                                    "f83cdee9-ebcb-4f24-941b-34bb2f0996cf/download/facilities.csv"),
        ("carte_npi_notice", "https://data.gov.au/data/api/3/action/package_show?"
                             "id=043f58e0-a188-4458-b61c-04e5b540aea4"),
        ("carte_eia_raffineries", "https://services7.arcgis.com/FGr1D95XCGALKXqM/arcgis/rest/services/"
                                  "Petroleum_Refineries_US_EIA/FeatureServer/22/query?where=1%3D1&outFields=*"
                                  "&resultRecordCount=3&f=json"),
        ("carte_eia_atlas", "https://atlas.eia.gov/api/feed/dcat-us/1.1.json"),
        ("carte_eia_donnees_ouvertes", "https://www.eia.gov/opendata/bulk/manifest.txt"),
        ("carte_agsi_liste", "https://agsi.gie.eu/api/about?show=listing"),
        ("carte_acer_gnl", "https://aegis.acer.europa.eu/terminal/price_assessments"),
        ("carte_acer_gnl_historique", "https://aegis.acer.europa.eu/terminal/price_assessments/historical_data"),
    ]


def redirect_target(client: httpx2.Client, url: str) -> str:
    """Where a source redirects to, when the client refused to follow (host outside the allowlist): only the first
    hop, on the allowed host, is asked; the address is shown as text, to be checked before it enters the config."""
    try:
        response = client.get(url, follow_redirects=False)
    except httpx2.HTTPError:
        return ""
    location = response.headers.get("location", "") if response.is_redirect else ""
    return "".join(ch for ch in location if ch.isprintable())[:200]


def run(settings: Settings, today: date | None = None, only: str | None = None) -> list[dict[str, object]]:
    others = [*media_targets(), *map_targets()]  # their hosts are opened here only, never to the watch
    hosts = (*EXTRA_HOSTS, *sorted({str(urlsplit(url).hostname) for _, url in others}))
    allowlist = load_allowlist(settings.config_dir, hosts)
    # The transport has its own cap: raised to the largest target, `fetch` keeps the limit of each one.
    client = build_client(allowlist, transport=AllowlistTransport(allowlist, max_bytes=max(LARGE_TARGETS.values())))
    SAMPLES.mkdir(exist_ok=True)
    report: list[dict[str, object]] = []
    wanted = [(n, u) for n, u in [*targets(today or date.today()), *others] if not only or only in n]
    for name, url in wanted:
        started = time.monotonic()
        entry: dict[str, object] = {"name": name, "url": url}
        try:
            result = fetch(client, url, max_bytes=LARGE_TARGETS.get(name, MAX_BYTES))
            body = result.content
            path = SAMPLES / f"{name}_{hashlib.sha256(url.encode()).hexdigest()[:8]}.bin"
            path.write_bytes(body)
            entry.update(status=result.status, bytes=len(body), file=path.name)
            print(f"  {'✅' if result.status == 200 else '⚠️ '} {name} : HTTP {result.status}, {len(body)} octets "
                  f"({time.monotonic() - started:.0f} s)")
            if name.startswith("media_") and result.status == 200:
                described = describe_feed(body)
                entry["feed"] = described
                print(f"      {described}")
        except (httpx2.HTTPError, ValueError) as exc:
            entry.update(error=f"{type(exc).__name__}: {str(exc)[:160]}")
            print(f"  ❌ {name} ({urlsplit(url).hostname}) : {type(exc).__name__}, {str(exc)[:100]}")
            if isinstance(exc, OutboundBlocked):
                moved = redirect_target(client, url)
                if moved:
                    entry["redirect"] = moved
                    print(f"      redirigé vers : {moved}")
        report.append(entry)
    (SAMPLES / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return report


def registry_probe(settings: Settings, client: httpx2.Client | None = None, today: datetime | None = None
                   ) -> list[str]:
    """What the three record sources would bring today: entries read over 30 days, and those that name a site of the
    typical chains (titles of public records only; counts, never the chains themselves). Lines to print."""
    from collections.abc import Callable
    from datetime import UTC, datetime, timedelta

    from goulot.collect import sitematch, sources, tceq
    from goulot.collect.base import Item, load_sources
    from goulot.db.connection import Database
    from goulot.security.secrets import get_secret

    if not settings.db_path.exists():
        return ["  Registres : base absente, rien à comparer."]
    now = today or datetime.now(UTC)
    since = now - timedelta(days=30)
    with Database(settings.db_path).connect() as conn:
        watched = sitematch.watch_sites(conn)
        places = {r["node_key"]: r["place"] for r in conn.execute(
            "SELECT node_key, place FROM chain_nodes WHERE valid_to IS NULL")}
    by_country: dict[str, int] = {}
    for s in watched:
        by_country[s.country_iso2] = by_country.get(s.country_iso2, 0) + 1
    lines = [f"  Registres : {len(watched)} sites producteurs dans les chaînes types, dont {by_country.get('US', 0)} "
             f"aux États-Unis, {by_country.get('DE', 0)} en Allemagne, {by_country.get('KR', 0)} en Corée."]
    own = client is None
    client = client or build_client(load_allowlist(settings.config_dir, EXTRA_HOSTS))

    def show(name: str, read: Callable[[], list[Item]], total: int | None = None) -> None:
        try:
            items = read()
        except (httpx2.HTTPError, ValueError, sources.SourceError) as exc:
            lines.append(f"  ❌ {name} : {type(exc).__name__}, {str(exc)[:120]}")
            return
        seen = "" if total is None else f"{total} entrées lues, "
        lines.append(f"  ✅ {name} : {seen}{len(items)} nomme(nt) un site des chaînes")
        lines.extend(f"      · {it.published_at:%d/%m} {it.title[:110]}" if it.published_at else
                     f"      · {it.title[:110]}" for it in items[:8])

    try:
        try:
            entries = tceq.feed(client, "tceq_emissions", str(load_sources()["tceq_emissions"]["url"]), now)
            lines.append(f"  ✅ Texas (TCEQ) : {len(entries)} déclarations dans le flux des 7 derniers jours ; "
                         "ce que le registre sait de chaque site : goulot dev records-history")
        except (httpx2.HTTPError, ValueError, sources.SourceError) as exc:
            lines.append(f"  ❌ Texas (TCEQ) : {type(exc).__name__}, {str(exc)[:120]}")
        cities = sources.german_cities(watched, places)
        show(f"Allemagne (Presseportal, {len(cities)} ville(s) : {', '.join(sorted(cities)[:8])})",
             lambda: sources.presseportal(client, "presseportal_blaulicht", since, watched, cities))
        key = get_secret("opendart")
        if key:
            show("Corée (OpenDART)", lambda: sources.opendart(client, key, since, now, watched))
        else:
            lines.append("  ⚪ Corée (OpenDART) : pas de clé dans le trousseau, non essayée")
    finally:
        if own:
            client.close()
    return lines


IEM = "https://mesonet.agron.iastate.edu/json/"
LEAD_WINDOW = timedelta(days=10)


def past_alerts(client: httpx2.Client, lat: float, lon: float, begin: datetime, end: datetime
                ) -> list[tuple[datetime, str, str, str]]:
    """Weather alerts of the past at a point, from the archive of Iowa State University (IEM): (hour the alert was
    published, kind of weather, level A or W, English name), the first of each kind and level. For the replay only:
    the watch itself reads the live alerts of the weather service."""
    from goulot.collect import weather
    from goulot.collect.base import parse_datetime

    def ask(page: str, params: dict[str, str]) -> Any:
        try:
            return fetch(client, IEM + page, params=params)
        except httpx2.HTTPError:  # the archive drops a connection now and then: asked once more
            time.sleep(2)
            return fetch(client, IEM + page, params=params)

    listing = ask("vtec_events_bypoint.py", {
        "lat": f"{lat:.4f}", "lon": f"{lon:.4f}", "sdate": f"{begin:%Y-%m-%d}", "edate": f"{end:%Y-%m-%d}"})
    if listing.status != 200:
        raise ValueError(f"HTTP {listing.status}")
    events = json.loads(listing.content).get("events") or []
    first: dict[tuple[str, str], tuple[datetime, str, str, str]] = {}
    for e in events:
        phenomenon, level = str(e.get("phenomena")), str(e.get("significance"))
        if phenomenon not in weather.PHENOMENA or level not in weather.LEVELS:
            continue
        hazard = weather.PHENOMENA[phenomenon][0]
        detail = ask("vtec_event.py", {
            "wfo": "K" + str(e.get("wfo")), "year": str(e.get("issue"))[:4], "phenomena": phenomenon,
            "significance": level, "etn": str(e.get("eventid"))})
        if detail.status != 200:
            continue
        # « issue » is when the weather starts; what counts here is when the alert could be read.
        published = [parse_datetime(u.get("utc_product_issue")) for u in json.loads(detail.content).get("ugcs") or []]
        hours = [p for p in published if p is not None]
        if hours and ((hazard, level) not in first or min(hours) < first[(hazard, level)][0]):
            first[(hazard, level)] = (min(hours), hazard, level, str(e.get("name")))
    return sorted(first.values())


def records_history(settings: Settings, months: int = 12, client: httpx2.Client | None = None,
                    begin_day: str | None = None, end_day: str | None = None, today: datetime | None = None
                    ) -> list[str]:
    """What the Texas registry knows of each American site of the typical chains, worked out as the watch does it
    (who operates the site, which installation it is, its past five years), then the declarations of a period
    judged as the watch would have judged them, with the hour the regulator was told. A past crisis is replayed
    with `begin_day` and `end_day`. Read-only for the app: everything is kept in a scratch base, deleted at the end.
    Without AI. Lines to print."""
    import tempfile
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    from goulot.collect import identity, records, sitematch, sources, tceq
    from goulot.db.connection import Database

    if not settings.db_path.exists():
        return ["Base absente : rien à relever."]
    source = "tceq_emissions"
    now = today or datetime.now(UTC)
    end = now
    begin = end - timedelta(days=30 * months)
    replay = bool(begin_day and end_day)
    if begin_day and end_day:  # a past crisis replayed: « 2021-02-10 » to « 2021-03-10 »
        begin = datetime.fromisoformat(begin_day).replace(tzinfo=UTC)
        end = datetime.fromisoformat(end_day).replace(tzinfo=UTC) + timedelta(days=1)
    with Database(settings.db_path).connect() as conn:
        watched = [s for s in sitematch.watch_sites(conn) if s.country_iso2 == "US"]
    own = client is None
    client = client or build_client(load_allowlist(settings.config_dir, EXTRA_HOSTS))
    lines = [f"Registre du Texas (TCEQ) : {len(watched)} sites américains dans les chaînes types. "
             f"Période relue : du {begin:%d/%m/%Y} au {end:%d/%m/%Y}."]
    everything = tceq.Budget(pages=60, identities=99, sites=99, backfills=0)
    pace = 0.0 if today else 0.7  # hundreds of questions at once: asked slowly, the regulator's site times out else
    with tempfile.TemporaryDirectory() as folder:
        db = Database(Path(folder) / "records.db")
        db.migrate()
        previous, tceq.PACE = tceq.PACE, pace
        try:
            idents = identity.ensure(db, client, watched, now, everything.identities)
            sites = identity.apply(watched, idents)
            lines.extend(f"  ❌ {failure}" for failure in tceq.catch_up(
                db, client, source, sites, idents, now, everything))
            lines.extend(f"  ❌ {s.name} : le registre fédéral des usines (EPA) n'a pas répondu"
                         for s in sites if identity.askable(s) and (s.material_id, s.node_key) not in idents)
            with db.connect() as conn:
                covered = records.coverage(conn, source)
                binding = records.bound(conn, source, sites)
            past_from = begin - timedelta(days=365 * tceq.HISTORY_YEARS)
            for ref in binding:
                try:
                    rows = tceq.history(client, source, ref, past_from, end)
                except (httpx2.HTTPError, ValueError, sources.SourceError) as exc:
                    lines.append(f"  ❌ passé de {ref} : {type(exc).__name__}, {str(exc)[:100]}")
                    continue
                with db.transaction() as conn:
                    for d in rows:
                        records.save(conn, d, now)
                    conn.execute("UPDATE registry_installations SET history_from = ? WHERE source = ? AND ref = ?",
                                 (past_from.isoformat(), source, ref))
            def weather_lines(ident: identity.Identity | None, refs: list[str],
                              first_incident: datetime | None) -> None:
                """Official weather alerts published for the site's place over the period, and how long before its
                first long incident."""
                if not replay or ident is None or not ident.state:
                    return
                if ident.lat is None or ident.lon is None:
                    lines.append("      🌦 position inconnue de l'EPA : alertes passées non relues")
                    return
                try:
                    alerts = past_alerts(client, ident.lat, ident.lon, begin - timedelta(days=7), end)
                except (httpx2.HTTPError, ValueError) as exc:
                    lines.append(f"      🌦 alertes météo : {type(exc).__name__}, {str(exc)[:80]}")
                    return
                for published, hazard, _level, name in alerts:
                    with db.connect() as conn:
                        before = records.antecedent(conn, source, refs, hazard, published) if refs else None
                    past = records.antecedent_sentence(before, hazard, published) if refs else "passé inconnu"
                    lead = ""
                    # An incident weeks after the alert has another cause: no lead is claimed for it.
                    if first_incident is not None and timedelta(0) < first_incident - published <= LEAD_WINDOW:
                        lead = f" → {(first_incident - published).total_seconds() / 86400:.1f} jours avant " \
                               "son premier long incident déclaré"
                    lines.append(f"      🌦 {name} publiée le {published:%d/%m/%Y %H:%M} UTC ({past}){lead}")
                if not alerts:
                    lines.append("      🌦 aucune alerte d'ouragan, de tempête ou de gel sur la période")

            pages = 0
            for site in sites:
                key = (site.material_id, site.node_key)
                ident = idents.get(key)
                row = covered.get(key)
                status = row["status"] if row else "en attente"
                refs = [r for r, bound_sites in binding.items() if site in bound_sites]
                if status == "outside":
                    where = f" ({ident.county}, {ident.state})" if ident and ident.state else ""
                    lines.append(f"  ⚪ {site.name} : hors du Texas{where}, ce registre ne le couvre pas")
                    weather_lines(ident, [], None)
                    continue
                if not refs:
                    epa = "" if not identity.askable(site) else (
                        f" [EPA : {', '.join(ident.names) or 'sans nom'}, {ident.county}, {ident.state}]"
                        if ident and ident.state else " [EPA : aucune usine de ce groupe à cet endroit]")
                    lines.append(f"  ❓ {site.name}{epa} : " + (
                        "aucune installation trouvée à ce nom au Texas (jamais « calme » : inconnu)"
                        if status == "none" else "recherche pas encore faite ou échouée"))
                    weather_lines(ident, [], None)
                    continue
                operator = f" ; exploitant : {', '.join(ident.names[:2])}" if ident and ident.names else ""
                lines.append(f"  ✅ {site.name} : suivi par {len(refs)} installation(s){operator}")
                firsts: list[datetime] = []
                for ref in refs[:6]:
                    with db.connect() as conn:
                        inst = conn.execute("SELECT entity, owner FROM registry_installations WHERE source = ? AND "
                                            "ref = ? LIMIT 1", (source, ref)).fetchone()
                        window = [records.from_row(r) for r in conn.execute(
                            "SELECT * FROM official_records WHERE source = ? AND ref = ? AND started_at >= ? AND "
                            "started_at < ? ORDER BY started_at", (source, ref, begin.isoformat(), end.isoformat()))]
                    lines.append(f"      {ref} {inst['entity'][:50]} ({inst['owner'][:40]}) : "
                                 f"{len(window)} déclaration(s) sur la période")
                    sent = 0
                    for d in window:
                        at = max(t for t in (d.ended_at, d.started_at) if t is not None)
                        with db.connect() as conn:
                            quick = records.judge(conn, d, at)
                        if not quick.notable and (d.hours(at) or 0) < records.MIN_UNUSUAL_HOURS:
                            continue  # a short one: its cause is read only when the period is short enough
                        if pages < everything.pages:
                            pages += 1
                            full = tceq.page(client, source, d.ext_id)
                            if full is not None:
                                d = full
                                with db.transaction() as conn:
                                    records.save(conn, d, now)
                        at = max(t for t in (d.ended_at, d.notified_at, d.started_at) if t is not None)
                        with db.connect() as conn:
                            prof = records.profile(conn, d, d.started_at or at)
                            verdict = records.judge(conn, d, at, prof)
                        if not verdict.notable:
                            continue
                        sent += 1
                        told = (f"régulateur prévenu le {d.notified_at.astimezone(tceq.TEXAS_TIME):%d/%m/%Y %H:%M}"
                                if d.notified_at else "heure de déclaration non lue")
                        began = d.started_at.astimezone(tceq.TEXAS_TIME) if d.started_at else None
                        lines.append(f"        🔔 {began:%d/%m/%Y %H:%M} {d.kind.lower()} : "
                                     f"{' ; '.join(verdict.reasons)} ; {told}")
                        if d.cause:
                            lines.append(f"           cause déclarée : {d.cause[:160]}")
                        lines.append(f"           {prof.sentence()}")
                    lines.append(f"        → {sent} à signaler, {len(window) - sent} de routine "
                                 "(gardées, non envoyées)")
                    firsts.extend(d.started_at for d in window if d.started_at and (d.hours(now) or 0)
                                  >= records.LONG_HOURS and d.kind in records.UNPLANNED)
                weather_lines(ident, refs, min(firsts) if firsts else None)
        finally:
            tceq.PACE = previous
            if own:
                client.close()
    return lines


GOOGLE_PROBE_QUERIES = ("acrylonitrile", "gallium", "lithium carbonate")  # names of the 3 test CAS only
RELIABLE = 0.7


def google_news_probe(settings: Settings, client: httpx2.Client | None = None) -> dict[str, object]:
    """Decision of 4 November 2026 (full text before the triage): what the Google News items carry, from which
    publishers, and whether an article link leads to the publisher's page by a plain HTTP redirect. Only the names
    of the 3 test materials are searched; the link is asked once, without following it."""
    from goulot.collect import sources
    from goulot.collect.rules import headline_only
    from goulot.pipeline.corroborate import domain_reliability

    own = client is None
    client = client or build_client(load_allowlist(settings.config_dir))
    try:
        items = [it for q in GOOGLE_PROBE_QUERIES for it in sources.google_news(client, f"{q} when:7d")]
        publishers = [it.provider_domain or it.domain for it in items]
        reliable = sorted({p for p in publishers if domain_reliability(p) >= RELIABLE})
        title_only = sum(1 for it in items if headline_only(it.title, it.excerpt))
        out: dict[str, object] = {"items": len(items), "title_only": title_only,
                                  "reliable_items": sum(1 for p in publishers if domain_reliability(p) >= RELIABLE),
                                  "reliable_publishers": reliable, "link": None}
        first = next((it for it in items if it.url.startswith("https://news.google.com/")), None)
        if first is not None:
            response = client.get(first.url, follow_redirects=False)
            location = response.headers.get("location", "") if response.is_redirect else ""
            SAMPLES.mkdir(exist_ok=True)
            (SAMPLES / "google_news_article_link.bin").write_bytes(response.content[:MAX_BYTES])
            body = response.content[:MAX_BYTES].decode("utf-8", "replace")
            out["link"] = {"status": response.status_code, "redirect_host": urlsplit(location).hostname or "",
                           "needs_javascript": "data-n-a-sg" in body or "c-wiz" in body}
        return out
    finally:
        if own:
            client.close()


PORTWATCH_DAYS = 30  # PortWatch publishes about two weeks late (25 October on 6 November 2026)


def portwatch_names(settings: Settings, today: date | None = None) -> tuple[list[str], list[str], str]:
    """Names of the IMF PortWatch chokepoints of the last 30 days compared with the embedded table
    (goulot/data/chokepoints.json): (in PortWatch but not in the table, in the table but not in PortWatch, latest
    day published). The answer is kept in .samples/ like the others."""
    from goulot.chain.places import chokepoints
    from goulot.collect.sources import PORTWATCH, SourceError, arcgis_query

    since = (today or date.today()) - timedelta(days=PORTWATCH_DAYS)
    client = build_client(load_allowlist(settings.config_dir))
    try:
        answer = arcgis_query(client, PORTWATCH, {"where": f"date >= DATE '{since.isoformat()}'",
                                                  "outFields": "date,portid,portname", "returnGeometry": "false",
                                                  "orderByFields": "date", "resultRecordCount": "2000", "f": "json"})
    except SourceError as exc:  # ArcGIS reports a refused query in a JSON body
        raise ValueError(f"PortWatch refused the query: {str(exc)[:160]}") from exc
    finally:
        client.close()
    SAMPLES.mkdir(exist_ok=True)
    (SAMPLES / "portwatch_noms.bin").write_text(json.dumps(answer, ensure_ascii=False), encoding="utf-8")
    features = [f.get("attributes") or {} for f in answer.get("features", [])]
    found = {str(a["portname"]) for a in features if a.get("portname")}
    if not found:
        raise ValueError(f"PortWatch answered no transit for the last {PORTWATCH_DAYS} days")
    latest = max((str(a.get("date") or "")[:10] for a in features), default="")
    table = {c["portwatch_name"] for c in chokepoints().values()}
    return sorted(found - table), sorted(table - found), latest
