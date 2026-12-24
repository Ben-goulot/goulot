"""How Australia's National Pollutant Inventory (NPI) writes its file of facilities: UTF-8, with or without a byte
order mark. Its reporting year spans two calendar years (« 2024/2025 »): the second one is kept."""

from __future__ import annotations

REGISTRY = "npi"  # also its id in config/atlas.yaml
COUNTRY = "AU"
ADJECTIVE = "australien"
ENCODING = "utf-8-sig"
COLUMNS = {  # field of an installation → header
    "registry_id": "facility_id", "operator": "registered_business_name", "name": "facility_name", "city": "suburb",
    "province": "state", "lat": "latitude", "lon": "longitude", "activity_code": "primary_anzsic_class_code",
    "activity_label": "primary_anzsic_class_name", "last_year": "latest_report_year",
}


def column_name(header: str) -> str:
    return header.strip()
