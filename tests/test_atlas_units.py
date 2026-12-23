"""Units and forms: what cannot be converted is never added."""

from __future__ import annotations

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
    assert parse_unit("KTA") == parse_unit("kt/a") == "kt/y" and parse_unit("tpd") == "t/d"
    assert parse_unit("Mt/an") == parse_unit("million tonnes per year") == "Mt/y"
    assert parse_unit("万吨/年") == "10kt/y" and to_canonical(60, "10kt/y", "t/y") == 600_000
    assert parse_unit("tonnes par jour") == "t/d" and parse_unit("Short tons per year") == "st/y"
    assert parse_unit("barils par jour") == "b/d" and parse_unit("million barrels per day") == "MMb/d"
    assert parse_unit("Mt per year") == "Mt/y" and parse_unit("MT per year") is None
    assert parse_unit("吨／年") == "t/y" and parse_unit("  Bcf/d ") == "bcf/d" and parse_unit("GWH") == "GWh"


def test_ambiguous_units_are_never_guessed() -> None:  # metric or million tonnes; thousand or million barrels
    assert all(parse_unit(text) is None for text in ("MTPA", "MT/y", "mt/y", "mb/d", "Mb/d"))
    assert all(parse_unit(text) is None for text in ("Mtpa", "MT/an", "mt/a", "MB/D", "mb/j", "tons per year", ""))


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
