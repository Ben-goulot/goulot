"""Words shown by the map's commands and imports: one plural rule, and a source's text kept to one printable line."""

from __future__ import annotations


def count(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n > 1 else ''}"


def one_line(value: object, limit: int) -> str:
    """Printable characters on one line, cut at `limit`; "" for None. A source's text is data, shown as text."""
    if value is None:
        return ""
    return "".join(c for c in " ".join(str(value).split()) if c.isprintable())[:limit]
