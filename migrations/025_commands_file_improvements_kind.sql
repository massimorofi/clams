-- 025: allow the file_improvements command kind (turns decided improvement
-- proposals into GitHub issues) and the gh_issue outbox kind that delivers
-- them. SQLite cannot ALTER a CHECK constraint, so both tables are rebuilt
-- preserving rows and ids (same pattern as 016_commands_recover_kind.sql and
-- 023_commands_integrate_kind.sql); neither has inbound FKs.
--
-- It also claims the improvement_proposals queue table verbatim, as the note in
-- clams.api.repo_improvements anticipated: the planner now reads and writes it
-- (status 'filed' + issue_url after a successful issue creation), so it can no
-- longer be owned by the API surface alone.
--
-- The outbox rebuild must carry the routing columns 019 added (sender,
-- recipient, sent_at) and keep the kinds 010/017 widened in — the rebuild
-- copies with `SELECT *`, so a narrower table definition both fails on column
-- count and would silently drop gh_close/bus_purge from the CHECK.
CREATE TABLE commands_new (
  command_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN
    ('pause','resume','cancel','replan','retry','answer','adhoc',
     'config_patch','settings_patch','prompt_patch','apply_plan','recover',
     'dispose_handoff','github_event','integrate','file_improvements')),
  target TEXT, payload TEXT NOT NULL, issued_by TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new','applied','rejected')),
  result TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, applied_at TEXT
);
INSERT INTO commands_new SELECT * FROM commands;
DROP TABLE commands;
ALTER TABLE commands_new RENAME TO commands;

CREATE TABLE outbox_new (
  outbox_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN
    ('bus_publish','bus_purge','gh_comment','gh_label','gh_board_move',
     'gh_subissue','gh_close','gh_issue')),
  payload TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','inflight','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT DEFAULT CURRENT_TIMESTAMP,
  last_error TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  sender TEXT, recipient TEXT, sent_at TEXT
);
INSERT INTO outbox_new SELECT * FROM outbox;
DROP TABLE outbox;
ALTER TABLE outbox_new RENAME TO outbox;
CREATE INDEX idx_outbox_due ON outbox(status, next_attempt_at);

CREATE TABLE IF NOT EXISTS improvement_proposals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    target        TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    detail        TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    workflow_id   TEXT NOT NULL DEFAULT '',
    fingerprint   TEXT NOT NULL DEFAULT '',
    evidence_json TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',
    created_at    TEXT NOT NULL,
    decided_at    TEXT,
    issue_url     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS improvement_proposals_status
    ON improvement_proposals(status, id DESC);
CREATE INDEX IF NOT EXISTS improvement_proposals_fingerprint
    ON improvement_proposals(fingerprint);
