-- 029: stable content identity on improvement_proposals.
--
-- Two additive columns (027's shape, same contract):
--
--   content_hash     -- sha256 (hex) over the normalized improvement content
--                       (target, kind, title, detail; whitespace-collapsed
--                       and case-folded, joined with a unit separator). One
--                       content, one hash: identical proposals hash the same,
--                       any content change changes the hash.
--   last_analyzed_at -- UTC timestamp of the last time this row's content was
--                       produced or rewritten (intake, or a compaction merge
--                       that folded other improvements' bodies in).
--
-- Plain additive ALTERs, safe on a fresh database (024 created the table)
-- and on an upgraded volume whose queue predates this migration: existing
-- rows take the column defaults and stay valid.
--
-- The hash itself cannot be backfilled here: SQLite has no sha256, so the
-- SQL side only stamps last_analyzed_at from created_at (the content has not
-- been rewritten since collection). The content_hash backfill runs in Python
-- via clams.db.repo_improvements.backfill_content_hashes, which ensure_schema
-- calls after growing the columns -- every collected improvement is hashed on
-- the first planner/API boot after this migration, and rows inserted from
-- then on are hashed by insert_proposal itself.
--
-- clams.db.repo_improvements.SCHEMA carries these columns for a queue created
-- fresh by the ensure_schema fallback, and that fallback's column guard
-- backfills them on a table that predates both.
ALTER TABLE improvement_proposals ADD COLUMN content_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE improvement_proposals ADD COLUMN last_analyzed_at TEXT;

UPDATE improvement_proposals SET last_analyzed_at = created_at
 WHERE last_analyzed_at IS NULL;

CREATE INDEX IF NOT EXISTS improvement_proposals_content_hash
    ON improvement_proposals(content_hash);
