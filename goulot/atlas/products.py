"""The product list of the map (`produits.yaml`, private): read, checked against its format, then by code."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, ValidationError

from goulot.atlas.units import CANONICAL_UNITS, FORMS
from goulot.atlas.zones import ZONES
from goulot.chain.identify import normalize_cas

FORMAT_FILE = Path(__file__).resolve().parent / "formats" / "products_v1.json"
# Exchanges and fallback quotes: used for internal measures only, never redistributed.
INTERNAL_SOURCES = frozenset({"czce", "dce", "gfex", "shfe_ine", "stooq", "yahoo_chart"})


@dataclass(frozen=True)
class SeriesSpec:
    rank: int  # like instruments.rank; 6: fallback
    source: str
    series: str
    rhythm: str
    internal: bool


@dataclass(frozen=True)
class AtlasProduct:
    key: str
    cas: str | None
    names: dict[str, str]
    hs: tuple[str, ...]
    unit: str
    registries: dict[str, str]
    series: tuple[SeriesSpec, ...]
    family: str
    priority: int  # 1: products of the crises, 2: with a target, 3: the others
    target_pct: int | None
    main_zone: str
    share_basis: str  # own, or refining when the capacity is not published by site
    form: str  # retained form, in French; empty: the product itself
    form_factors: dict[str, float]  # what one tonne of another published form weighs in the retained one


def _problem(entry: AtlasProduct) -> str | None:
    if entry.cas is not None and normalize_cas(entry.cas) != entry.cas:
        return f"numéro CAS invalide « {entry.cas} »"
    if entry.main_zone not in ZONES:
        return f"zone inconnue « {entry.main_zone} »"
    if entry.unit not in CANONICAL_UNITS:
        return f"unité inconnue « {entry.unit} »"
    for form in entry.form_factors:
        if form not in FORMS or form in ("", "other"):
            return f"forme inconnue « {form} »"
    for s in entry.series:
        if s.source in INTERNAL_SOURCES and not s.internal:
            return f"la série de « {s.source} » doit être marquée « internal »"
    if len({(s.source, s.series) for s in entry.series}) < len(entry.series):
        return "série en double"
    return None


def _refusal(error: ValidationError) -> str:
    """The first breach of the format, said in French."""
    if error.validator == "additionalProperties":
        extra = sorted(str(key) for key in set(error.instance) - set(error.schema["properties"]))
        return f"clé non prévue « {', '.join(extra)} »"
    if error.validator == "required":
        missing = [key for key in error.validator_value if key not in error.instance]
        return f"clé absente « {', '.join(missing)} »"
    return f"valeur refusée {error.instance!r} ({error.json_path})"


def _product(raw: dict[str, Any]) -> AtlasProduct:
    series = tuple(SeriesSpec(s["rank"], s["source"], s["series"], s["rhythm"], s.get("internal", False))
                   for s in raw.get("series", []))
    return AtlasProduct(
        key=raw["key"], cas=raw["cas"], names=dict(raw["names"]), hs=tuple(raw.get("hs", [])), unit=raw["unit"],
        registries=dict(raw.get("registries", {})), series=series, family=raw["family"], priority=raw["priority"],
        target_pct=raw.get("target_pct"), main_zone=raw["main_zone"], share_basis=raw.get("share_basis", "own"),
        form=raw.get("form", ""), form_factors=dict(raw.get("form_factors", {})),
    )


def load_products(path: Path) -> list[AtlasProduct]:
    """`ValueError`, in French and naming the entry, for anything the map could not rely on."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError:
        raise ValueError(f"Liste des produits introuvable : {path}") from None
    except UnicodeDecodeError:
        raise ValueError(f"Liste des produits illisible (elle n'est pas en UTF-8) : {path}") from None
    except yaml.MarkedYAMLError as exc:
        line = f", ligne {exc.problem_mark.line + 1}" if exc.problem_mark else ""
        raise ValueError(f"Liste des produits illisible (YAML){line} : {path}") from None
    except yaml.YAMLError:
        raise ValueError(f"Liste des produits illisible (YAML) : {path}") from None
    schema = json.loads(FORMAT_FILE.read_text(encoding="utf-8"))
    error = next(iter(Draft202012Validator(schema).iter_errors(data)), None)
    if error is not None:
        where = list(error.absolute_path)
        entry = ""
        if len(where) > 1:
            raw = data["products"][where[1]]
            entry = f", produit « {raw.get('key', where[1]) if isinstance(raw, dict) else where[1]} »"
        raise ValueError(f"Liste des produits refusée{entry} : {_refusal(error)}.")
    products = [_product(raw) for raw in data["products"]]
    for p in products:
        problem = _problem(p)
        if problem:
            raise ValueError(f"Liste des produits refusée, produit « {p.key} » : {problem}.")
    for label, values in (("clé", [p.key for p in products]), ("numéro CAS", [p.cas for p in products if p.cas])):
        double = [value for value, count in Counter(values).items() if count > 1]
        if double:
            raise ValueError(f"Liste des produits refusée : {label} en double « {double[0]} ».")
    return products
