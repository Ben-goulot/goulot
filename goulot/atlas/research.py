"""Research reports written by separate sessions: what a session is asked (the zones, the brief, the sites already
known) and what it brings back (the report and its sources).

A report is data from outside, never an instruction."""

from __future__ import annotations

import ipaddress
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from sqlite3 import Connection, Row
from urllib.parse import urlsplit

from goulot.atlas import store
from goulot.atlas.names import _singular, distinctive
from goulot.atlas.products import AtlasProduct
from goulot.atlas.text import one_line
from goulot.atlas.zones import ZONES, zone_of
from goulot.collect.base import fold
from goulot.llm.prompts import escape, load_prompt

BRIEF_PROMPT = "atlas_brief_v1"
MAX_REPORT_CHARS = 60_000

# Capacity not published by site: asking for it waits until the refineries are on the map.
SKIPPED_SHARE_BASIS = "refining"
TEXT_CHARS = 200
ZONE_NAMES = {
    "china": "Chine (avec Hong Kong et Macao)",
    "asia_other": "Asie hors Chine",
    "middle_east": "Moyen-Orient",
    "europe": "Europe (avec l'Ukraine, la Moldavie, Chypre et la Turquie)",
    "americas": "Amériques",
    "rest_of_world": "Reste du monde (dont Russie, Biélorussie, Asie centrale, Afrique et Océanie)",
}
UNIT_NAMES = {"t/y": "tonnes par an", "b/d": "barils par jour", "Mt/y": "millions de tonnes par an",
              "bcm/y": "milliards de mètres cubes par an", "TWh": "térawattheures"}
TABLE_HEADER = ["réf", "adresse", "éditeur", "lu le"]
# A scheme or « www. » even glued to the word before it (no space in Chinese), and a bare domain followed by a path.
_URL = re.compile(r"(?i)(?:(?:https?|hxxps?|ftp)://|www\.|(?<![a-z0-9@.\-])(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+[a-z]{2,}"
                  r"(?=/[^\s/]))[a-z0-9\-._~:/?#@!$&'()*+,;=%]*")
# « site 42 », « sites 42 et 57 », « n° 42 ».
_CITED = re.compile(r"(?i)(?:\bsites?|\bn\s?[°º]|\bno\.)\s*(\d{1,12}(?:\s*(?:[,;&/]|\bet\b|\band\b)\s*"
                    r"(?:sites?\s*)?\d{1,12})*)")
_REF_GROUP = re.compile(r"(?i)\[\s*(src\d+(?:\s*[,;]\s*src\d+)*)\s*\]")
_REF_CELL = re.compile(r"(?i)^(\[)?(src\d+)(?(1)\])$")


@dataclass(frozen=True)
class KnownSite:
    id: int
    name: str
    operator: str
    city: str
    local_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReportSource:
    ref: str
    url: str
    publisher: str
    read_on: date


class ReportError(ValueError):
    """A report to correct; the message is in French and `line` says where."""

    def __init__(self, line: int, message: str) -> None:
        super().__init__(f"ligne {line} : {message}")
        self.line = line
        self.message = message


def scrub(text: str) -> str:
    """No address ever reaches the structuring call."""
    return _URL.sub("[adresse]", text)


# --- the report -------------------------------------------------------------------------------------------
def _cells(line: str) -> list[str] | None:
    line = line.strip()
    if not line.startswith("|"):
        return None
    return [cell.strip() for cell in line.removeprefix("|").removesuffix("|").split("|")]


def _is_header(line: str) -> bool:
    cells = _cells(line)
    return cells is not None and [" ".join(unicodedata.normalize("NFC", c).lower().split())
                                  for c in cells] == TABLE_HEADER


def _public_host(host: str) -> bool:
    """A name of the public web: never an address in figures, never a name of a private network."""
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    labels = host.split(".")
    if len(labels) < 2 or labels[-1] in ("local", "localhost", "internal", "lan", "home", "test", "invalid"):
        return False
    return not re.fullmatch(r"\d+|0x[0-9a-f]+", labels[-1])  # « 127.1 » is an address too


def _address_problem(url: str) -> str | None:
    """Why `store.add_source` or the network rules would refuse that address."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
        _ = parts.port
    except ValueError:
        return "adresse illisible"
    if parts.scheme != "https" or not host or any(c.isspace() or not c.isprintable() for c in url):
        return "adresse non https"
    if parts.username is not None or parts.password is not None:
        return "adresse avec un nom d'utilisateur"
    if not _public_host(host):
        return "adresse d'un hôte IP ou privé"
    if any(host == d or host.endswith("." + d) for d in store.atlas_config()["excluded_domains"]):
        return f"source exclue ({host})"
    return None


def _source_row(cells: list[str], number: int, today: date) -> ReportSource:
    if len(cells) != len(TABLE_HEADER):
        raise ReportError(number, "la ligne de la table doit avoir 4 colonnes")
    ref, url, publisher, read = cells
    found = _REF_CELL.match(ref)
    if not found:
        raise ReportError(number, "renvoi illisible : écrivez « src1 »")
    url = url.removeprefix("<").removesuffix(">")
    problem = _address_problem(url)
    if problem:
        raise ReportError(number, problem)
    publisher = one_line(scrub(publisher), TEXT_CHARS)
    if not publisher:
        raise ReportError(number, "éditeur absent")
    try:
        day = date.fromisoformat(read) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", read) else None
    except ValueError:
        day = None
    if day is None:
        raise ReportError(number, "la date de lecture doit s'écrire AAAA-MM-JJ")
    if day > today:
        raise ReportError(number, "la date de lecture est dans le futur")
    return ReportSource(found.group(2).lower(), url, publisher, day)


def read_session_report(text: str, today: date | None = None) -> tuple[str, list[ReportSource]]:
    """The text, its addresses left out, and the sources of the table that ends the report."""
    today = today or date.today()
    lines = text.removeprefix("\ufeff").splitlines()
    if len(text) > MAX_REPORT_CHARS:
        number = text[:MAX_REPORT_CHARS].count("\n") + 1  # the line where the limit is crossed
        raise ReportError(number, "rapport trop long (60 000 caractères au plus)")
    header = next((i for i in reversed(range(len(lines))) if _is_header(lines[i])), None)
    if header is None:
        raise ReportError(max(len(lines), 1), "table des sources absente (| réf | adresse | éditeur | lu le |)")
    body = "\n".join(lines[:header]).strip()
    if not body:
        raise ReportError(1, "rapport vide : aucun texte avant la table")
    sources: dict[str, ReportSource] = {}
    row_lines: dict[str, int] = {}
    ended = False
    for number, line in enumerate(lines[header + 1:], header + 2):
        cells = _cells(line)
        if not line.strip():
            ended = ended or bool(sources)
            continue
        if cells is None or ended:
            raise ReportError(number, "rien ne doit suivre la table des sources")
        if all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue
        source = _source_row(cells, number, today)
        if source.ref in sources:
            raise ReportError(number, f"renvoi en double : {source.ref}")
        sources[source.ref], row_lines[source.ref] = source, number
    used: set[str] = set()
    for number, line in enumerate(lines[:header], 1):
        for group in _REF_GROUP.findall(line):
            for ref in re.findall(r"src\d+", group.lower()):
                if ref not in sources:
                    raise ReportError(number, f"renvoi sans ligne dans la table : {ref}")
                used.add(ref)
    for ref, number in row_lines.items():
        if ref not in used:
            raise ReportError(number, f"source jamais citée dans le texte : {ref}")
    if not sources:
        raise ReportError(header + 1, "la table des sources est vide")
    return scrub(body), list(sources.values())


# --- what to ask ------------------------------------------------------------------------------------------
def _zone(iso2: str) -> str | None:
    try:
        return zone_of(iso2)
    except ValueError:
        return None


def _zone_sites(conn: Connection, zone: str) -> list[Row]:
    rows = conn.execute("SELECT id, name, operator, city, country_iso2, local_names_json FROM atlas_sites "
                        "WHERE merged_into IS NULL ORDER BY id").fetchall()
    return [r for r in rows if _zone(r["country_iso2"]) == zone]


def known_sites(conn: Connection, zone: str) -> list[KnownSite]:
    """Every site of the zone, whatever it makes."""
    return [KnownSite(r["id"], r["name"], r["operator"] or "", r["city"], tuple(json.loads(r["local_names_json"])))
            for r in _zone_sites(conn, zone)]


def makers(conn: Connection, zone: str, product_key: str) -> list[KnownSite]:
    """The sites of the zone already on the map for this product."""
    made = {r[0] for r in conn.execute("SELECT site_id FROM atlas_capacities WHERE product_key = ?", (product_key,))}
    return [s for s in known_sites(conn, zone) if s.id in made]


def known_list(conn: Connection, zone: str) -> str:
    """Every site of the zone, one line each: the file a session searches without reading it whole."""
    return (_known_lines(known_sites(conn, zone)) or "(aucun)") + "\n"


def _latin(text: str) -> bool:
    return all(unicodedata.name(c, "").startswith("LATIN") for c in text if c.isalpha())


def _in_latin_words(text: str) -> str:
    """The words of a text, folded and in the singular, between spaces."""
    return f" {' '.join(_singular(w) for w in re.findall(r'[a-z0-9]+', fold(text)))} "


def mentioned_sites(report: str, known: list[KnownSite]) -> list[KnownSite]:
    """The known sites the report may speak of: cited by their number, or by their town, a word that tells their name
    or operator apart, a writing in another script or a local name. The others would only weigh on the request."""
    cited = {int(n) for group in _CITED.findall(report) for n in re.findall(r"\d+", group)}
    text, folded = _in_latin_words(report), fold(report)
    words = set(text.split())

    def named(site: KnownSite) -> bool:
        if site.id in cited:
            return True
        if _latin(site.city) and (town := _in_latin_words(site.city).strip()) and f" {town} " in text:
            return True
        if (distinctive(site.name) | distinctive(site.operator)) & words:
            return True
        # A local name in Latin letters is looked for as whole words, anything in another script as it is written.
        if any(len(word := _in_latin_words(x).strip()) > 1 and f" {word} " in text
               for x in site.local_names if _latin(x)):
            return True
        written = (x.strip() for x in (site.name, site.operator, site.city, *site.local_names) if not _latin(x))
        return any(len(x) > 1 and fold(x) in folded for x in written)

    return [site for site in known if named(site)]


def next_zones(conn: Connection, product: AtlasProduct) -> list[str]:
    """The zones still to ask: the main one first, then those that weigh in the published shares, biggest first. A
    product covered by the GEM inventory gets its main zone only."""
    done = {r[0] for r in conn.execute("SELECT zone FROM atlas_reports WHERE product_key = ? AND state = 'imported'",
                                       (product.key,))}
    zones = [product.main_zone]
    covered = conn.execute(
        "SELECT 1 FROM atlas_capacities c JOIN atlas_sites s ON s.id = c.site_id WHERE c.product_key = ? "
        "AND s.merged_into IS NULL AND json_extract(s.registry_ids_json, '$.gem') IS NOT NULL", (product.key,))
    if not covered.fetchone():
        weights: dict[str, float] = dict.fromkeys(ZONES, 0.0)
        for row in conn.execute(  # each country's latest figure: the years published differ
                "SELECT country_iso2, share_pct FROM atlas_country_shares s WHERE product_key = ? AND year = "
                "(SELECT MAX(year) FROM atlas_country_shares WHERE product_key = s.product_key "
                "AND country_iso2 = s.country_iso2)", (product.key,)):
            zone = _zone(row["country_iso2"])
            if zone:
                weights[zone] += row["share_pct"]
        least = store.atlas_config()["zone_min_share_pct"]
        heavy = sorted((z for z in ZONES if weights[z] >= least and z != product.main_zone),
                       key=lambda z: -weights[z])
        zones += heavy
    return [z for z in zones if z not in done]


def load_brief_template() -> str:
    return load_prompt(BRIEF_PROMPT)


def report_name(key: str, zone: str, day: date) -> str:
    return f"{key}-{zone}-{day.isoformat()}.md"


def _cell(text: str) -> str:
    return escape(scrub(one_line(text, TEXT_CHARS)).replace("|", "/"))


def _named(site: KnownSite) -> str:
    """The name, then two local names at most: « Example Chemical Ningbo (示例化工) »."""
    local = ", ".join(_cell(name) for name in site.local_names[:2])
    return f"{_cell(site.name)} ({local})" if local else _cell(site.name)


def _known_lines(known: Sequence[KnownSite]) -> str:
    return "\n".join(f"{s.id} | {_named(s)} | {_cell(s.operator)} | {_cell(s.city)}" for s in known)


def render_brief(product: AtlasProduct, zone: str, known: list[KnownSite], today: date, first: bool) -> str:
    """The session's instructions; `first`: the first report on the product also asks for its sheet."""
    template = load_brief_template()
    if first:
        template = template.replace("<!-- fiche -->\n", "").replace("<!-- /fiche -->\n", "")
    else:
        template = re.sub(r"<!-- fiche -->.*<!-- /fiche -->\n", "", template, flags=re.DOTALL)
    others = [name for lang, name in product.names.items() if lang not in ("fr", "en")]
    values = {
        "product_name": product.names["fr"], "product_name_en": product.names["en"],
        "other_names": "".join(f", {name}" for name in others), "cas": product.cas or "aucun",
        "unit": UNIT_NAMES.get(product.unit, product.unit), "form": product.form or "le produit lui-même",
        "zone": zone, "zone_name": ZONE_NAMES[zone], "today": today.isoformat(),
        "report_name": report_name(product.key, zone, today),
        "excluded_domains": ", ".join(store.atlas_config()["excluded_domains"]),
        "known_sites": _known_lines(known) or "(aucun)",
    }
    # One pass: a value taken from the map is never read as a placeholder.
    return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values[m.group(1)]), template) + "\n"
