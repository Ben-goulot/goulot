"""Official registries that place sites on the map without any AI, and what their imports share."""

from __future__ import annotations

from dataclasses import dataclass


class RegistryError(ValueError):
    """A registry could not be read; the message is in French and never carries the registry's own words."""


@dataclass(frozen=True)
class ImportReport:
    created: int = 0
    completed: int = 0
    unchanged: int = 0
    capacities: int = 0
    rejected: int = 0
    gone: int = 0
    errors: tuple[str, ...] = ()  # French sentences, each naming the product
