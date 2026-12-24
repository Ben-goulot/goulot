"""Units and forms of the map's quantities. `None` means « never added »: an unknown or ambiguous unit, a unit of
another dimension, or a form without a fixed factor."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from sqlite3 import Row

CANONICAL_UNITS = ("t/y", "b/d", "Mt/y", "bcm/y", "TWh")

# unit: (dimension, size in the dimension's base unit). A conversion only exists within a dimension.
UNITS: dict[str, tuple[str, float]] = {
    "t/y": ("mass", 1), "kt/y": ("mass", 1_000), "10kt/y": ("mass", 10_000), "Mt/y": ("mass", 1_000_000),
    "t/d": ("mass", 365), "kt/d": ("mass", 365_000),
    "lb/y": ("mass", 0.00045359237), "MMlb/y": ("mass", 453.59237), "Blb/y": ("mass", 453_592.37),
    "st/y": ("mass", 0.90718474), "st/d": ("mass", 0.90718474 * 365),
    "b/d": ("oil", 1), "kb/d": ("oil", 1_000), "10kb/d": ("oil", 10_000), "MMb/d": ("oil", 1_000_000),
    "bcm/y": ("gas", 1), "100mcm/y": ("gas", 0.1), "mcm/d": ("gas", 0.365), "10kcm/d": ("gas", 0.00365),
    "bcf/d": ("gas", 10.3356), "MMcf/d": ("gas", 0.0103356),
    "TWh": ("energy", 1), "GWh": ("energy", 0.001),
}

FORMS = ("", "contained_n", "p2o5", "h3po4", "contained_li", "lce", "solution_50", "solution_32", "mixed_xylenes",
         "other")

# Spellings, compared in lower case after NFKC (« m³ » reads « m3 »): a quantity followed by a period, or a whole
# compact abbreviation. « mt », « mb », « mlb », « mcf » and « Mm3 » are absent on purpose: they have two meanings, as
# do « tpd », « tpy » and « ktpy » (short tons in US permits).
def _counted(english: str, french: tuple[str, str], nouns: tuple[str, ...], noms: tuple[str, ...]) -> tuple[str, ...]:
    """« million barrel(s) », « million(s) de baril(s) »: every multiplier, singular and plural."""
    return tuple(f"{english} {noun}" for noun in nouns) + tuple(f"{m} de {nom}" for m in french for nom in noms)


_TONS = ("tonne", "tonnes", "metric ton", "metric tons", "metric tonne", "metric tonnes")
_TONNES = ("tonne", "tonnes", "tonne métrique", "tonnes métriques")
_MILLIONS, _MILLIERS = ("million", "millions"), ("millier", "milliers")
_MILLIARDS = ("milliard", "milliards")
_CUBES = ("cubic metre", "cubic metres", "cubic meter", "cubic meters")
_METRES = ("mètre cube", "mètres cubes", "m3")
_QUANTITIES = {
    "t": ("t", *_TONS, "tonne métrique", "tonnes métriques", "吨", "トン", "톤"),
    "kt": ("kt", "kilotonne", "kilotonnes", *_counted("thousand", _MILLIERS, _TONS, _TONNES), "千吨", "千トン", "천톤"),
    "10kt": ("10kt", "万吨", "万t", "万トン", "만톤"),
    "Mt": (*_counted("million", _MILLIONS, _TONS, _TONNES), "百万吨", "百万トン", "백만톤"),
    "lb": ("lb", "lbs", "pound", "pounds", "livre", "livres"),
    "MMlb": ("mmlb", "mm lbs", *_counted("million", _MILLIONS, ("pound", "pounds"), ("livre", "livres"))),
    "Blb": ("blb", *_counted("billion", _MILLIARDS, ("pound", "pounds"), ("livre", "livres"))),
    "st": ("st", "short ton", "short tons", "tonne courte", "tonnes courtes"),
    "b": ("b", "bbl", "barrel", "barrels", "baril", "barils", "桶", "バレル", "배럴"),
    "kb": ("kb", "kbbl", *_counted("thousand", _MILLIERS, ("barrel", "barrels"), ("baril", "barils")), "千桶"),
    "10kb": ("10kb", "万桶", "万バレル", "만배럴"),
    "MMb": ("mmb", "mmbbl", *_counted("million", _MILLIONS, ("barrel", "barrels"), ("baril", "barils")), "百万桶"),
    "bcm": ("bcm", "gm3", *_counted("billion", _MILLIARDS, _CUBES, _METRES), "十亿立方米"),
    "100mcm": ("100mcm", "亿立方米", "亿方", "亿m3"),
    "mcm": ("mcm", *_counted("million", _MILLIONS, _CUBES, _METRES), "百万立方米"),
    "10kcm": ("10kcm", "万立方米", "万方", "万m3"),
    "bcf": ("bcf", *_counted("billion", _MILLIARDS, ("cubic foot", "cubic feet"), ("pied cube", "pieds cubes"))),
    "MMcf": ("mmcf", "mmscf", *_counted("million", _MILLIONS, ("cubic foot", "cubic feet"),
                                        ("pied cube", "pieds cubes"))),
}
_PERIODS = {
    "y": ("/y", "/yr", "/year", "/a", "/an", " per year", " per annum", " a year", " par an", "/年", "每年", "/년"),
    "d": ("/d", "/day", "/j", "/jour", " per day", " a day", " par jour", "/日", "/天", "每日", "每天", "/일"),
}
_COMPACT = {
    "t/y": ("tpa",), "kt/y": ("kta", "ktpa"), "Mt/y": ("mmtpa",), "kt/d": ("ktpd",),
    "b/d": ("bpd",), "kb/d": ("kbd", "kbpd"), "MMb/d": ("mmbd", "mmbpd"), "bcf/d": ("bcfd",),
    "MMcf/d": ("mmcfd", "mmscfd"), "TWh": ("twh", "terawatt-hours", "térawattheures", "太瓦时"),
    "GWh": ("gwh", "gigawatt-hours", "gigawattheures", "吉瓦时"),
}


def _spellings() -> dict[str, str]:
    found = {word: unit for unit, words in _COMPACT.items() for word in words}
    for quantity, words in _QUANTITIES.items():
        for period, endings in _PERIODS.items():
            unit = f"{quantity}/{period}"
            if unit in UNITS:
                found.update({word + ending: unit for word in words for ending in endings})
    return found


_SPELLINGS = _spellings()


def parse_unit(text: str) -> str | None:
    """The unit of `UNITS` written in `text`, or None when it is unknown or has two meanings."""
    written = " ".join(unicodedata.normalize("NFKC", text).split())
    written = re.sub(r" ?/ ?", "/", written)
    if written.startswith(("Mt/", "Mt ")):  # the only case that matters: « MT » and « mt » may be metric tonnes
        written = "million tonnes" + written[2:]
    return _SPELLINGS.get(written.lower())


def to_canonical(value: float, unit: str, canonical: str) -> float | None:
    if unit not in UNITS or canonical not in UNITS or UNITS[unit][0] != UNITS[canonical][0]:
        return None
    return value * UNITS[unit][1] / UNITS[canonical][1]


def in_product_form(value: float, form: str, factors: Mapping[str, float]) -> float | None:
    """`value` in the product's retained form; a source that states no form already speaks of it."""
    if not form:
        return value
    factor = factors.get(form)
    return None if factor is None else value * factor


def converted(value: float, row: Row, unit: str, factors: Mapping[str, float]) -> float | None:
    """A quantity written in the form and unit of `row`, in the product's `unit` and retained form; None: never
    added."""
    in_form = in_product_form(value, row["form"], factors)
    return None if in_form is None else to_canonical(in_form, row["unit"], unit)


def _figure(row: Row, middle: bool) -> float | None:
    """The value of a capacity row; of a range, its middle or its low end."""
    if row["value"] is not None:
        return float(row["value"])
    if not middle:
        return None if row["value_low"] is None else float(row["value_low"])
    ends = [row[c] for c in ("value_low", "value_high") if row[c] is not None]
    return sum(ends) / len(ends) if ends else None


def site_amount(rows: Sequence[Row], unit: str, factors: Mapping[str, float], *, year: int | None,
                middle: bool) -> float | None:
    """What one site's rows for one product and basis say, in one year: the year nearest to `year` (a row without a
    year last, a tie to the later one), or the latest one when `year` is None. The rows of one form add up; several
    forms are the same figure written twice: the largest, never their sum. None: no figure."""
    figures = [(row, amount) for row in rows if (amount := _figure(row, middle)) is not None]
    if not figures:
        return None

    def rank(stated: int | None) -> tuple[bool, int, int]:
        return stated is None, 0 if year is None or stated is None else abs(stated - year), -(stated or 0)

    chosen = min((row["year"] for row, _ in figures), key=rank)
    by_form: dict[str, float] = {}
    for row, amount in figures:
        if row["year"] == chosen and (value := converted(amount, row, unit, factors)) is not None:
            by_form[row["form"]] = by_form.get(row["form"], 0) + value
    return max(by_form.values(), default=None)
