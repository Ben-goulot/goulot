"""Units and forms: what cannot be converted is never added."""

from __future__ import annotations

import pytest

from goulot.atlas.units import CANONICAL_UNITS, FORMS, UNITS, in_product_form, parse_unit, to_canonical


def test_tonnes_per_day_use_365_days() -> None:
    assert to_canonical(1000, "t/d", "t/y") == 365_000


def test_unknown_unit_is_never_converted() -> None:
    assert to_canonical(5, "lorries/week", "t/y") is None
    assert to_canonical(100_000, "b/d", "t/y") is None
    assert to_canonical(5, "t/y", "lorries/week") is None


def test_contained_nitrogen_becomes_ammonia() -> None:
    assert in_product_form(1000, "contained_n", {"contained_n": 1.216}) == 1216


def test_form_without_factor_is_never_converted() -> None:
    assert in_product_form(1000, "mixed_xylenes", {}) is None
    assert in_product_form(1000, "", {}) == 1000
    assert "" in FORMS and "other" in FORMS


def test_unit_synonyms() -> None:
    assert parse_unit("KTA") == parse_unit("kt/a") == "kt/y" and parse_unit("ktpd") == "kt/d"
    assert parse_unit("tonnes / an") == parse_unit("t /an") == "t/y"
    assert parse_unit("Mt / an") == "Mt/y" and parse_unit("MT / an") is None
    assert parse_unit("Mt/an") == parse_unit("million tonnes per year") == "Mt/y"
    assert parse_unit("万吨/年") == "10kt/y" and to_canonical(60, "10kt/y", "t/y") == 600_000
    assert parse_unit("tonnes par jour") == "t/d" and parse_unit("Short tons per year") == "st/y"
    assert parse_unit("barils par jour") == "b/d" and parse_unit("million barrels per day") == "MMb/d"
    assert parse_unit("Mt per year") == "Mt/y" and parse_unit("MT per year") is None
    assert parse_unit("吨／年") == "t/y" and parse_unit("  Bcf/d ") == "bcf/d" and parse_unit("GWH") == "GWh"


def test_ambiguous_units_are_never_guessed() -> None:  # metric or million tonnes; thousand or million barrels
    assert all(parse_unit(text) is None for text in ("MTPA", "MT/y", "mt/y", "mb/d", "Mb/d"))
    assert all(parse_unit(text) is None for text in ("Mtpa", "MT/an", "mt/a", "MB/D", "mb/j", "tons per year", ""))
    assert all(parse_unit(text) is None for text in ("tpd", "tpy", "ktpy", "Mm3/d", "Mm³/an", "Mlb/y", "Mcf/d",
                                                     "tons per day"))


def test_every_unit_parses_to_itself() -> None:
    assert set(CANONICAL_UNITS) <= set(UNITS)
    assert {u: parse_unit(u) for u in UNITS} == {u: u for u in UNITS}


def test_conversions_stay_within_a_dimension() -> None:
    assert to_canonical(1, "lb/y", "t/y") == 0.00045359237
    assert to_canonical(1000, "st/y", "t/y") == 907.18474
    assert to_canonical(1000, "kt/y", "Mt/y") == 1
    assert to_canonical(2, "kt/d", "t/y") == 730_000
    assert to_canonical(3, "MMb/d", "b/d") == 3_000_000
    assert to_canonical(100, "mcm/d", "bcm/y") == 36.5
    assert to_canonical(1, "bcf/d", "bcm/y") == 10.3356
    assert to_canonical(500, "GWh", "TWh") == 0.5
    assert to_canonical(1, "bcm/y", "TWh") is None


SPELLINGS = {
    "t/y": "tonnes per year|metric tons per year|tonnes par an|tonnes métriques par an|t/an|t/a|吨/年|トン/年|톤/년",
    "kt/y": "thousand tonnes per year|kilotonnes per year|milliers de tonnes par an|kilotonnes par an|kt/an|千吨/年|"
            "千トン/年|천톤/년",
    "10kt/y": "万吨/年|万t/a|万トン/年|만톤/년",
    "Mt/y": "million tonnes per year|millions de tonnes par an|Mt/an|百万吨/年|百万トン/年|백만톤/년",
    "t/d": "tonnes per day|tonnes par jour|t/jour|t/j|吨/日|吨/天|トン/日|톤/일",
    "kt/d": "thousand tonnes per day|milliers de tonnes par jour|kilotonnes par jour|kt/j|千吨/日",
    "lb/y": "pounds per year|livres par an|lb/an|lbs/yr",
    "MMlb/y": "million pounds per year|millions de livres par an|MMlb/yr|MM lbs/yr",
    "Blb/y": "billion pounds per year|milliards de livres par an|Blb/yr",
    "st/y": "short tons per year|tonnes courtes par an|st/an",
    "st/d": "short tons per day|tonnes courtes par jour|st/j",
    "b/d": "barrels per day|barils par jour|barils/jour|b/j|bbl/d|桶/日|桶/天|バレル/日|배럴/일",
    "kb/d": "thousand barrels per day|milliers de barils par jour|kb/j|千桶/日",
    "10kb/d": "万桶/日|万桶/天|万バレル/日|만배럴/일",
    "MMb/d": "million barrels per day|millions de barils par jour|MMb/j|MMbbl/d|百万桶/日",
    "bcm/y": "billion cubic metres per year|milliards de mètres cubes par an|milliards de m³ par an|Gm³/an|bcm/a|"
             "十亿立方米/年",
    "100mcm/y": "亿立方米/年|亿方/年|亿m³/年",
    "mcm/d": "million cubic metres per day|millions de mètres cubes par jour|millions de m³ par jour|百万立方米/日",
    "10kcm/d": "万立方米/日|万立方米/天|万方/日|万m³/d",
    "bcf/d": "billion cubic feet per day|milliards de pieds cubes par jour|bcfd",
    "MMcf/d": "million cubic feet per day|millions de pieds cubes par jour|MMcfd|MMscf/d|MMscfd",
    "TWh": "terawatt-hours|térawattheures|太瓦时",
    "GWh": "gigawatt-hours|gigawattheures|吉瓦时",
}


@pytest.mark.parametrize(("unit", "spellings"), SPELLINGS.items())
def test_units_in_every_language_of_the_sources(unit: str, spellings: str) -> None:
    for written in spellings.split("|"):
        # Whatever the case, but for « Mt »: « MT » and « mt » may be metric tonnes.
        cases = [written] if written.startswith("Mt/") else [written, written.upper(), written.lower()]
        assert {text: parse_unit(text) for text in cases} == dict.fromkeys(cases, unit)


def test_new_units_have_their_size() -> None:
    assert to_canonical(1, "st/d", "t/y") == pytest.approx(331.1224301)
    assert to_canonical(1, "MMlb/y", "t/y") == pytest.approx(453.59237)
    assert to_canonical(1, "Blb/y", "t/y") == pytest.approx(453_592.37)
    assert to_canonical(1, "10kb/d", "b/d") == 10_000
    assert to_canonical(1, "100mcm/y", "bcm/y") == pytest.approx(0.1)
    assert to_canonical(1, "10kcm/d", "bcm/y") == pytest.approx(0.00365)
    assert to_canonical(1, "MMcf/d", "bcm/y") == pytest.approx(0.0103356)
