-- 026: add external_id to claudio_learnings and dedupe on (source, external_id).
--
-- claudio_learnings has no CREATE migration: the table is created on demand by
-- the in-code ensure_schema fallback in clams.db.repo_learnings, so this
-- migration first ensures the table exists in its pre-external_id shape, then
-- rebuilds it with the new column and the UNIQUE(source, external_id)
-- constraint (SQLite cannot ALTER a table to add a UNIQUE constraint),
-- preserving rows and ids -- the same rebuild pattern as 025.
--
-- Existing rows keep external_id NULL. SQLite UNIQUE treats NULLs as
-- distinct, so NULL external_id rows are never deduped against each other;
-- only non-NULL (source, external_id) pairs are unique.
--
-- The rebuilt DDL is kept verbatim in sync with repo_learnings.SCHEMA.
CREATE TABLE IF NOT EXISTS claudio_learnings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL CHECK (source IN ('executor', 'planner')),
    text       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'done')),
    created_at TEXT NOT NULL
);

CREATE TABLE claudio_learnings_new (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL CHECK (source IN ('executor', 'planner')),
    external_id TEXT,
    text        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'done')),
    created_at  TEXT NOT NULL,
    UNIQUE(source, external_id)
);

INSERT INTO claudio_learnings_new(id, source, text, status, created_at)
    SELECT id, source, text, status, created_at FROM claudio_learnings;

DROP TABLE claudio_learnings;
ALTER TABLE claudio_learnings_new RENAME TO claudio_learnings;

CREATE INDEX IF NOT EXISTS claudio_learnings_status
    ON claudio_learnings(status, id DESC);
CREATE INDEX IF NOT EXISTS claudio_learnings_source
    ON claudio_learnings(source, id DESC);
