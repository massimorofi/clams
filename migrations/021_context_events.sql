-- 021: append-only context event log.
--
-- One row per context-affecting step of a workflow (an agent turn, a tool call,
-- a compaction, a recall, a memory promotion). seq is monotonic per workflow so
-- the planner can replay or truncate the context deterministically, and
-- tokens/wire_bytes feed the budget accounting in context_usage. Retention is
-- governed by CLAMS_CONTEXT_RETENTION_DAYS.
CREATE TABLE context_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id),
  task_id     TEXT,
  seq         INTEGER NOT NULL,
  kind        TEXT NOT NULL CHECK (kind IN
              ('turn','tool','summary','compact','recall','memory','error')),
  tokens      INTEGER NOT NULL DEFAULT 0,
  wire_bytes  INTEGER NOT NULL DEFAULT 0,
  meta_json   TEXT,
  created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (workflow_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_ctx_wf_seq  ON context_events (workflow_id, seq);
CREATE INDEX IF NOT EXISTS idx_ctx_wf_kind ON context_events (workflow_id, kind);
CREATE INDEX IF NOT EXISTS idx_ctx_task    ON context_events (task_id);
