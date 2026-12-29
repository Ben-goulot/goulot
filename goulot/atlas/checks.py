"""The checks the code runs on the map: a site's sources and position, a capacity's unit, probable duplicates and the
totals. They decide what may leave the map (a failed site or capacity is never exported) and what the person reviews.
They flag; they never delete nor merge."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from itertools import combinations
from sqlite3 import Connection, Row
from typing import Any
from urllib.parse import urlsplit

from goulot.atlas import store
from goulot.atlas.names import COUNTRY_NAMES_FILE, _singular, distinctive, same_company
from goulot.atlas.plants import counted_sites, plant_heads, told_apart
from goulot.atlas.units import converted, site_amount
from goulot.chain.geo import country_at, near_country
from goulot.chain.leadtimes import great_circle_km
from goulot.collect.base import fold
from goulot.collect.sitematch import company_words
from goulot.net.allowlist import normalize_host

OWN_DOMAIN_RELIABILITY = 0.7  # the company speaking of its own plant
STRONG, FAIR = 0.9, 0.7  # reliability of one source
CONFIDENCES = ("low", "medium", "high")
OWN_WORD_CHARS = 4
# Words that tell no company apart from the whole world, beside the countries' own names: continents and the
# adjectives companies use, and the words of the trade.
NOBODYS_WORDS = """
    africa african america american asia asian europe european oceania antarctica pacific atlantic
    turkey holland england britain
    arab arabian australian austrian belgian brazilian british canadian chinese danish dutch egyptian emirati
    finnish french german indian indonesian iranian iraqi italian japanese korean kuwaiti malaysian mexican
    nigerian norwegian pakistani polish qatari russian saudi spanish swedish swiss thai turkish vietnamese
    petroleum petrochemical petrochemicals chemical chemicals chemistry energy fertilizer fertilizers fertiliser
    fertilisers refining refinery mining minerals metals materials resources industries industry industrial
    national international global united power steel cement
""".split()  # noqa: SIM905 # easier to read as text
_SECOND_LEVEL = frozenset({"com", "co", "net", "org", "gov", "ac", "or", "ne", "edu", "go"})

OFFSHORE_KINDS = frozenset({"field", "platform", "fsru", "lng_terminal", "export_terminal", "liquefaction"})
OFFSHORE_MAX_KM = 370
ISLAND_MAX_KM = 50  # the embedded borders lack the small islands
DUPLICATE_KM = 5
CITY_DUPLICATE_KM = 30  # one of the two is not placed exactly
OVER_TOTAL = 1.10
OUTLIER_FIGURES, OUTLIER_TIMES = 5, 10  # « out of line » needs that many figures, and that far above the next one
# Territories the embedded borders draw inside another country's outline. A country with no outline at all (Gibraltar,
# Cocos Islands…) has no check of the position.
OUTLINE_OF = {"GF": "FR", "GP": "FR", "MQ": "FR", "RE": "FR", "YT": "FR", "SJ": "NO", "CX": "AU", "BQ": "NL",
              "TK": "NZ"}

# The codes a run replaces; the other notes of `issues_json` are left as they are.
SITE_CODES = ("no_reliable_source", "wrong_country", "far_offshore")
OWNED = frozenset({*SITE_CODES, "unit_unknown", "probable_duplicate"})
# Written by the weekly review (`review.py`), never removed here: the row stays failed until it is corrected.
REVIEW_ERROR = "review_error"
DUPLICATE_REASONS = {"registry_id": "même numéro de registre", "local_name": "même nom local",
                     "operator": "même exploitant", "group": "même groupe"}


@dataclass(frozen=True)
class Issue:
    code: str
    detail: str  # in French: it is shown


@dataclass(frozen=True, kw_only=True)
class SiteView:
    """What the checks read of a site."""

    id: int
    kind: str = "plant"
    name: str = ""
    operator: str | None = None
    group: str | None = None
    local_names: tuple[str, ...] = ()
    registry_ids: Mapping[str, str] = field(default_factory=dict)
    country_iso2: str = "FR"
    city: str = ""
    lat: float | None = None
    lon: float | None = None
    precision: str = "exact"
    products: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Failure:
    """A site, or one of its capacities (`unit_unknown`), that does not leave the map."""

    code: str
    site_id: int
    name: str
    country_iso2: str
    detail: str


@dataclass(frozen=True)
class CheckReport:
    ok: int = 0  # sites
    failed: tuple[Failure, ...] = ()
    duplicates: tuple[tuple[int, int, str], ...] = ()
    over_total: tuple[str, ...] = ()  # product keys
    contradictions: int = 0  # sites holding one, on themselves or on a capacity
    unknown_status: int = 0
    positions_checked: bool = True


# --- sources ----------------------------------------------------------------------------------------------
def registrable_label(host: str) -> str:
    """The label just before the public suffix; without a public suffix list, « com.sa » and its like count as one."""
    labels = host.lower().rstrip(".").split(".")
    suffix = 2 if len(labels) > 1 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL else 1
    return labels[-suffix - 1] if len(labels) > suffix else ""


@lru_cache(maxsize=1)
def _nobodys_words() -> frozenset[str]:
    """In the singular: `NOBODYS_WORDS` and every word of a country's name, in all the languages of the app."""
    names: dict[str, dict[str, str]] = json.loads(COUNTRY_NAMES_FILE.read_text(encoding="utf-8"))
    countries = (w for language in names.values() for name in language.values() for w in company_words(name))
    return frozenset(_singular(w) for w in (*NOBODYS_WORDS, *countries))


def product_words(conn: Connection) -> frozenset[str]:
    """In the singular, every word of the products' names in the base, all languages: a product is nobody's company."""
    return frozenset(_singular(w) for row in conn.execute("SELECT names_json FROM atlas_products")
                     for name in json.loads(row[0]).values() for w in company_words(name))


def _own_words(operator: str | None, group: str | None, products: frozenset[str]) -> set[str]:
    """The words of the company's names that tell it apart, as they are written."""
    found = set()
    for name in (operator or "", group or ""):
        telling = distinctive(name) - _nobodys_words() - products
        found |= {w for w in company_words(name) if len(w) >= OWN_WORD_CHARS and _singular(w) in telling}
    return found


def _reliability(url: str, own_words: set[str]) -> float:
    reliability = store.source_reliability(url)
    if registrable_label(normalize_host(urlsplit(url).hostname or "")) in own_words:
        return max(reliability, OWN_DOMAIN_RELIABILITY)
    return reliability


def site_reliability(urls: Sequence[str], operator: str | None, group: str | None,
                     products: frozenset[str] = frozenset()) -> float:
    words = _own_words(operator, group, products)
    return max((_reliability(url, words) for url in urls), default=0.0)


def confidence(urls: Sequence[str], operator: str | None, group: str | None,
               products: frozenset[str] = frozenset()) -> str:
    """One source of 0.9 or two of 0.7 from different publishers: high; one of 0.7: medium; else low."""
    words = _own_words(operator, group, products)
    found = [(_reliability(url, words), store.source_publisher(url)) for url in urls]
    fair = {publisher for reliability, publisher in found if reliability >= FAIR}
    if any(reliability >= STRONG for reliability, _ in found) or len(fair) > 1:
        return "high"
    return "medium" if fair else "low"


# --- position ---------------------------------------------------------------------------------------------
def _turn(degrees: float) -> float:
    """A difference of longitudes, the short way round."""
    return (degrees + 180) % 360 - 180


def coast_km(lat: float, lon: float, iso2: str, borders: list[dict[str, Any]]) -> float:
    """Distance to the nearest point of the country's outlines; a country may have several."""
    east = max(math.cos(math.radians(lat)), 1e-6)
    best, nearest = math.inf, (0.0, 0.0)
    for country in borders:
        if country["iso2"] != iso2:
            continue
        for ring in country["polygons"]:
            # A flat plane around the point, in degrees of latitude, is enough to pick the nearest segment.
            for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1], strict=True):
                # The second end is taken from the first: a segment never runs round the world the wrong way.
                ax, ay = _turn(x1 - lon) * east, y1 - lat
                dx, dy = _turn(x2 - x1) * east, y2 - y1
                length = dx * dx + dy * dy
                t = max(0.0, min(1.0, -(ax * dx + ay * dy) / length)) if length else 0.0
                x, y = ax + t * dx, ay + t * dy
                if x * x + y * y < best:
                    best, nearest = x * x + y * y, (x, y)
    if math.isinf(best):
        return math.inf
    return great_circle_km(lat, lon, lat + nearest[1], lon + nearest[0] / east)


def position_issue(site: SiteView, lat: float, lon: float, borders: list[dict[str, Any]]) -> Issue | None:
    iso2 = site.country_iso2
    holder = OUTLINE_OF.get(iso2, iso2)
    own = [country for country in borders if country["iso2"] == holder]
    if not own:
        return None
    if country_at(lat, lon, own) or near_country(lat, lon, holder, own):
        return None
    if found := country_at(lat, lon, borders):
        return Issue("wrong_country", f"point situé en {found}, pas en {iso2}")
    limit = OFFSHORE_MAX_KM if site.kind in OFFSHORE_KINDS else ISLAND_MAX_KM
    km = coast_km(lat, lon, holder, own)
    if km <= limit:
        return None
    return Issue("far_offshore", f"point en mer à {km:.0f} km des côtes ({iso2}), {limit} km au plus")


def check_site(site: SiteView, urls: Sequence[str], borders: list[dict[str, Any]] | None,
               products: frozenset[str] = frozenset()) -> list[Issue]:
    """Without coordinates, or without the borders' file, no check of the position."""
    found = []
    if site_reliability(urls, site.operator, site.group, products) < FAIR:
        found.append(Issue("no_reliable_source", "aucune source de fiabilité 0,7 ou plus"))
    lat, lon = site.lat, site.lon
    if borders and lat is not None and lon is not None and (problem := position_issue(site, lat, lon, borders)):
        found.append(problem)
    return found


# --- duplicates -------------------------------------------------------------------------------------------
def _distance_km(a: SiteView, b: SiteView) -> float | None:
    if a.lat is None or a.lon is None or b.lat is None or b.lon is None:
        return None
    return great_circle_km(a.lat, a.lon, b.lat, b.lon)


def _local(site: SiteView) -> set[str]:
    return {written for name in site.local_names if (written := fold(name).strip())}


def town_key(city: str) -> str:
    """A town as it is compared: letters only, without accents, so that « La Porte » is « LaPorte »."""
    return "".join(c for c in fold(city) if c.isalpha())


def duplicate_reason(a: SiteView, b: SiteView) -> str | None:
    """Why two sites of one country look like the same plant; the first reason that holds."""
    if told_apart(a.registry_ids, b.registry_ids):  # two numbers, two plants, whatever else they share
        return None
    if (a.kind == "field") != (b.kind == "field"):
        return None
    if any(number and b.registry_ids.get(registry) == number for registry, number in a.registry_ids.items()):
        return "registry_id"
    country = a.country_iso2
    km = _distance_km(a, b)
    if km is None:
        if not a.products & b.products:
            return None
        if _local(a) & _local(b):
            return "local_name"
        one, other = town_key(a.city), town_key(b.city)
        if one and other and one != other:  # without a distance, two towns are two plants
            return None
        return "operator" if same_company(a.operator, b.operator, country) else None
    if km >= (DUPLICATE_KM if a.precision == b.precision == "exact" else CITY_DUPLICATE_KM):
        return None
    if _local(a) & _local(b):
        return "local_name"
    if same_company(a.operator, b.operator, country):
        return "operator"
    pairs = ((a.group, b.group), (a.group, b.operator), (a.operator, b.group))
    return "group" if any(same_company(x, y, country) for x, y in pairs) else None


def _candidates(sites: list[SiteView]) -> set[tuple[int, int]]:
    """The pairs of one country worth comparing, as positions in `sites`: never all of them."""
    found: set[tuple[int, int]] = set()

    def keep(i: int, j: int) -> None:
        if i != j:
            found.add((min(i, j), max(i, j)))

    reach = CITY_DUPLICATE_KM / 111  # in degrees of latitude
    placed = sorted((lat, i) for i, s in enumerate(sites) if (lat := s.lat) is not None and s.lon is not None)
    for at, (lat, i) in enumerate(placed):
        for other_lat, j in placed[at + 1:]:
            if other_lat - lat > reach:
                break
            km = _distance_km(sites[i], sites[j])
            if km is not None and km < CITY_DUPLICATE_KM:
                keep(i, j)
    numbers: dict[tuple[str, str], list[int]] = {}
    words: dict[str, list[int]] = {}
    local_names: dict[str, list[int]] = {}
    for i, s in enumerate(sites):
        for item in s.registry_ids.items():
            numbers.setdefault(item, []).append(i)
        for word in distinctive(s.operator or "", s.country_iso2):
            words.setdefault(word, []).append(i)
        for name in _local(s):
            local_names.setdefault(name, []).append(i)
    for group in numbers.values():
        for i, j in combinations(group, 2):
            keep(i, j)
    for i, s in enumerate(sites):
        if s.lat is None or s.lon is None:
            shared = [words[word] for word in distinctive(s.operator or "", s.country_iso2)]
            shared += [local_names[name] for name in _local(s)]
            for group in shared:
                for j in group:
                    keep(i, j)
    return found


def find_duplicates(sites: Sequence[SiteView]) -> list[tuple[int, int, str]]:
    """(lower number, higher number, reason) of each probable duplicate, sites of one country only."""
    countries: dict[str, list[SiteView]] = {}
    for site in sorted(sites, key=lambda s: s.id):
        countries.setdefault(site.country_iso2, []).append(site)
    found = []
    for group in countries.values():
        for i, j in _candidates(group):
            if reason := duplicate_reason(group[i], group[j]):
                found.append((group[i].id, group[j].id, reason))
    return sorted(found)


# --- totals -----------------------------------------------------------------------------------------------
def check_totals(placed: float, world: float | None) -> str | None:
    return "over_world_total" if world and placed > OVER_TOTAL * world else None


def _over_total(conn: Connection, counted: set[int], plants: Mapping[int, int]) -> tuple[str, ...]:
    """The products whose placed capacity passes the published world total of the same nature. `counted`: the sites
    that may count; `plants`: the groups of probable duplicates, counted as in the shares."""
    found = []
    for product in conn.execute("SELECT key, unit, form_factors_json FROM atlas_products ORDER BY key").fetchall():
        factors = json.loads(product["form_factors_json"])
        worlds: dict[str, tuple[int, float]] = {}  # nature -> the latest year, its largest figure
        for total in conn.execute("SELECT * FROM atlas_world_totals WHERE product_key = ?", (product["key"],)):
            value = converted(total["value"], total, product["unit"], factors)
            if value is not None:
                worlds[total["basis"]] = max(worlds.get(total["basis"], (0, 0.0)), (total["year"], value))
        for basis, (_, world) in worlds.items():
            sites: dict[int, list[Row]] = {}
            for row in conn.execute("SELECT * FROM atlas_capacities WHERE product_key = ? AND basis = ? "
                                    "AND check_state = 'ok' ORDER BY site_id, id", (product["key"], basis)):
                if row["site_id"] in counted:
                    sites.setdefault(row["site_id"], []).append(row)
            placed = {number: amount for number, rows in sites.items()
                      if (amount := site_amount(rows, product["unit"], factors, year=None, middle=False))}
            if check_totals(sum(placed[number] for number in counted_sites(conn, placed, plants)), world):
                found.append(product["key"])
                break
    return tuple(found)


def out_of_line(conn: Connection) -> dict[int, int]:
    """capacity -> how many times the next figure, for the greatest of its product and basis when it stands far above.
    A wrong unit or a digit too many looks like this, and so does a true giant: it is for a person to say, nothing
    fails. One figure per plant, its greatest: another year of the same plant is not « the next one »."""
    groups: dict[tuple[str, str], dict[int, tuple[float, int]]] = {}  # product, basis -> site -> (figure, capacity)
    for row in conn.execute(
            "SELECT c.id, c.site_id, c.product_key, c.basis, c.value, c.unit, c.form, p.unit AS product_unit, "
            "p.form_factors_json FROM atlas_capacities c JOIN atlas_products p ON p.key = c.product_key "
            "JOIN atlas_sites s ON s.id = c.site_id WHERE c.value IS NOT NULL AND c.check_state <> 'failed' "
            "AND s.check_state <> 'failed' AND s.merged_into IS NULL ORDER BY c.id"):
        value = converted(row["value"], row, row["product_unit"], json.loads(row["form_factors_json"]))
        if value is None:
            continue
        sites = groups.setdefault((row["product_key"], row["basis"]), {})
        if value > sites.get(row["site_id"], (0.0, 0))[0]:
            sites[row["site_id"]] = (value, row["id"])
    found = {}
    for sites in groups.values():
        if len(sites) >= OUTLIER_FIGURES:
            (top, capacity), (following, _) = sorted(sites.values(), reverse=True)[:2]
            if top >= OUTLIER_TIMES * following:
                found[capacity] = int(top / following)
    return found


# --- the run ----------------------------------------------------------------------------------------------
def read_sites(conn: Connection) -> list[tuple[SiteView, Row]]:
    """Merged sites are never read."""
    products: dict[int, set[str]] = {}
    for row in conn.execute("SELECT site_id, product_key FROM atlas_capacities"):
        products.setdefault(row["site_id"], set()).add(row["product_key"])
    found = []
    for row in conn.execute("SELECT * FROM atlas_sites WHERE merged_into IS NULL ORDER BY id"):
        view = SiteView(
            id=row["id"], kind=row["kind"], name=row["name"], operator=row["operator"], group=row["group_name"],
            local_names=tuple(json.loads(row["local_names_json"])),
            registry_ids=json.loads(row["registry_ids_json"]), country_iso2=row["country_iso2"], city=row["city"],
            lat=row["lat"], lon=row["lon"], precision=row["precision"], products=frozenset(products.get(row["id"], ())))
        found.append((view, row))
    return found


def _write(conn: Connection, table: str, row_id: int, state: str, trust: str, notes: list[dict[str, Any]]) -> None:
    """`table` comes from this module only."""
    conn.execute(f"UPDATE {table} SET check_state = ?, confidence = ?, issues_json = ? "  # noqa: S608 # nosec B608
                 "WHERE id = ?", (state, trust, json.dumps(notes, ensure_ascii=False), row_id))


def _reviewed_wrong(notes: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((n for n in notes if n.get("code") == REVIEW_ERROR), None)


def _check_capacities(conn: Connection, names: Mapping[int, SiteView], read_again: set[int]) -> list[Failure]:
    """A capacity keeps a single source, so its confidence is not worked out again: the failure keeps the former one
    (« was »), put back when the cause disappears. A capacity without value has nothing to convert."""
    failures = []
    rows = conn.execute("SELECT c.*, p.unit AS product_unit, p.form_factors_json, p.names_json FROM atlas_capacities c "
                        "JOIN atlas_products p ON p.key = c.product_key ORDER BY c.site_id, c.id").fetchall()
    for row in rows:
        site = names.get(row["site_id"])
        if site is None:
            continue
        notes = json.loads(row["issues_json"])
        before = next((n for n in notes if n.get("code") == "unit_unknown"), None)
        kept = [n for n in notes if n.get("code") not in OWNED]
        trust = before["was"] if before else row["confidence"]
        amounts = [row[c] for c in ("value", "value_low", "value_high") if row[c] is not None]
        factors = json.loads(row["form_factors_json"])
        wrong = _reviewed_wrong(kept) is not None
        low = wrong or row["batch_id"] in read_again
        if not amounts or converted(amounts[0], row, row["product_unit"], factors) is not None:
            _write(conn, "atlas_capacities", row["id"], "failed" if wrong else "ok", "low" if low else trust, kept)
            continue
        form = f", forme {row['form']}" if row["form"] else ""
        product = json.loads(row["names_json"]).get("fr", row["product_key"])
        detail = f"{product} : unité {row['unit']}{form} sans conversion"
        _write(conn, "atlas_capacities", row["id"], "failed", "low",
               [*kept, {"code": "unit_unknown", "detail": detail, "was": trust}])
        failures.append(Failure("unit_unknown", site.id, site.name, site.country_iso2, detail))
    return failures


def run_checks(conn: Connection, borders: list[dict[str, Any]] | None, now: datetime) -> CheckReport:
    """Every site and capacity is judged again from what the map holds, in the caller's transaction: run twice, the
    same result. `now` is part of the interface; no check depends on the day yet."""
    sites = read_sites(conn)
    urls: dict[int, list[str]] = {}
    for row in conn.execute("SELECT DISTINCT l.site_id, s.url FROM atlas_site_sources l JOIN atlas_sources s "
                            "ON s.id = l.source_id ORDER BY l.site_id, s.url"):
        urls.setdefault(row["site_id"], []).append(row["url"])
    duplicates = find_duplicates([view for view, _ in sites])
    pairs: dict[int, list[dict[str, Any]]] = {}
    for first, second, reason in duplicates:
        for one, other in ((first, second), (second, first)):
            said = f"avec le site {other} ({DUPLICATE_REASONS[reason]})"
            # `other`: what the shares read, never the French sentence.
            pairs.setdefault(one, []).append({"code": "probable_duplicate", "detail": said, "other": other})
    words = product_words(conn)
    read_again = {row[0] for row in conn.execute("SELECT id FROM atlas_batches WHERE review_state = 'rereview'")}
    failures: list[Failure] = []
    ok, counted, contradicted, unknown = 0, set(), set(), 0
    for view, row in sites:
        mine = urls.get(view.id, [])
        problems = check_site(view, mine, borders, words)
        notes = [n for n in json.loads(row["issues_json"]) if n.get("code") not in OWNED]
        codes = {n.get("code") for n in notes}
        if "contradiction" in codes:
            contradicted.add(view.id)
        unknown += "status_unknown" in codes
        notes += [{"code": i.code, "detail": i.detail} for i in problems] + pairs.get(view.id, [])
        if wrong := _reviewed_wrong(notes):
            problems.append(Issue(REVIEW_ERROR, str(wrong.get("detail") or "sans note")))
        low = problems or row["batch_id"] in read_again  # a batch being read again stays low
        trust = "low" if low else confidence(mine, view.operator, view.group, words)
        _write(conn, "atlas_sites", view.id, "failed" if problems else "ok", trust, notes)
        failures += [Failure(i.code, view.id, view.name, view.country_iso2, i.detail) for i in problems]
        if not problems:
            ok += 1
            if row["status"] not in ("project", "closed"):
                counted.add(view.id)
    names = {view.id: view for view, _ in sites}
    failures += _check_capacities(conn, names, read_again)
    for row in conn.execute("SELECT site_id, issues_json FROM atlas_capacities"):
        if row["site_id"] in names and any(n.get("code") == "contradiction" for n in json.loads(row["issues_json"])):
            contradicted.add(row["site_id"])
    order = [*SITE_CODES, REVIEW_ERROR, "unit_unknown"]
    failures.sort(key=lambda f: (order.index(f.code), f.site_id))
    plants = plant_heads((first, second) for first, second, _ in duplicates)
    return CheckReport(ok=ok, failed=tuple(failures), duplicates=tuple(duplicates),
                       over_total=_over_total(conn, counted, plants), contradictions=len(contradicted),
                       unknown_status=unknown, positions_checked=bool(borders))
