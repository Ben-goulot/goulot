"""The structuring request of a report, its price, and the checks of its answer (also run by
`schemas/check_schemas.py`).

The call has no tool and never sees an address; what it returns is data, checked item by item."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

from goulot.atlas.products import AtlasProduct
from goulot.atlas.research import TEXT_CHARS, ZONE_NAMES, KnownSite, ReportSource, _known_lines, _zone, scrub
from goulot.atlas.text import one_line
from goulot.atlas.units import FORMS, parse_unit
from goulot.llm.pricing import Usage, cost_usd
from goulot.llm.prompts import escape, load_prompt, tag
from goulot.llm.validate import schema

MODEL = "claude-sonnet-5-5"
PROMPT = "atlas_structure_v1"
SCHEMA = "atlas_sites_v1"
PURPOSE = "atlas_structure"
BUDGET = "atlas"
MAX_TOKENS = 32_000
BYTES_PER_TOKEN = 3  # an upper estimate: about one token per Chinese character, fewer per Latin letter
USD_PER_REPORT = 0.10
USD_MAX_PER_REPORT = 0.20
KINDS = ("plant", "refinery", "mine", "field", "platform", "export_terminal", "liquefaction", "lng_terminal", "fsru",
         "storage")
STATUSES = ("operating", "idled", "closed", "project")
PRECISIONS = ("exact", "city", "region", "country")
BASES = ("capacity", "production", "intake", "storage", "planned")
FIRST_YEAR = 1800
YEARS_AHEAD = 10
MAX_SHARES_PCT = 105
_KNOWN_ID = re.compile(r"(?i)^(?:site\s*)?(\d{1,12})$")
_ISO2 = re.compile(r"^[A-Z]{2}$")


@dataclass(frozen=True)
class AtlasQuote:
    reports: int
    usd: float
    usd_max: float


# --- the structuring call ---------------------------------------------------------------------------------
def reference_lines(sources: Sequence[ReportSource]) -> list[str]:
    """What the structuring call knows of a source: never its address."""
    return [f"{s.ref} | {s.publisher.replace('|', '/')} | {s.read_on.isoformat()}" for s in sources]


def structure_params(product: AtlasProduct, zone: str, report: str, refs: list[str], known: list[KnownSite],
                     keys: list[str]) -> dict[str, Any]:
    fields = [f"key: {product.key}", f"name_fr: {product.names['fr']}", f"name_en: {product.names['en']}",
              f"cas: {product.cas or 'unknown'}", f"unit: {product.unit}",
              f"form: {product.form or 'le produit lui-même'}"]
    user = "\n\n".join([
        tag("product", "\n".join(escape(line) for line in fields)),
        tag("zone", ZONE_NAMES[zone]),
        tag("research_report", escape(scrub(report))),
        tag("references", "\n".join(escape(scrub(line)) for line in refs)),
        tag("known_sites", _known_lines(known) or "(aucun)"),
        tag("product_keys", "\n".join(escape(key) for key in keys)),
    ])
    return {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": [{"type": "text", "text": load_prompt(PROMPT), "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": schema(SCHEMA)}},
        "messages": [{"role": "user", "content": user}],
    }


def custom_id(report_sha256: str) -> str:
    return f"atlas_{report_sha256[:40]}"


def worst_case_usd(params: dict[str, Any]) -> float:
    """The request's real worst case at the Batch rate: its size for the input, `max_tokens` for the output."""

    def tokens(part: Any) -> int:
        return len(json.dumps(part, ensure_ascii=False).encode("utf-8")) // BYTES_PER_TOKEN

    usage = Usage(input_tokens=tokens([params["messages"], params["output_config"]]),
                  cache_write_tokens=tokens(params["system"]), output_tokens=params["max_tokens"])
    return cost_usd(params["model"], usage, batch=True)


def quote(n_reports: int) -> AtlasQuote:
    return AtlasQuote(n_reports, round(n_reports * USD_PER_REPORT, 2), round(n_reports * USD_MAX_PER_REPORT, 2))


# --- checks of an answer (also run by schemas/check_schemas.py) ----------------------------------------------
def item_refs(item: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(str(r).strip().strip("[]").strip().lower() for r in item["refs"]))


def _refs_problem(item: dict[str, Any], refs: Collection[str]) -> str | None:
    cited = item_refs(item)
    if not cited:
        return "aucun renvoi"
    unknown = [r for r in cited if r not in refs]
    return f"renvoi absent du rapport ({one_line(unknown[0], 20)})" if unknown else None


def _year_problem(year: Any, this_year: int) -> str | None:
    if year is not None and not FIRST_YEAR <= year <= this_year + YEARS_AHEAD:
        return f"année hors limites ({one_line(year, 20)})"
    return None


def _known_id(text: str) -> int | None:
    found = _KNOWN_ID.match(text.strip())
    return int(found.group(1)) if found else None


def _word(text: str) -> str:
    return text.strip().lower()


def site_problem(site: dict[str, Any], known: Collection[int], refs: Collection[str], this_year: int) -> str | None:
    if problem := _refs_problem(site, refs):
        return problem
    country = site["country_iso2"].strip().upper()
    if site["known_id"].strip():
        if _known_id(site["known_id"]) not in known:
            return f"numéro de site inconnu ({one_line(site['known_id'], 40)})"
    else:
        if not one_line(site["name"], TEXT_CHARS):
            return "site sans nom"
        if not country:
            return "pays absent"
    if country and (not _ISO2.match(country) or _zone(country) is None):
        return "code de pays inconnu"
    for field, allowed in (("kind", KINDS), ("status", STATUSES)):
        if _word(site[field]) not in ("", *allowed):
            return f"valeur inattendue pour {field} ({one_line(site[field], 40)})"
    for field, limit in (("lat", 90), ("lon", 180)):
        if site[field] is not None and not (math.isfinite(site[field]) and abs(site[field]) <= limit):
            return "coordonnées hors limites"
    return _year_problem(site["start_year"], this_year) or _year_problem(site["end_year"], this_year)


def _amounts(item: dict[str, Any]) -> list[float]:
    return [item[f] for f in ("value", "low", "high") if item.get(f) is not None]


def capacity_problem(cap: dict[str, Any], refs: Collection[str], this_year: int) -> str | None:
    if problem := _refs_problem(cap, refs):
        return problem
    amounts = _amounts(cap)
    if not all(math.isfinite(a) and a > 0 for a in amounts):
        return "quantité nulle, négative ou invalide"
    if cap["low"] is not None and cap["high"] is not None and cap["low"] > cap["high"]:
        return "fourchette à l'envers"
    if (amounts or cap["unit"].strip()) and parse_unit(cap["unit"]) is None:
        return f"unité inconnue ou à deux sens ({one_line(cap['unit'], 40)})"
    if _word(cap["form"]) not in FORMS:
        return f"forme inconnue ({one_line(cap['form'], 40)})"
    if _word(cap["basis"]) not in (BASES if amounts else ("", *BASES)):
        return f"nature inconnue ({one_line(cap['basis'], 40)})"
    return _year_problem(cap["year"], this_year)


def world_total_problem(total: dict[str, Any], refs: Collection[str], this_year: int) -> str | None:
    """Only asked of a total that has a value."""
    if total["year"] is None:
        return "année absente"
    if _word(total["basis"]) == "planned":
        return "un total mondial n'est jamais une capacité annoncée"
    if total["year"] > this_year:  # it would become the reference in place of the figures observed
        return "total mondial d'une année à venir : une prévision n'est pas un total"
    return capacity_problem({**total, "low": None, "high": None}, refs, this_year)


def input_problem(item: dict[str, Any], refs: Collection[str]) -> str | None:
    if problem := _refs_problem(item, refs):
        return problem
    if not one_line(item["name"], TEXT_CHARS):
        return "intrant sans nom"
    y = item["yield_t_per_t"]
    return None if y is None or (math.isfinite(y) and y > 0) else "rendement invalide"


def substitute_problem(item: dict[str, Any], refs: Collection[str]) -> str | None:
    if problem := _refs_problem(item, refs):
        return problem
    return None if one_line(item["name"], TEXT_CHARS) else "substitut sans nom"


def share_problem(item: dict[str, Any], refs: Collection[str], this_year: int) -> str | None:
    if problem := _refs_problem(item, refs):
        return problem
    country = item["country_iso2"].strip().upper()
    if not _ISO2.match(country) or _zone(country) is None:
        return "code de pays inconnu"
    if not 0 <= item["share_pct"] <= 100:
        return "part hors de 0 à 100 %"
    if item["year"] is None:
        return "année absente"
    return _year_problem(item["year"], this_year)


def years_over_total(shares: Sequence[dict[str, Any]]) -> set[int]:
    """The years whose shares add up to more than the world."""
    totals: dict[int, float] = {}
    for share in shares:
        totals[share["year"]] = totals.get(share["year"], 0) + share["share_pct"]
    return {year for year, total in totals.items() if total > MAX_SHARES_PCT}
