-- 023: allow the integrate command kind (operator re-trigger of a workflow's
-- merge onto the base branch, after the best-effort auto-merge on 'done'
-- failed — a conflict with a moving main is acked and alerted, never retried,
-- so without this command the only recovery is manual git). SQLite cannot
-- ALTER a CHECK constraint, so rebuild the table preserving rows and ids
-- (same pattern as 016/017). commands has no inbound FKs.
CREATE TABLE commands_new (
  command_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN
    ('pause','resume','cancel','replan','retry','answer','adhoc',
     'config_patch','settings_patch','prompt_patch','apply_plan','recover',
     'dispose_handoff','github_event','integrate')),
  target TEXT, payload TEXT NOT NULL, issued_by TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new','applied','rejected')),
  result TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, applied_at TEXT
);
INSERT INTO commands_new SELECT * FROM commands;
DROP TABLE commands;
ALTER TABLE commands_new RENAME TO commands;
