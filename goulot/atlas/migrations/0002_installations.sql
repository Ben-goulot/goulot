-- Installations of the registries that do not say what a plant makes (Canada, Australia, later the European portal):
-- a private directory that confirms and places sites of the map. Never exported.
CREATE TABLE atlas_installations (
    registry TEXT NOT NULL CHECK (registry IN ('npri', 'npi', 'eu')),
    registry_id TEXT NOT NULL,
    name TEXT NOT NULL,
    operator TEXT NOT NULL,
    country_iso2 TEXT NOT NULL,
    city TEXT NOT NULL,
    province TEXT NOT NULL,
    lat REAL NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lon REAL NOT NULL CHECK (lon BETWEEN -180 AND 180),
    activity_code TEXT NOT NULL,
    activity_label TEXT NOT NULL,
    last_year INTEGER NOT NULL,
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),  -- the registry's file, with the day it was read
    PRIMARY KEY (registry, registry_id)
);
