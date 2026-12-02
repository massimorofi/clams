-- 024: the self-improvement proposal queue, claimed by a numbered migration.
--
-- Until now this table was created on demand with inline
-- ``CREATE TABLE IF NOT EXISTS`` by whichever repository copy ran first, so two
-- divergent copies (clams.db.repo_improvements and clams.api.repo_improvements)
-- each owned a different shape of the same table. This migration is the single
-- canonical DDL; ``clams.db.repo_improvements`` is the single canonical
-- repository, and its ``ensure_schema`` fallback reproduces this DDL verbatim
-- for a database that predates it.
--
-- ``UNIQUE(target, title)`` is the dedupe guard: the analyzer runs on every
-- terminal workflow and re-proposes the same improvement, so a repeat must be
-- rejected at the schema level rather than relying on one caller's bookkeeping.
--
-- Idempotent by design (IF NOT EXISTS) so it is safe both on a fresh database
-- and on one where the repositories already created the table. Migrations run
-- in filename order, so 024 creates the table first and 025's own copy of this
-- DDL becomes a no-op.
CREATE TABLE IF NOT EXISTS improvement_proposals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id   TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    target        TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    detail        TEXT NOT NULL DEFAULT '',
    fingerprint   TEXT NOT NULL DEFAULT '',
    evidence_json TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',
    issue_url     TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    decided_at    TEXT,
    UNIQUE(target, title)
);

-- target:  'clams' | 'claudio' (which codebase should change)
-- kind:    'enhancement' | 'bugfix'
-- status:  'pending' | 'accepted' | 'refused' | 'filed' -- one-way pipeline:
--          pending -> accepted -> filed (issue_url set), pending -> refused.
-- decided_at is stamped by the accept/refuse decision and left NULL until then.

CREATE INDEX IF NOT EXISTS improvement_proposals_status
    ON improvement_proposals(status, id DESC);
CREATE INDEX IF NOT EXISTS improvement_proposals_fingerprint
    ON improvement_proposals(fingerprint);
