-- Trade between two countries, as customs publish it: one row per declaring country, partner, direction and year.
-- A quantity or a value the service does not give stays NULL. Eurostat counts in euros, US customs in dollars:
-- nothing is converted from one currency to the other.
CREATE TABLE atlas_flows (
    product_key TEXT NOT NULL REFERENCES atlas_products(key),
    hs TEXT NOT NULL,  -- six digits
    year INTEGER NOT NULL,
    reporter_iso2 TEXT NOT NULL,
    partner_iso2 TEXT NOT NULL,
    flow TEXT NOT NULL CHECK (flow IN ('import', 'export')),
    quantity_t REAL,
    value REAL,
    currency TEXT NOT NULL CHECK (currency IN ('EUR', 'USD')),
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (product_key, hs, year, reporter_iso2, partner_iso2, flow)
);
