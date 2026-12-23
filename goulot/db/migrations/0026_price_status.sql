-- 30 November 2026: why a price series has no point, said on its sheet (docs/SPEC.md, section 6). The text comes
-- from a closed list written by the code (« clé absente », « aucune importation publiée à ce code »…), never from
-- the source's answer. Empty: the last fetch brought points.
ALTER TABLE instruments ADD COLUMN last_status TEXT NOT NULL DEFAULT '';
