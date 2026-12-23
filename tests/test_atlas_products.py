"""The product list of the world map and its six zones."""

from __future__ import annotations

import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from goulot.atlas.products import INTERNAL_SOURCES, SeriesSpec, load_products
from goulot.atlas.zones import ZONES, zone_of
from goulot.chain import geo
from tests.atlas_helpers import FIXTURE


def document() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    return data


def written(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "produits.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def changed(tmp_path: Path, change: Callable[[dict[str, Any]], None]) -> Path:
    data = copy.deepcopy(document())
    change(data["products"][0])
    return written(tmp_path, data)


def test_fixture_list_loads() -> None:
    products = {p.key: p for p in load_products(FIXTURE)}
    assert set(products) == {"methanol", "ammonia", "caustic_soda", "crude_oil"}
    methanol = products["methanol"]
    assert (methanol.cas, methanol.target_pct, methanol.share_basis, methanol.form) == ("67-56-1", 70, "own", "")
    assert methanol.series[0] == SeriesSpec(1, "czce", "EXAMPLE-EXCHANGE", "daily", True)
    assert methanol.series[1].internal is False
    assert products["crude_oil"].cas is None and products["crude_oil"].hs == ()
    assert products["ammonia"].form_factors == {"contained_n": 1.216}


def test_load_products_refuses_a_file_not_in_utf8(tmp_path: Path) -> None:
    path = tmp_path / "produits.yaml"
    path.write_bytes("products: []  # méthanol".encode("latin-1"))
    with pytest.raises(ValueError, match=r"Liste des produits illisible \(elle n'est pas en UTF-8\) : "):
        load_products(path)


def test_load_products_refuses_duplicate_key_or_cas(tmp_path: Path) -> None:
    for field, value in (("key", "ammonia"), ("cas", "7664-41-7")):
        path = changed(tmp_path, lambda p, field=field, value=value: p.update({field: value}))
        with pytest.raises(ValueError, match=value):
            load_products(path)


@pytest.mark.parametrize(("change", "named"), [
    (lambda p: p.update(main_zone="mars"), "mars"),
    (lambda p: p.update(unit="lorries"), "lorries"),
    (lambda p: p.update(form_factors={"pure": 1.0}), "pure"),
    (lambda p: p["series"][0].update(rank=7), "7"),
])
def test_load_products_refuses_unknown_zone_unit_form_or_rank(tmp_path: Path,
                                                              change: Callable[[dict[str, Any]], None],
                                                              named: str) -> None:
    with pytest.raises(ValueError, match=named):
        load_products(changed(tmp_path, change))


@pytest.mark.parametrize("change", [
    lambda p: p.update(origin="user"),
    lambda p: p["names"].update(it="metanolo"),
    lambda p: p["series"][0].update(price=1.0),
    lambda p: p["names"].pop("en"),
    lambda p: p.update(cas="67-56-2"),
    lambda p: p["series"].append(dict(p["series"][0])),
])
def test_load_products_refuses_other_keys_and_broken_entries(tmp_path: Path,
                                                             change: Callable[[dict[str, Any]], None]) -> None:
    with pytest.raises(ValueError, match="methanol"):
        load_products(changed(tmp_path, change))


def test_load_products_refuses_a_key_beside_products(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="owner"):
        load_products(written(tmp_path, {**document(), "owner": "x"}))


@pytest.mark.parametrize("source", sorted(INTERNAL_SOURCES))
def test_exchange_and_fallback_series_must_be_internal(tmp_path: Path, source: str) -> None:
    path = changed(tmp_path, lambda p: p["series"][0].update(source=source, internal=False))
    with pytest.raises(ValueError, match=source):
        load_products(path)


def test_every_country_has_one_zone() -> None:
    borders = geo._borders()
    assert borders
    assert {zone_of(country["iso2"]) for country in borders} == set(ZONES)
    with pytest.raises(ValueError, match="ZZ"):
        zone_of("ZZ")


@pytest.mark.parametrize(("zone", "countries"), [
    ("china", "CN HK MO"),
    ("asia_other", "TW IN JP KR KP MN AF SG ID"),
    ("middle_east", "SA AE BH IL IQ IR JO KW LB OM PS QA SY YE"),
    ("europe", "DE TR UA MD CY NO GB"),
    ("americas", "US TT GL BR"),
    ("rest_of_world", "RU BY EG AU GE AM AZ KZ UZ ZA"),
])
def test_zone_of_the_great_producers(zone: str, countries: str) -> None:
    assert {code: zone_of(code) for code in countries.split()} == dict.fromkeys(countries.split(), zone)
