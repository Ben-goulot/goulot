"""Whether two writings are the same company: a registry says « NOVA Chemicals Corporation (OBPS) » where a report
says « Nova ». Only the words that tell a company apart are compared."""

from __future__ import annotations

import json
from functools import cache, lru_cache
from pathlib import Path

from goulot.collect.sitematch import GENERIC, company_words

COUNTRY_NAMES_FILE = Path(__file__).resolve().parents[1] / "data" / "country_names.json"
MORE_LEGAL_FORMS = frozenset({"ulc", "pte", "sdn", "bhd", "kk", "oy", "asa", "jsc", "pjsc", "ojsc", "tbk"})
# Words that say an activity, not a company.
ACTIVITY_WORDS = frozenset({
    "operations", "operation", "operating", "management", "mines", "coal", "gas", "oil", "asphalt", "aggregates",
    "cement", "ciment", "salt", "steel", "lime", "australasia",
})
MIN_WORD = 3


def _singular(word: str) -> str:
    """« chemicals » and « chemical » are one word; short words and « ss » endings stay as they are."""
    return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss") else word


@cache
def _country_words(country_iso2: str) -> frozenset[str]:
    """The words of the country's English and French names."""
    names: dict[str, dict[str, str]] = json.loads(COUNTRY_NAMES_FILE.read_text(encoding="utf-8"))
    return frozenset(w for lang in ("en", "fr") for w in company_words(names[lang].get(country_iso2, "")))


def _words(name: str, country_iso2: str) -> list[str]:
    """Every word of a name but legal forms, the country's own words and words of one or two letters."""
    left_out = MORE_LEGAL_FORMS | _country_words(country_iso2)
    return [w for w in company_words(name) if len(w) >= MIN_WORD and w not in left_out]


@lru_cache(maxsize=16384)
def distinctive(name: str, country_iso2: str = "") -> frozenset[str]:
    """The words that tell a company apart, in the singular."""
    left_out = GENERIC | ACTIVITY_WORDS
    left_out |= {_singular(w) for w in left_out}
    words = ((w, _singular(w)) for w in _words(name, country_iso2))
    return frozenset(single for w, single in words if w not in left_out and single not in left_out)


def same_company(a: str | None, b: str | None, country_iso2: str = "") -> bool:
    """Every distinctive word of the shorter name is in the other one. A single word is too little alone: one name
    must then also be a shorter writing of the other, activity words included (« Nova », « NOVA Chemicals »)."""
    first, second = distinctive(a or "", country_iso2), distinctive(b or "", country_iso2)
    if not (first and second and (first <= second or second <= first)):
        return False
    if min(len(first), len(second)) > 1:
        return True
    one, other = ({_singular(w) for w in _words(name or "", country_iso2)} for name in (a, b))
    return one <= other or other <= one
