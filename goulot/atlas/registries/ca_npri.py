"""How Canada's National Pollutant Release Inventory (NPRI) writes its file of facilities: cp1252, headers in both
official languages. A column is found by the English part of its header, never by its position."""

from __future__ import annotations

REGISTRY = "npri"  # also its id in config/atlas.yaml
COUNTRY = "CA"
ADJECTIVE = "canadien"
ENCODING = "cp1252"
COLUMNS = {  # field of an installation → header
    "registry_id": "NPRI ID", "operator": "Company Name", "name": "Facility Name", "city": "City",
    "province": "Province", "lat": "Latitude", "lon": "Longitude", "activity_code": "NAICS",
    "activity_label": "NAICS Code Title (English)", "last_year": "Year of last filed report",
}


def column_name(header: str) -> str:
    return header.split("/")[0].strip()
