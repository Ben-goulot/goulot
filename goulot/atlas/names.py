"""Whether two writings are the same company: a registry says « NOVA Chemicals Corporation (OBPS) » where a report
says « Nova ». Only the words that tell a company apart are compared."""

from __future__ import annotations

import json
from functools import cache, lru_cache
from pathlib import Path

from goulot.collect.sitematch import GENERIC, company_words

COUNTRY_NAMES_FILE = Path(__file__).resolve().parents[1] / "data" / "country_names.json"
MORE_LEGAL_FORMS = frozenset({"ulc", "pte", "sdn", "bhd", "kk", "oy", "asa", "jsc", "pjsc", "ojsc", "tbk"})
MIN_WORD = 3


@cache
def _country_words(country_iso2: str) -> frozenset[str]:
    """The words of the country's English and French names."""
    names: dict[str, dict[str, str]] = json.loads(COUNTRY_NAMES_FILE.read_text(encoding="utf-8"))
    return frozenset(w for lang in ("en", "fr") for w in company_words(names[lang].get(country_iso2, "")))


@lru_cache(maxsize=16384)
def distinctive(name: str, country_iso2: str = "") -> frozenset[str]:
    left_out = GENERIC | MORE_LEGAL_FORMS | _country_words(country_iso2)
    return frozenset(w for w in company_words(name) if len(w) >= MIN_WORD and w not in left_out)


def same_company(a: str | None, b: str | None, country_iso2: str = "") -> bool:
    """Every distinctive word of the shorter name is in the other one."""
    first, second = distinctive(a or "", country_iso2), distinctive(b or "", country_iso2)
    return bool(first and second) and (first <= second or second <= first)
