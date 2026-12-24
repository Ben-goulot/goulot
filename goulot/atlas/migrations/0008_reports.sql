-- Research reports of the sessions, followed by the SHA-256 of their content: a report never enters the map twice,
-- and a corrected one is another report.
CREATE TABLE atlas_reports (
    sha256 TEXT PRIMARY KEY,
    file TEXT NOT NULL,
    product_key TEXT NOT NULL REFERENCES atlas_products(key),
    zone TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('refused', 'submitted', 'structured', 'imported')),
    llm_batch_id TEXT,
    message TEXT NOT NULL DEFAULT '',
    sent_json TEXT NOT NULL DEFAULT '{}',  -- the known sites sent with the request, by number
    recorded_at TEXT NOT NULL
);
