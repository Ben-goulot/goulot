-- 28 November 2026, after 0023 (whose first draft was pushed before the feature was finished): what the trial
-- from the Mac changed (docs/DECISIONS.md, 2026-11-28).
--
-- legal_notices keeps the bulletin 50 days only (some 700 notices a day; a year would weigh 230 MB), companies only:
-- sole traders and incidental decisions are not kept. Its `kind` may also be « ended » (the court ended the
-- proceeding). The notices that name a supplier are kept a year in private_legal, encrypted: its payload is
-- {material_id, dismissed: {site_id: [notice ids]}, announced: [notice ids], kept: {notice id: the notice}}.

-- The company name without legal forms, folded (« ARKEMA FRANCE SA » → « arkema »): a supplier is looked up by
-- equality on it, through the index, never by scanning the bulletin.
ALTER TABLE legal_notices ADD COLUMN name_key TEXT NOT NULL DEFAULT '';
CREATE INDEX legal_notices_name ON legal_notices (name_key, published);
