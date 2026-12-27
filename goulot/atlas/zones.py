"""The six zones of the map: every country of the embedded borders belongs to exactly one."""

from __future__ import annotations

import json
from functools import lru_cache

from goulot.chain.geo import DATA_FILE

ZONES = ("china", "asia_other", "middle_east", "europe", "americas", "rest_of_world")

_COUNTRIES = {
    "china": "CN HK MO",
    "asia_other": "AF BD BN BT ID IN IO JP KH KP KR LA LK MM MN MV MY NP PH PK SG TH TL TW VN",
    "middle_east": "AE BH IL IQ IR JO KW LB OM PS QA SA SY YE",
    # Geographic Europe with Ukraine, Moldova, Cyprus and Turkey; Russia and Belarus are elsewhere.
    "europe": "AD AL AT AX BA BE BG CH CY CZ DE DK EE ES FI FO FR GB GG GR HR HU IE IM IS IT JE LI LT LU LV MC MD ME "
              "MK MT NL NO PL PT RO RS SE SI SK SM TR UA VA XK",
    "americas": "AG AI AR AW BB BL BM BO BR BS BZ CA CL CO CR CU CW DM DO EC FK GD GL GT GY HN HT JM KN KY LC MF MS "
                "MX NI PA PE PM PR PY SR SV SX TC TT US UY VC VE VG VI",
}  # every other known country: rest_of_world
_ZONE_OF = {code: zone for zone, codes in _COUNTRIES.items() for code in codes.split()}


@lru_cache(maxsize=1)
def _known() -> frozenset[str]:
    return frozenset(str(country["iso2"]) for country in json.loads(DATA_FILE.read_text(encoding="utf-8")))


def is_country(iso2: str) -> bool:
    """Whether the embedded borders know that code: a group of countries is none."""
    return iso2 in _known()


def zone_of(iso2: str) -> str:
    if not is_country(iso2):
        raise ValueError(f"Code de pays inconnu : {iso2}")
    return _ZONE_OF.get(iso2, "rest_of_world")
