-- The weekly review: the sites drawn each week and what the person answered. A row is written by the week's draw and
-- completed once by the answer; nothing is ever removed.

CREATE TABLE atlas_reviews (
    id INTEGER PRIMARY KEY,
    week TEXT NOT NULL,  -- ISO week, « 2026-W53 »
    site_id INTEGER NOT NULL REFERENCES atlas_sites(id),
    drawn_at TEXT NOT NULL,
    verdict TEXT CHECK (verdict IN ('ok', 'error', 'unsure')),  -- NULL: not answered
    capacity_id INTEGER REFERENCES atlas_capacities(id),  -- the faulty figure; NULL: the site itself
    note TEXT NOT NULL DEFAULT '',
    answered_at TEXT
);
CREATE UNIQUE INDEX atlas_reviews_week_site ON atlas_reviews (week, site_id);
