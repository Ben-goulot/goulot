-- What goulot/llm/ needs to count the map's AI calls in the map's own base: the app's tables, same columns.

CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Security events, never with private data (docs/SECURITY.md).
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE llm_calls (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    budget TEXT NOT NULL CHECK (budget IN ('atlas')),
    purpose TEXT NOT NULL,
    model TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('standard', 'batch')),
    request_id TEXT NOT NULL DEFAULT '',
    material_id TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    web_searches INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    stop_reason TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX llm_calls_month ON llm_calls (budget, at);

CREATE TABLE llm_batches (
    id TEXT PRIMARY KEY,                 -- Anthropic batch id (or replay id in tests)
    purpose TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('submitted', 'ended', 'collected', 'failed')),
    request_count INTEGER NOT NULL,
    submitted_at TEXT NOT NULL,
    collected_at TEXT
);
