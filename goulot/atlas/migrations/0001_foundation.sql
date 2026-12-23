-- World map (goulot/atlas/), in its own base `carte.sqlite`: public data with their sources. Nothing of the app's
-- base (materials, Ma chaîne) ever enters here.

CREATE TABLE atlas_products (
    key TEXT PRIMARY KEY,
    cas TEXT UNIQUE,
    names_json TEXT NOT NULL CHECK (json_valid(names_json)),
    hs_json TEXT NOT NULL CHECK (json_valid(hs_json)),
    family TEXT NOT NULL CHECK (family IN ('base', 'feedstock', 'energy', 'metal', 'polymer', 'derivative')),
    priority INTEGER NOT NULL CHECK (priority IN (1, 2, 3)),
    target_pct INTEGER,
    unit TEXT NOT NULL,
    form TEXT NOT NULL DEFAULT '',
    form_factors_json TEXT NOT NULL CHECK (json_valid(form_factors_json)),
    main_zone TEXT NOT NULL
        CHECK (main_zone IN ('china', 'asia_other', 'middle_east', 'europe', 'americas', 'rest_of_world')),
    share_basis TEXT NOT NULL CHECK (share_basis IN ('own', 'refining')),
    registries_json TEXT NOT NULL CHECK (json_valid(registries_json)),
    recorded_at TEXT NOT NULL
);

-- Price series: identifiers and what the last check saw, never a price.
CREATE TABLE atlas_series (
    product_key TEXT NOT NULL REFERENCES atlas_products(key),
    rank INTEGER NOT NULL CHECK (rank BETWEEN 1 AND 6),
    source TEXT NOT NULL,
    series TEXT NOT NULL,
    rhythm TEXT NOT NULL CHECK (rhythm IN ('daily', 'weekly', 'tenday', 'monthly', 'customs')),
    internal INTEGER NOT NULL CHECK (internal IN (0, 1)),
    last_status TEXT,
    first_date TEXT,
    last_date TEXT,
    checked_at TEXT,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (product_key, source, series)
);

CREATE TABLE atlas_batches (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('registry', 'research', 'manual', 'energy')),
    origin TEXT NOT NULL CHECK (origin IN ('registry', 'session', 'file')),
    product_key TEXT REFERENCES atlas_products(key),
    zone TEXT  -- NULL: not one zone's batch
        CHECK (zone IN ('china', 'asia_other', 'middle_east', 'europe', 'americas', 'rest_of_world')),
    report_sha256 TEXT,
    review_state TEXT NOT NULL DEFAULT 'new' CHECK (review_state IN ('new', 'reviewed', 'rereview')),
    recorded_at TEXT NOT NULL
);

CREATE TABLE atlas_sources (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    publisher TEXT NOT NULL,
    reliability REAL NOT NULL,
    read_on TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (url, read_on)  -- a page read again later is a new source: an earlier value keeps its own date
);

CREATE TABLE atlas_inputs (
    product_key TEXT NOT NULL REFERENCES atlas_products(key),
    input_key TEXT NOT NULL DEFAULT '',  -- '' when the input is not in the list
    input_name TEXT NOT NULL,
    process TEXT NOT NULL DEFAULT '',
    yield_t_per_t REAL,
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),
    batch_id INTEGER NOT NULL REFERENCES atlas_batches(id),
    recorded_at TEXT NOT NULL
);

CREATE TABLE atlas_substitutes (
    product_key TEXT NOT NULL REFERENCES atlas_products(key),
    name TEXT NOT NULL,
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),
    batch_id INTEGER NOT NULL REFERENCES atlas_batches(id),
    recorded_at TEXT NOT NULL
);

CREATE TABLE atlas_country_shares (
    product_key TEXT NOT NULL REFERENCES atlas_products(key),
    year INTEGER NOT NULL,
    country_iso2 TEXT NOT NULL,
    share_pct REAL NOT NULL,
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),
    batch_id INTEGER NOT NULL REFERENCES atlas_batches(id),
    recorded_at TEXT NOT NULL
);

CREATE TABLE atlas_sites (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('plant', 'refinery', 'mine', 'field', 'platform', 'export_terminal',
                                       'liquefaction', 'lng_terminal', 'fsru', 'storage')),
    name TEXT NOT NULL,
    operator TEXT,
    group_name TEXT,
    legal_names_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(legal_names_json)),
    local_names_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(local_names_json)),
    country_iso2 TEXT NOT NULL,
    city TEXT NOT NULL DEFAULT '',
    province TEXT NOT NULL DEFAULT '',
    lat REAL CHECK (lat BETWEEN -90 AND 90),
    lon REAL CHECK (lon BETWEEN -180 AND 180),
    precision TEXT NOT NULL CHECK (precision IN ('exact', 'city', 'region', 'country')),
    status TEXT NOT NULL CHECK (status IN ('operating', 'idled', 'closed', 'project')),
    start_year INTEGER,
    end_year INTEGER,
    registry_ids_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(registry_ids_json)),
    batch_id INTEGER NOT NULL REFERENCES atlas_batches(id),
    confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
    check_state TEXT NOT NULL DEFAULT 'pending' CHECK (check_state IN ('pending', 'ok', 'failed')),
    issues_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(issues_json)),
    merged_into INTEGER REFERENCES atlas_sites(id),
    recorded_at TEXT NOT NULL
);

CREATE TABLE atlas_site_sources (
    site_id INTEGER NOT NULL REFERENCES atlas_sites(id),
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),
    field TEXT NOT NULL DEFAULT '',  -- '': the source supports the whole site
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (site_id, source_id, field)
);

-- A row without any value (value, value_low and value_high NULL) means « makes this product, capacity unknown »:
-- it is what links a site to its products.
CREATE TABLE atlas_capacities (
    id INTEGER PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES atlas_sites(id),
    product_key TEXT NOT NULL REFERENCES atlas_products(key),
    value REAL,
    value_low REAL,
    value_high REAL,
    unit TEXT NOT NULL,
    form TEXT NOT NULL DEFAULT '',
    year INTEGER,
    -- planned: announced or under construction, never counted in a share.
    basis TEXT NOT NULL CHECK (basis IN ('capacity', 'production', 'intake', 'storage', 'planned')),
    process TEXT NOT NULL DEFAULT '',  -- process or feedstock of the plant for this product, when the source gives it
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),
    batch_id INTEGER NOT NULL REFERENCES atlas_batches(id),
    confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
    check_state TEXT NOT NULL DEFAULT 'pending' CHECK (check_state IN ('pending', 'ok', 'failed')),
    issues_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(issues_json)),
    recorded_at TEXT NOT NULL
);

CREATE TABLE atlas_world_totals (
    product_key TEXT NOT NULL REFERENCES atlas_products(key),
    year INTEGER NOT NULL,
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    form TEXT NOT NULL DEFAULT '',
    basis TEXT NOT NULL CHECK (basis IN ('capacity', 'production', 'intake', 'storage')),
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),
    recorded_at TEXT NOT NULL
);

CREATE TABLE atlas_lines (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('oil_pipeline', 'gas_pipeline')),
    name TEXT NOT NULL,
    operator TEXT,
    countries_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(countries_json)),
    geometry_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(geometry_json)),
    capacity REAL,
    unit TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    registry_ids_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(registry_ids_json)),
    source_id INTEGER NOT NULL REFERENCES atlas_sources(id),
    batch_id INTEGER NOT NULL REFERENCES atlas_batches(id),
    recorded_at TEXT NOT NULL
);
